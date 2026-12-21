"""MP4 track policy follows the codec FFmpeg will use on each subtitle output."""

import shutil

import pytest

from bot.utils import media_profile, media_sampling, track_utils


@pytest.mark.parametrize(("codec_args", "rule", "expected"), [
    (["-c:s", "mov_text", "-c", "copy"], {}, []),
    (["-c", "copy", "-c:s", "mov_text"], {}, ["eng", "jpn"]),
    (["-c", "copy", "-c:s:0", "mov_text"], {}, ["eng"]),
    (["-c", "copy", "-c:s:0", "mov_text"], {"default_sub_lang": "jpn"}, ["jpn"]),
])
async def test_mp4_track_policy_uses_effective_subtitle_codec(tmp_path, codec_args, rule, expected):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    src, out = str(tmp_path / "source.mkv"), str(tmp_path / "output.mp4")
    cue = tmp_path / "cue.srt"
    cue.write_text("1\n00:00:00,000 --> 00:00:00,900\nExample\n", encoding="utf-8")
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=1",
        "-i", cue, "-map", "0:v", "-map", "1:s", "-map", "1:s",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=jpn",
        "-c:v", "libx264", "-threads", 1, "-c:s", "ass", src,
    )
    meta = await media_profile.probe_media_profile(src)
    cmd = ["ffmpeg", "-i", src, *codec_args, out]
    maps, _ = track_utils.build_map_from_track_policy(meta, {"enabled": True, **rule}, out_ext=".mp4", cmd=cmd)
    await media_sampling.run("-i", src, *maps, *codec_args, out)
    final = await media_profile.probe_media_profile(out)
    assert [s["tags"]["language"] for s in final["subtitle_streams"]] == expected
