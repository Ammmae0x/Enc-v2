"""Regression coverage for local Studio and History report input handling."""
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.utils import media_studio_pipeline, storyboard
from bot.web.server import create_app
from tests.dashboard_client import dashboard_post


@pytest.mark.parametrize("payload", [
    {"audio_streams": [None]},
    {"audio_streams": ["bad"]},
    {"subtitle_streams": ["bad"]},
    {"audio_streams": [{"tags": ["en"]}]},
    {"subtitle_streams": [{"disposition": "default"}]},
    {"channels": True},
    {"channels": -1},
    {"channels": 100},
    {"channels": 1.5},
])
@pytest.mark.asyncio
async def test_studio_plan_rejects_malformed_media_metadata(payload):
    async with TestClient(TestServer(create_app("test-media-inputs"))) as client:
        response = await dashboard_post(client,
            "/api/studio/plan",
            headers={"Authorization": "Bearer test-media-inputs"},
            json=payload,
        )
        assert response.status == 400


def test_unknown_channel_count_falls_back_to_probed_layout():
    plan = media_studio_pipeline.build_studio_plan(
        channels=0, audio_streams=[{"channels": 6}],
        dialogue_boost_downmix=True, available_filters=frozenset(),
    )
    assert any("pan=stereo" in f for f in plan.audio_filters)
    assert plan.audio_codec_args == ["-c:a", "aac", "-b:a", "192k"]


def test_auto_tags_ignore_bad_measurements_independently():
    assert storyboard.compute_auto_tags({
        "input_bytes": "bad", "output_bytes": 10,
        "media_seconds": "N/A", "encode_seconds": float("inf"),
        "height": 2160, "hdr": True,
    }) == ["#hdr", "#4k"]
    assert storyboard.compute_auto_tags({
        "saved_pct": "75", "media_seconds": "30", "encode_seconds": "60",
    }) == ["#huge-saving", "#slow"]


@pytest.mark.parametrize("value", ["fav", 123, [None], [123]])
def test_manual_tags_reject_invalid_collection_without_writing(value):
    with patch("bot.utils.local_db_utils._commit") as commit:
        with pytest.raises(ValueError):
            storyboard.set_manual_tags("synthetic-history", value)
        commit.assert_not_called()


def test_timeline_trim_keeps_exact_newest_records_under_serialized_cap(monkeypatch):
    import json
    from collections import OrderedDict

    from bot.utils import job_timeline

    rows = OrderedDict((str(i), {"id": str(i), "detail": "é" * i}) for i in range(1, 12))
    expected = list(rows.values())[-3:]
    cap = len(json.dumps(expected, separators=(",", ":")).encode("utf-8"))
    monkeypatch.setattr(job_timeline, "_jobs", rows)
    monkeypatch.setattr(job_timeline, "MAX_STORE_BYTES", cap)
    job_timeline._trim_store_locked()
    assert list(rows.values()) == expected
