"""An audio-only tail must not trigger or bias adaptive video probes."""
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

from bot.utils import target_size

TEMPLATE = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -crf 25 -c:a aac -b:a 64k "{}"'


async def test_adaptive_crf_does_not_probe_short_video_with_long_audio(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000:d=200", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    probe = AsyncMock(return_value=1000)
    monkeypatch.setattr(target_size, "_run_probe_slices", probe)
    result = await target_size.evaluate_adaptive_crf(
        str(source), TEMPLATE, source.stat().st_size, 200.0, str(tmp_path), mode="nudge",
    )
    assert result == {"action": "noop"}
    probe.assert_not_awaited()


async def test_adaptive_crf_projects_video_and_audio_separately(tmp_path, monkeypatch):
    profile = {
        "duration": 300.0, "video_streams": [{"duration": "200.0"}],
        "audio_streams": [{"index": 1, "bit_rate": 64000, "channels": 1}],
    }
    probe = AsyncMock(return_value=60000)
    monkeypatch.setattr(target_size, "_run_probe_slices", probe)
    result = await target_size.evaluate_adaptive_crf(
        "movie.mp4", TEMPLATE, 10_000_000, 300.0, str(tmp_path), mode="nudge", meta=profile,
    )
    assert probe.await_args.args[3] == [(40.0, 2.0), (100.0, 2.0), (160.0, 2.0)]
    payload = 2_000_000 + target_size._estimate_audio_bytes(TEMPLATE, 300.0, profile)
    assert result["est_total_bytes"] == payload + round(payload * 0.02)
