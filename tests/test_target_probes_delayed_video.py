"""Target-size and adaptive probes must account for a delayed video start."""
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

from bot.utils import target_size

TEMPLATE = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -crf 25 -c:a aac -b:a 64k "{}"'


async def test_target_size_seeks_after_the_video_track_starts(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "delayed-video.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=12",
            "-itsoffset", "5", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=3",
            "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-threads", "1",
            "-c:a", "aac", "-output_ts_offset", "8", str(source),
        ], check=True, timeout=30,
    )
    original = target_size._run_probe_slices
    record = AsyncMock(wraps=original)
    monkeypatch.setattr(target_size, "_run_probe_slices", record)
    crf, projected, _ = await target_size.estimate_crf_for_target_size(
        str(source), TEMPLATE, 300_000, 12.0, str(tmp_path),
    )
    assert crf > 0 and projected > 0
    assert record.await_count == 2
    for call in record.await_args_list:
        assert len(call.args[3]) == 1
        start, length = call.args[3][0]
        assert start == pytest.approx(5.75, abs=0.08) and length == pytest.approx(1.5)


async def test_adaptive_crf_adds_the_stream_offset_to_its_video_sample_positions(tmp_path, monkeypatch):
    profile = {
        "duration": 300.0, "format": {"start_time": "10.0"},
        "video_streams": [{"start_time": "15.0", "duration": "200.0"}],
        "audio_streams": [{"index": 1, "bit_rate": 64000, "channels": 1}],
    }
    probe = AsyncMock(return_value=60000)
    monkeypatch.setattr(target_size, "_run_probe_slices", probe)
    result = await target_size.evaluate_adaptive_crf(
        "movie.mp4", TEMPLATE, 10_000_000, 300.0, str(tmp_path), mode="nudge", meta=profile,
    )
    assert probe.await_args.args[3] == [(45.0, 2.0), (105.0, 2.0), (165.0, 2.0)]
    payload = 2_000_000 + target_size._estimate_audio_bytes(TEMPLATE, 300.0, profile)
    assert result["est_total_bytes"] == payload + round(payload * 0.02)
