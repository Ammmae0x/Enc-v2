"""Very short clips must include the first actual picture in the scan."""
import json
import shutil
import subprocess
import time
import importlib.util
from pathlib import Path

import pytest

from bot.utils import nsfw_visual, visual_scan_policy
from bot.utils.media_profile import parse_ffprobe_payload

WORKER = Path(__file__).resolve().parents[1] / "bot" / "utils" / "nsfw_visual_worker.py"
SPEC = importlib.util.spec_from_file_location("test_short_nsfw_worker", WORKER)
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


@pytest.mark.parametrize("start", [0.0, 10.0])
@pytest.mark.parametrize("mode", ["balanced", "thorough"])
def test_one_sample_plan_includes_picture_start(start, mode):
    assert visual_scan_policy.sample_plan(start, 0.04, 320, 240, mode) == ([start], 384)


@pytest.mark.parametrize("rate", [1, 25])
def test_actual_one_frame_clip_is_decodable_at_planned_time(tmp_path, rate):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools required")
    source = tmp_path / "one.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        f"testsrc2=size=320x240:rate={rate}", "-frames:v", "1",
        "-c:v", "libx264", "-threads", "1", str(source),
    ], check=True, timeout=15)
    payload = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_format", "-show_streams",
        "-of", "json", str(source),
    ], timeout=10))
    profile = parse_ffprobe_payload(payload, str(source))
    stamps, cap = nsfw_visual._plan(profile, "balanced")
    # The offline evaluator must independently probe the same frame count.
    benchmark_path = WORKER.parents[2] / "scripts" / "benchmark_nsfw.py"
    spec = importlib.util.spec_from_file_location("test_short_nsfw_bench", benchmark_path)
    benchmark = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(benchmark)
    assert benchmark.automatic_plan(source, "balanced") == (stamps, cap)
    assert len(stamps) == 1 and cap == 384
    frames = worker._extract(str(source), stamps, time.monotonic() + 8)
    assert len(frames) == 1 and len(frames[0]) == worker.FRAME_BYTES
