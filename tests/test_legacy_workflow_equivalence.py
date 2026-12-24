"""The imported read-only workflow preview must preserve legacy matching semantics."""
import pytest

from bot.utils import autorule_utils, workflow_engine


@pytest.fixture
def legacy_fixture():
    raw = autorule_utils.parse_autorule_spec(
        "chat:12345 height>=1080 fps>=24 kbps>=1000 channels>=2 "
        "vcodec:hevc acodec:aac alang:jpn slang:eng hdr:true -> preset=hevc_bal"
    )
    baseline = {
        "id": "good", "name": "synthetic.mkv", "source_chat_id": 12345,
        "height": 1080, "fps": 24.0, "kbps": 1500, "channels": 2,
        "codec": "hevc", "acodecs": ["aac"], "alangs": ["jpn"], "slangs": ["eng"],
        "hdr": True, "probed": True,
    }
    return raw, baseline


@pytest.mark.parametrize("overrides", [
    {}, {"source_chat_id": 9999}, {"fps": 23.9}, {"kbps": 999},
    {"channels": 1}, {"codec": "h264"}, {"acodecs": ["opus"]},
    {"alangs": ["eng"]}, {"slangs": ["jpn"]}, {"hdr": False},
    {"height": 720}, {"fps": None}, {"alangs": None},
])
def test_legacy_preview_matches_original_rule(legacy_fixture, overrides):
    raw, baseline = legacy_fixture
    item = baseline | overrides
    ctx = {
        **item, "filename": item["name"], "chat_id": item["source_chat_id"], "vcodec": item["codec"],
    }
    expected = bool(autorule_utils.evaluate_autorules(ctx, [raw], stage="all")["matched_rules"])
    imported = workflow_engine.import_legacy_autorules([raw])
    assert imported[0]["condition"]["legacy_matchers"] == raw["matchers"]
    simulation = workflow_engine.dry_run(imported, [item], trigger="on_probe")
    assert bool(simulation["matched_count"]) is expected


def test_audio_and_subtitle_language_tokens_are_not_interchangeable(legacy_fixture):
    raw, baseline = legacy_fixture
    imported = workflow_engine.import_legacy_autorules([raw])
    ambiguous = {**baseline, "alangs": None, "slangs": None, "languages": ["jpn", "eng"]}
    assert workflow_engine.dry_run(imported, [ambiguous])["matched_count"] == 0
    tracks = {
        **ambiguous,
        "audio_streams": [{"codec_name": "aac", "channels": 2, "tags": {"language": "jpn"}}],
        "subtitle_streams": [{"codec_name": "subrip", "tags": {"language": "eng"}}],
    }
    assert workflow_engine.dry_run(imported, [tracks])["matched_count"] == 1


def test_legacy_chat_only_filter_never_becomes_catch_all():
    raw = autorule_utils.parse_autorule_spec("chat:42 -> preset=mobile")
    imported = workflow_engine.import_legacy_autorules([raw])
    report = workflow_engine.dry_run(imported, [
        {"id": "other", "chat_id": 43}, {"id": "missing"},
        {"id": "right", "chat_id": 42},
    ])
    assert [r["id"] for r in report["matches"]] == ["right"]
