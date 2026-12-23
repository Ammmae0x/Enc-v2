"""Avoid seeking after the last picture of low-frame-count clips."""
import shutil
import subprocess
import time

import pytest

from bot.utils import visual_scan_policy, nsfw_visual_worker


@pytest.mark.parametrize("count", [2, 3, 8, 16, 20, "20"])
def test_known_sparse_picture_count_has_distinct_bounded_sample_positions(count):
    stamps, cap = visual_scan_policy.sample_plan(10, 4, 320, 240, "thorough", frame_count=count)
    n = int(count)
    assert cap == 384 and len(stamps) == min(16, n)
    assert len(set(stamps)) == len(stamps)
    assert 10 <= min(stamps) <= max(stamps) <= 10 + 4 * (n-1) / n + 1e-9


def test_normal_frame_counts_keep_existing_uniform_plan():
    original = visual_scan_policy.sample_plan(0, 60, 1920, 1080, "thorough")
    assert visual_scan_policy.sample_plan(0, 60, 1920, 1080, "thorough", frame_count="1500") == original


def test_actual_low_fps_clip_decodes_all_scheduled_frames(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    src = tmp_path / "safe-sparse.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "testsrc2=size=320x240:rate=5:duration=4", "-c:v", "libx264",
        "-threads", "1", str(src),
    ], check=True, timeout=15)
    stamps, cap = visual_scan_policy.sample_plan(0, 4, 320, 240, "thorough", frame_count="20")
    frames = nsfw_visual_worker._extract(str(src), stamps, time.monotonic() + 12)
    assert len(frames) == len(stamps) == 16
    assert len({nsfw_visual_worker._frame_signature(f) for f in frames}) == 16
