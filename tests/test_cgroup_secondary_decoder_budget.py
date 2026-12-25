"""Every local video input in a small-container overlay needs its own decoder cap."""
import shlex
import shutil
import subprocess

import pytest

from bot.workers.encoders.encode_cmd import apply_cgroup_tune


def _cmd(src, other, secondary=(), codec="libx264"):
    return ["ffmpeg", "-threads:v", "1", "-i", str(src), *secondary, "-i", str(other),
            "-filter_complex", "[0:v][1:v]overlay", "-c:v", codec, "-crf", "28", "out.mkv"]


@pytest.mark.parametrize("as_string", [False, True])
@pytest.mark.parametrize("flags,expected", [
    ([], ["-threads:v", "2"]),
    (["-ss", "1"], ["-threads:v", "2", "-ss", "1"]),
    (["-threads:v:0", "1"], ["-threads:v", "2", "-threads:v:0", "1"]),
    (["-threads", "1"], ["-threads", "1"]),
    (["-threads:v", "1"], ["-threads:v", "1"]),
    (["-hwaccel", "auto"], ["-hwaccel", "auto"]),
    (["-hwaccel:v:0", "auto"], ["-hwaccel:v:0", "auto"]),
])
def test_secondary_video_input_preserves_scoped_overrides(tmp_path, as_string, flags, expected):
    primary = tmp_path / "first.mkv"
    secondary = tmp_path / "second input.mp4"
    primary.touch()
    secondary.touch()
    cmd = _cmd(primary, secondary, flags)
    tuned, _ = apply_cgroup_tune(shlex.join(cmd) if as_string else cmd,
                                cgroup_mem_bytes=1024**3, cgroup_vcpus=8)
    if as_string:
        tuned = shlex.split(tuned)
    first, second = [i for i, token in enumerate(tuned) if token == "-i"]
    assert tuned[1:first] == ["-threads:v", "1"]
    assert tuned[first+2:second] == expected
    after = tuned[second+2:]
    assert after[after.index("-threads")+1] == "2"
    assert after[after.index("-crf")+1] == "28"


def test_nonvideo_missing_or_ample_ram_stays_unchanged(tmp_path):
    src = tmp_path / "first.mkv"
    other = tmp_path / "second.mp4"
    image = tmp_path / "logo.png"
    src.touch()
    other.touch()
    image.touch()
    for path, mem in ((image, 1024**3), (tmp_path / "absent.mp4", 1024**3), (other, 8*1024**3)):
        tuned, _ = apply_cgroup_tune(_cmd(src, path), cgroup_mem_bytes=mem, cgroup_vcpus=2)
        a, b = [i for i, tok in enumerate(tuned) if tok == "-i"]
        assert tuned[a+2:b] == []
    copied = _cmd(src, other, codec="copy")
    assert apply_cgroup_tune(copied, cgroup_mem_bytes=1024**3, cgroup_vcpus=2) == (copied, None)


def test_local_overlay_output_is_unchanged(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    src = tmp_path / "fixture.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=480x270:r=24:d=1",
                    "-an", "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", str(src)],
                   check=True, timeout=30)
    common = ["ffmpeg", "-v", "error", "-threads:v", "2", "-i", str(src), "-i", str(src),
              "-filter_complex", "[0:v]scale=320:180[a];[1:v]scale=160:90[b];[a][b]overlay=0:0",
              "-filter_complex_threads", "2", "-an", "-c:v", "libx264", "-preset", "fast",
              "-crf", "28", "-threads", "2"]
    before, after = tmp_path / "before.mp4", tmp_path / "after.mp4"
    subprocess.run(common + [str(before)], check=True, timeout=30)
    tuned, _ = apply_cgroup_tune(common + [str(after)], cgroup_mem_bytes=4 * 1024**3, cgroup_vcpus=2)
    indexes = [i for i, v in enumerate(tuned) if v == "-i"]
    assert tuned[indexes[0]+2:indexes[1]] == ["-threads:v", "2"]
    subprocess.run(tuned, check=True, timeout=30)
    assert before.read_bytes() == after.read_bytes()
