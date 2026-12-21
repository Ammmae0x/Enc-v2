"""Automatic CRF samples must measure pictures rather than audio-only intervals."""

import shutil

import pytest

from bot.utils import intel_settings, media_profile, media_sampling, video_intel


@pytest.mark.parametrize(("length", "video_start"), [(4, 0), (36, 20)])
async def test_crf_tuner_uses_picture_duration_and_start(tmp_path, monkeypatch, length, video_start):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src, output = str(tmp_path / "source.mp4"), str(tmp_path / "encoded.mp4")
    await media_sampling.run(
        "-itsoffset", video_start, "-f", "lavfi", "-i", f"testsrc2=s=64x64:r=12:d={length}",
        "-f", "lavfi", "-i", "sine=d=80", "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-threads", 1, "-c:a", "aac", src,
    )
    seeks = []
    clips_with_video = []
    real_sample = media_sampling.sample

    async def record_seek(cmd, out, dest, start, duration):
        seeks.append((start, duration))
        rate = await real_sample(cmd, out, dest, start, duration)
        clips_with_video.append((await media_profile.probe_media_profile(str(dest)))["has_video"])
        return rate

    monkeypatch.setattr(media_sampling, "sample", record_seek)
    command = ["ffmpeg", "-i", src, "-c:v", "libx264", "-crf", "24", "-c:a", "copy", output]
    settings = dict(intel_settings.DEFAULTS, sample_crf_tuner=True, sample_crf_min_duration=30)
    decisions = {}
    await video_intel.prepare(command, src, output, "Demo", settings, decisions)

    if length < 30:
        assert seeks == []
        assert decisions["crf"] == 24
    else:
        assert clips_with_video == [True, True, True]
        assert len(seeks) == 3
        assert all(video_start <= start < start + duration <= video_start + length for start, duration in seeks)
