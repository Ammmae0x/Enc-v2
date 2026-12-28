"""Isolated Studio planning and media correctness regression tests."""
import json
import shutil
import subprocess

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.utils.media_studio_pipeline import build_studio_plan
from bot.web.server import create_app
from tests.dashboard_client import dashboard_post


@pytest.mark.parametrize("payload", [
    {"audio_streams": [None]}, {"audio_streams": ["bad"]},
    {"subtitle_streams": ["bad"]}, {"audio_streams": [{"tags": ["en"]}]},
    {"subtitle_streams": [{"disposition": "default"}]},
    {"channels": True}, {"channels": -1}, {"channels": 100}, {"channels": 1.5},
])
@pytest.mark.asyncio
async def test_studio_invalid_media_metadata_is_rejected(payload):
    async with TestClient(TestServer(create_app("test-media-inputs"))) as client:
        response = await dashboard_post(client,
            "/api/studio/plan", headers={"Authorization": "Bearer test-media-inputs"}, json=payload,
        )
        assert response.status == 400


def test_channel_fallback_and_bitmap_subtitle_options():
    plan = build_studio_plan(channels=0, audio_streams=[{"channels": 6}],
                            dialogue_boost_downmix=True, available_filters=frozenset())
    assert any("pan=stereo" in f for f in plan.audio_filters)
    assert plan.audio_codec_args == ["-c:a", "aac", "-b:a", "192k"]
    mixed = build_studio_plan(container="mp4", hygiene_tags=True, preserve_subtitles=True,
                              subtitle_streams=[{"codec_name": "subrip"}, {"codec_name": "hdmv_pgs_subtitle"}],
                              available_filters=frozenset())
    assert "mov_text" not in mixed.subtitle_args
    assert "-sn" not in mixed.subtitle_args


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_real_short_silent_audio_plan_encodes_without_nonfinite_samples(tmp_path):
    src, dst = tmp_path / "source.mkv", tmp_path / "planned.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=96x64:rate=10",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1",
        "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(src), "-y",
    ], check=True, capture_output=True, timeout=15)
    plan = build_studio_plan(loudness_profile="voice", channels=2, available_filters=frozenset())
    subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0",
        "-c:v", "mpeg4", *plan.to_ffmpeg_args(), str(dst), "-y",
    ], check=True, capture_output=True, timeout=15)
    streams = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(dst)], text=True, timeout=10,
    ))["streams"]
    assert [s["codec_name"] for s in streams if s["codec_type"] == "audio"] == ["aac"]
    decoded = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(dst), "-map", "0:a:0", "-f", "s16le", "-"], timeout=10,
    )
    assert decoded and not any(decoded)
