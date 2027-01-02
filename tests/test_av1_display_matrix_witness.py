"""Actual zero-rotation reflections are not measured untransformed AV1 sources."""
import asyncio
import json
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

from bot.utils import av1_adaptive_preview as preview
from bot.utils import media_profile
from bot.utils.av1_shared_scout import _profile_stream_consistent


@pytest.fixture
def display_samples(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe required")
    help_text = subprocess.check_output(["ffmpeg", "-hide_banner", "-h", "full"], timeout=10)
    if b"-display_vflip" not in help_text:
        pytest.skip("FFmpeg display flip option required")
    normal = tmp_path / "normal.mp4"
    reflected = tmp_path / "reflected.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=854x480:r=24:d=4",
        "-vf", "setsar=1", "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast",
        str(normal),
    ], check=True, timeout=20, capture_output=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-display_vflip:v:0", "-i", str(normal),
        "-map", "0:v", "-c", "copy", str(reflected),
    ], check=True, timeout=20, capture_output=True)
    return normal, reflected


def _actual_profile(path):
    data = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path),
    ], timeout=10)
    return media_profile.parse_ffprobe_payload(json.loads(data), str(path))


def _frame_hash(path, *filters):
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-threads", "1", "-i", str(path),
        *filters, "-frames:v", "1", "-an", "-f", "hash", "-hash", "sha256", "-",
    ], timeout=10).strip()


def test_reflection_with_zero_rotation_is_not_an_untransformed_source(display_samples):
    normal, reflected = display_samples
    old, mirrored = _actual_profile(normal), _actual_profile(reflected)
    assert old["rotation"] == mirrored["rotation"] == 0
    assert (old["width"], old["height"]) == (mirrored["width"], mirrored["height"]) == (854, 480)
    matrix = next(row for row in mirrored["video_streams"][0]["side_data_list"]
                  if row["side_data_type"] == "Display Matrix")
    assert matrix["rotation"] == 0 and "-65536" in matrix["displaymatrix"]
    # The visual difference is real despite the rotation angle being zero.
    assert _frame_hash(reflected) == _frame_hash(normal, "-vf", "vflip")
    assert _frame_hash(reflected) != _frame_hash(normal)

    assert preview.preview_recipe(old) is not None
    assert preview.preview_recipe(mirrored) is None


async def test_fresh_sample_witness_does_not_drop_display_transform(monkeypatch, display_samples):
    normal, reflected = display_samples

    async def bounded(argv, *_args, **_kwargs):
        process = await asyncio.to_thread(
            subprocess.run, argv, check=True, timeout=15, capture_output=True, text=True,
        )
        assert not process.stderr
        return process.stdout, 0.1

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    profile, pts = await preview._sample_witness(normal, AsyncMock(), 24)
    assert len(pts) == 96 and _profile_stream_consistent(profile)
    with pytest.raises(RuntimeError, match="sample witness failed"):
        await preview._sample_witness(reflected, AsyncMock(), 24)


@pytest.mark.parametrize("data", [
    [{"side_data_type": "Display Matrix", "rotation": 0}],
    [{"displaymatrix": "matrix", "rotation": 0}],
    [{"side_data_type": "Display Matrix"}],
])
def test_unmeasured_matrix_is_not_rotation_only_metadata(data):
    profile = {
        "width": 854, "height": 480, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 24,
        "video_streams": [{"side_data_list": data}],
    }
    assert not _profile_stream_consistent(profile)
    assert preview.preview_recipe(profile) is None


def test_non_transform_side_data_is_not_rejected():
    profile = {
        "width": 854, "height": 480, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 24,
        "video_streams": [{"side_data_list": [{"side_data_type": "CPB properties"}]}],
    }
    assert _profile_stream_consistent(profile)
    assert preview.preview_recipe(profile) is not None
