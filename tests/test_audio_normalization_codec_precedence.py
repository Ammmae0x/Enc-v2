"""Audio normalization follows the codec FFmpeg will actually use."""

import shutil
import subprocess

import pytest

from bot.utils.audio_utils import apply_loudnorm_to_ffmpeg_cmd

STATS = {
    "input_i": -23.4, "input_tp": -4.12, "input_lra": 8.5,
    "input_thresh": -34.2, "target_offset": 0.15,
}


@pytest.mark.parametrize(
    ("flags", "final_copy"),
    [
        (["-c:a", "copy", "-c:a", "aac"], False),
        (["-c:a", "aac", "-c", "copy"], True),
        (["-c:a:0", "copy", "-codec:a:0", "aac"], False),
    ],
)
def test_loudnorm_respects_last_matching_codec(tmp_path, flags, final_copy):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg not installed")
    source = tmp_path / "source.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-c:a", "aac", str(source)],
        check=True, timeout=20,
    )
    cmd = ["ffmpeg", "-v", "error", "-i", str(source), *flags, str(tmp_path / "out.mkv")]
    args, note = apply_loudnorm_to_ffmpeg_cmd(cmd, STATS)
    if final_copy:
        assert note is None and args == cmd
        args, note = apply_loudnorm_to_ffmpeg_cmd(cmd, STATS, force_reencode_audio=True)
    assert note and "-af" in args
    subprocess.run(args, check=True, timeout=20)
