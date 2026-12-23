"""Visual preflight outcomes are per-job and never imply a video is safe."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import content_classifier, intel_settings, nsfw_visual
from bot.web import api
from bot.workers.auto import transcode


@pytest.mark.asyncio
async def test_preflight_distinguishes_sampled_no_flag_and_skipped_jobs(monkeypatch, tmp_path):
    source = tmp_path / "synthetic.mkv"
    source.touch()
    profile = {"width": 360, "height": 640, "duration": 60}
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    monkeypatch.setattr(content_classifier, "classify", lambda *a, **k: ("mobile_vertical", 0.9))
    worker = AsyncMock(return_value=[0.05] * 8)
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    policies = dict(intel_settings.DEFAULTS, content_classifier_mode="detect_only",
                    classifier_visual_probe=False, nsfw_visual_mode="balanced")

    async def evaluate(qid):
        decisions = {}
        await transcode._evaluate_post_probe_autorules(
            qid, chat_id=1, name="synthetic.mkv", dl=str(source),
            src_meta=profile, input_duration=60, policies=policies, decisions=decisions,
        )
        return decisions

    first = await evaluate((1, 1))
    assert first["category"] == "mobile_vertical"
    assert first["nsfw_scan"] == {"status": "no_flag", "mode": "balanced", "samples": 8}
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: False)
    second = await evaluate((1, 2))
    assert second["nsfw_scan"] == {"status": "skipped", "mode": "balanced", "reason": "memory"}
    assert first["nsfw_scan"]["status"] == "no_flag"
    worker.assert_awaited_once()


@pytest.mark.asyncio
async def test_metadata_flag_is_not_presented_as_visual_model_success(monkeypatch):
    monkeypatch.setattr(content_classifier, "classify", lambda *a, **k: ("nsfw", 0.95))
    worker = AsyncMock()
    monkeypatch.setattr(nsfw_visual, "visual_score", worker)
    outcome = {}
    assert await content_classifier.detect("source", "synthetic", {}, nsfw_mode="thorough", nsfw_outcome=outcome) == ("nsfw", 0.95)
    assert outcome == {"status": "metadata_flag", "mode": "thorough"}
    worker.assert_not_awaited()


def test_dashboard_scan_summary_requires_matching_encode_and_sanitizes_fields():
    encoder = SimpleNamespace(enc_id="active")
    job = SimpleNamespace(_id="other", decisions={"nsfw_scan": {
        "status": "no_flag", "mode": "balanced", "samples": 8, "detail": "private",
    }})
    active = SimpleNamespace(stage="encode", job=job)
    assert api._nsfw_scan_summary(encoder, active) is None
    job._id = "active"
    assert api._nsfw_scan_summary(encoder, active) == {"status": "no_flag", "mode": "balanced", "samples": 8}
    active.stage = "download"
    assert api._nsfw_scan_summary(encoder, active) is None
    active.stage = "encode"
    job.decisions["nsfw_scan"]["status"] = "unexpected"
    assert api._nsfw_scan_summary(encoder, active) is None


@pytest.mark.asyncio
async def test_worker_result_records_actual_fallback_mode_and_unavailable(monkeypatch, tmp_path):
    source = tmp_path / "synthetic.mkv"
    source.touch()
    profile = {"width": 640, "height": 360, "duration": 60}
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    worker = AsyncMock(side_effect=[None, [0.05, 0.96]])
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    first = {}
    assert await nsfw_visual.visual_score(source, profile, "thorough", outcome=first) == 0.96
    assert first == {"status": "flagged", "mode": "balanced", "samples": 2, "planned": 8}
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    worker.side_effect = nsfw_visual.ModelUnavailable("runtime_setup", stage="runtime_import")
    second = {}
    assert await nsfw_visual.visual_score(source, profile, "thorough", outcome=second) is None
    assert second == {"status": "unavailable", "mode": "thorough", "reason": "runtime"}
    assert first["status"] == "flagged"

    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual, "_retry_headroom", lambda _: False)
    worker.side_effect = nsfw_visual.ModelUnavailable("runtime_setup", allocation_failure=True)
    third = {}
    assert await nsfw_visual.visual_score(source, profile, "balanced", outcome=third) is None
    assert third == {"status": "unavailable", "mode": "balanced", "reason": "allocation"}


@pytest.mark.parametrize("mode,duration,results,expected", [
    ("balanced", 60, [[0.03] * 2],
     {"status": "unavailable", "reason": "incomplete", "mode": "balanced", "samples": 2, "planned": 8}),
    ("thorough", 60, [[0.03] * 15],
     {"status": "unavailable", "reason": "incomplete", "mode": "thorough", "samples": 15, "planned": 16}),
    ("thorough", 60, [None, [0.03] * 8],
     {"status": "no_flag", "mode": "balanced", "samples": 8}),
    ("thorough", 60, [None, [0.03] * 3],
     {"status": "unavailable", "reason": "incomplete", "mode": "balanced", "samples": 3, "planned": 8}),
    ("balanced", 0.2, [[0.03]],
     {"status": "no_flag", "mode": "balanced", "samples": 1}),
    ("balanced", 60, [[0.03, 0.93]],
     {"status": "flagged", "mode": "balanced", "samples": 2, "planned": 8}),
    ("balanced", 60, [[0.03] * 8 + [0.99]],
     {"status": "unavailable", "reason": "invalid", "mode": "balanced"}),
])
async def test_worker_coverage_distinguishes_partial_and_complete_no_flag(
    monkeypatch, tmp_path, mode, duration, results, expected
):
    source = tmp_path / "synthetic.mkv"
    source.touch()
    profile = {"width": 640, "height": 360, "duration": duration}
    monkeypatch.setattr(nsfw_visual, "_failed_until", {})
    monkeypatch.setattr(nsfw_visual.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    worker = AsyncMock(side_effect=results)
    monkeypatch.setattr(nsfw_visual, "_run_worker", worker)
    outcome = {}
    score = await nsfw_visual.visual_score(source, profile, mode, outcome=outcome)
    assert outcome == expected
    assert score == (0.93 if expected["status"] == "flagged" else None)
    assert worker.await_count == len(results)


@pytest.mark.parametrize("planned,visible", [(8, True), (16, False), (2, False), (True, False), ("8", False)])
def test_dashboard_partial_scan_plan_is_bounded(planned, visible):
    encoder = SimpleNamespace(enc_id="active")
    job = SimpleNamespace(_id="active", decisions={"nsfw_scan": {
        "status": "unavailable", "reason": "incomplete", "mode": "balanced",
        "samples": 2, "planned": planned,
    }})
    result = api._nsfw_scan_summary(encoder, SimpleNamespace(stage="encode", job=job))
    assert ("planned" in result) is visible
    if visible:
        assert result["planned"] == 8


def test_dashboard_complete_no_flag_does_not_expose_partial_plan():
    encoder = SimpleNamespace(enc_id="active")
    job = SimpleNamespace(_id="active", decisions={"nsfw_scan": {
        "status": "no_flag", "mode": "balanced", "samples": 2, "planned": 8,
    }})
    result = api._nsfw_scan_summary(encoder, SimpleNamespace(stage="encode", job=job))
    assert "planned" not in result
