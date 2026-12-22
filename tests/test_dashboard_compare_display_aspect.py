"""Browser compare frames must represent the video's display, not coded pixels."""

import base64
import json
import shutil
import subprocess
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import quality_utils
from bot.web import media


@pytest.fixture
def display_matched_clips(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools required")
    clips = []
    for name, size, sar, expected in (
        ("source", "320x240", "1/1", "320,240,1:1,4:3"),
        ("encoded", "320x180", "3/4", "320,180,3:4,4:3"),
    ):
        path = tmp_path / f"{name}.mkv"
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-f", "lavfi",
                "-i", f"testsrc2=s={size}:r=12:d=3,setsar={sar}",
                "-c:v", "libx264", "-threads", "1", str(path),
            ],
            check=True,
            timeout=20,
        )
        stats = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,sample_aspect_ratio,display_aspect_ratio",
                "-of", "csv=p=0", str(path),
            ],
            text=True,
            timeout=10,
        )
        assert stats.strip() == expected
        clips.append(path)
    return clips


def _compare_dimensions(response):
    dims = {}
    for side, data in json.loads(response.text).items():
        with Image.open(BytesIO(base64.b64decode(data.split(",", 1)[1]))) as image:
            dims[side] = image.size
    return dims


async def test_live_compare_honors_encoded_pixel_aspect(display_matched_clips, monkeypatch):
    source, encoded = display_matched_clips
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media.job_control, "active", None)
    monkeypatch.setattr(media, "upload_pipeline", SimpleNamespace(active_context=None))
    unchanged = encoded.read_bytes()
    media.remember_pair(SimpleNamespace(dl=source, out=encoded, input_duration=3))
    sizes = _compare_dimensions(await media.compare(SimpleNamespace(query={})))
    assert sizes == {"before": (320, 240), "after": (240, 180)}
    assert encoded.read_bytes() == unchanged


async def test_saved_compare_honors_encoded_pixel_aspect(display_matched_clips, monkeypatch):
    source, encoded = display_matched_clips
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(quality_utils, "send_strip", AsyncMock())
    configuration = SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=True)
    await quality_utils.visual(
        source, encoded, 3, {}, SimpleNamespace(), 42, configuration,
        {"visual_diff_frames": 1, "hd_photo_mode": "document"},
    )
    response = await media.compare(SimpleNamespace(query={"saved": "1"}))
    assert _compare_dimensions(response) == {"before": (320, 240), "after": (320, 240)}
