"""The target-size probe should encode video samples, not an audio-only tail."""
import shutil
import subprocess
from unittest.mock import Mock

import pytest

from bot.utils import target_size


async def test_target_size_probe_separates_video_and_full_audio_durations(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=4",
            "-f", "lavfi", "-i", "sine=frequency=440:d=25", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    template = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -crf 25 -c:a aac -b:a 64k "{}"'
    seen = {}
    run_slices = target_size._run_probe_slices

    async def record_probe(src_path, args, flag, slices, crf, directory, tag, **kwargs):
        size = await run_slices(src_path, args, flag, slices, crf, directory, tag, **kwargs)
        seen[tag] = (slices, size)
        return size

    secant = Mock(wraps=target_size.compute_secant_crf)
    monkeypatch.setattr(target_size, "_run_probe_slices", record_probe)
    monkeypatch.setattr(target_size, "compute_secant_crf", secant)
    requested_bytes = 500_000
    profile = await target_size.probe_media_profile(str(source))
    await target_size.estimate_crf_for_target_size(
        str(source), template, requested_bytes, 25.0, str(tmp_path), meta=profile,
    )
    assert seen["c1"][0] == seen["c2"][0] == [(1.0, 2.0)]
    assert secant.call_args.args[1] == seen["c1"][1] * 2
    assert secant.call_args.args[3] == seen["c2"][1] * 2
    audio_bytes = target_size._estimate_audio_bytes(template, 25.0, profile)
    assert secant.call_args.args[4] == requested_bytes - audio_bytes - int(requested_bytes * 0.02)
