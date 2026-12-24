"""Ensure opt-in media workflow decisions reach the actual queue metadata."""
import pytest

from bot.config import _bot
from bot.utils import autorule_utils, intel_settings, workflow_engine
from bot.utils import content_classifier
from bot.workers.auto import transcode, transcode_prep


@pytest.fixture
def workflow_rule(monkeypatch):
    rule = {
        "id": "hdr-quality",
        "trigger": "on_probe",
        "condition": {"all": [
            {"field": "hdr", "op": "==", "value": True},
            {"field": "content_class", "op": "==", "value": "hdr_10bit"},
        ]},
        "actions": [
            {"type": "select_preset", "params": {"preset": "hevc_bal"}},
            {"type": "set_priority", "params": {"priority": "high"}},
            {"type": "set_target_size", "params": {"target_size": "500M"}},
        ],
    }
    monkeypatch.setattr(workflow_engine, "is_enabled", lambda: True)
    monkeypatch.setattr(workflow_engine, "list_workflows", lambda **_: [rule])
    monkeypatch.setattr(autorule_utils, "load_autorules", lambda: [])
    return rule


def test_workflow_keeps_explicit_preset_size_and_priority(workflow_rule):
    meta = {"explicit_fields": ["preset", "pri", "target"], "preset": "manual",
            "priority": 0, "target_size_bytes": 200 * 1024**2}
    result = transcode_prep.evaluate_media_os_workflows(
        "job", name="sample.mkv", src_meta={"color_transfer": "smpte2084"},
        input_duration=120.0, qmeta_dict=meta, decisions={"category": "hdr_10bit"},
    )
    assert result == {}
    assert meta["preset"] == "manual"
    assert meta["priority"] == 0
    assert meta["target_size_bytes"] == 200 * 1024**2


@pytest.mark.asyncio
@pytest.mark.parametrize("classifier_enabled", [False, True])
async def test_workflow_applies_after_classification_and_updates_queue(
    monkeypatch, workflow_rule, classifier_enabled,
):
    qid = (10, 23)
    _bot.queue_meta[qid] = {"source_chat_id": 10}
    policies = intel_settings.snapshot(_bot)
    policies.update(
        content_classifier_mode="auto" if classifier_enabled else "off",
        classifier_overrides={}, auto_visual_diff=False,
        classifier_visual_probe=False, nsfw_visual_mode="off",
    )
    monkeypatch.setattr(content_classifier, "classify", lambda *a, **kw: ("hdr_10bit", .99))
    async def detect(*args, **kwargs):
        return "hdr_10bit", .99
    monkeypatch.setattr(content_classifier, "detect", detect)
    decisions = {}
    applied, note, _, meta = await transcode._evaluate_post_probe_autorules(
        qid, chat_id=10, name="sample.mkv", dl="", input_duration=120.0,
        src_meta={"height": 1080, "color_transfer": "smpte2084"},
        decisions=decisions, policies=policies,
    )
    assert applied["preset"] == "hevc_bal"
    assert applied["priority"] == "high"
    assert meta["priority"] == 2
    assert meta["target_size_bytes"] == 500 * 1024**2
    assert meta["target_size_label"]
    assert _bot.queue_meta[qid] == meta
    assert decisions["workflow_matches"] == ["hdr-quality"]
    assert "preset=hevc_bal" in note


@pytest.mark.parametrize("start,end,expected", [
    (None, 1_800_000_000, None), (0, 1_800_000_000, None),
    (100.0, None, None), (100.0, 99.0, None),
    (100.0, 101.25, 1250.0),
])
def test_timeline_duration_requires_actual_clock_pair(start, end, expected):
    from types import SimpleNamespace
    from bot.workers.auto.transcode_encode import _encode_duration_ms
    assert _encode_duration_ms(SimpleNamespace(_set=start, eet=end)) == expected


@pytest.mark.parametrize("mode,applied,extra,expected", [
    ("recommend", False, {}, False),
    ("recommend", True, {}, False),
    ("auto", False, {}, False),
    ("auto", True, {"smart_remuxed": True}, False),
    ("auto", True, {"hw_fallback_used": True}, False),
    ("auto", True, {"_qmeta_job": {"retry_crf": 24}}, False),
    ("auto", True, {}, True),
])
def test_calibration_requires_applied_non_fallback_encode(mode, applied, extra, expected):
    from types import SimpleNamespace
    from bot.workers.auto.transcode_encode import _adaptive_calibration_decision
    d = {"mode": mode}
    ctx = SimpleNamespace(decisions={"adaptive_decision": d, "adaptive_applied": applied}, **extra)
    assert (_adaptive_calibration_decision(ctx) is d) == expected


@pytest.mark.parametrize("invalid_languages", [123, 0, True, {"eng": True}, ["eng", 7]])
def test_dry_run_bad_language_metadata_does_not_stop_other_items(invalid_languages):
    rules = [{
        "id": "english", "trigger": "on_probe",
        "condition": {"field": "languages", "op": "contains", "value": "eng"},
        "actions": [{"type": "select_preset", "params": {"preset": "english"}}],
    }]
    result = workflow_engine.dry_run(rules, [
        {"id": "invalid", "languages": invalid_languages},
        {"id": "valid", "languages": ["eng", "jpn"]},
    ], trigger="on_probe")
    assert result["total_items"] == 2
    assert result["matched_count"] == 1
    assert result["matches"][0]["id"] == "valid"


def test_workflow_dry_run_distinguishes_false_hdr_and_skips_invalid_measurements():
    rule = {
        "id": "hdr-and-height", "trigger": "on_probe",
        "condition": {"all": [
            {"field": "hdr", "op": "==", "value": True},
            {"field": "height", "op": ">=", "value": 1080},
        ]},
        "actions": [{"type": "select_preset", "params": {"preset": "hdr"}}],
    }
    items = [
        {"id": "explicit-sdr", "hdr": False, "is_hdr": True, "height": 1080},
        {"id": "text-sdr", "hdr": "false", "height": 1080},
        {"id": "invalid-number", "hdr": True, "height": {"bad": 1080}},
        {"id": "fractional-height", "hdr": True, "height": 1080.5},
        {"id": "nonfinite", "hdr": True, "height": float("inf")},
        {"id": "valid", "hdr": True, "height": 1080},
    ]
    result = workflow_engine.dry_run([rule], items, trigger="on_probe")
    assert [r["id"] for r in result["matches"]] == ["valid"]


def test_workflow_false_text_value_matches_only_sdr():
    rule = {"id": "sdr", "condition": {"field": "hdr", "op": "==", "value": "false"},
            "actions": [{"type": "select_preset", "params": {"preset": "sdr"}}]}
    result = workflow_engine.dry_run([rule], [
        {"id": "hdr", "hdr": True}, {"id": "sdr", "hdr": False},
    ])
    assert [r["id"] for r in result["matches"]] == ["sdr"]
