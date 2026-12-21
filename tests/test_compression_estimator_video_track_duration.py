"""Compression estimates should sample video and keep the full audio duration."""
import shutil
import subprocess
from unittest.mock import Mock

import pytest

from bot.utils import history_utils, preset_utils, sample_utils, target_size


async def test_compression_estimator_uses_separate_video_and_audio_durations(tmp_path, monkeypatch):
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
    for name in ("hevc720_fast", "hevc720_10bit"):
        monkeypatch.setitem(preset_utils.BUILTIN_PRESETS, name, {"command": template})
    probe_sizes = {}
    run_slices = target_size._run_probe_slices

    async def record_sizes(src, args, rate_flag, slices, crf, directory, tag, **kwargs):
        size = await run_slices(src, args, rate_flag, slices, crf, directory, tag, **kwargs)
        probe_sizes[tag] = size
        return size

    monkeypatch.setattr(target_size, "_run_probe_slices", record_sizes)
    eta = Mock(return_value=(42.0, False))
    monkeypatch.setattr(history_utils, "estimate_job_seconds", eta)
    report = await sample_utils.run_compression_estimator(str(source), str(tmp_path / "estimator"))
    assert report["source_duration"] == pytest.approx(25.0)
    assert report["slices"] == [(0.0, 2.0)]
    metadata = await sample_utils.probe_media_details(str(source))
    audio_bytes = target_size._estimate_audio_bytes(template, 25.0, metadata)
    for item in report["results"]:
        if item["is_copy"]:
            assert item["projected_bytes"] == source.stat().st_size
            continue
        payload = probe_sizes[item["key"]] * 2 + audio_bytes
        assert item["projected_bytes"] == payload + round(payload * 0.02)
    assert eta.call_count == 2 and all(call.args[0] == 4.0 for call in eta.call_args_list)


async def test_estimator_does_not_sample_past_the_end_of_an_eight_second_video(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(sample_utils, "probe_media_details", AsyncMock(return_value={
        "duration": 8.0, "size_bytes": 100000, "height": 64,
        "video_streams": [{"duration": 8.0}], "audio_streams": [],
    }))
    monkeypatch.setattr(target_size, "_run_probe_slices", AsyncMock(return_value=1000))
    report = await sample_utils.run_compression_estimator("movie.mp4", str(tmp_path))
    assert report["slices"] == [(1.6, 2.0), (4.0, 2.0), (6.0, 2.0)]
