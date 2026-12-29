"""Built-in video presets must not encode an attached cover as another video."""

import json
import shlex
import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils.preset_utils import BUILTIN_PRESETS
from bot.workers.encoders.encode import apply_cgroup_tune


@pytest.mark.parametrize(("name", "expected"), [
    ("hevc720_railway", "0:V:0"), ("hevc720_fast", "0:V:0"), ("hevc720_10bit", "0:V:0"),
    ("av1_railway720", "0:V:0"), ("av1_railway720_hq", "0:V:0"),
    ("av1_railway720_fast", "0:V:0"),
    ("anime10", "0:V"), ("fast720", "0:V"), ("mobile_h264", "0:V"), ("svtav1", "0:V"),
])
def test_builtin_video_map_ignores_attached_pictures(name, expected):
    command = shlex.split(BUILTIN_PRESETS[name]["command"])
    maps = [command[i + 1] for i, token in enumerate(command[:-1]) if token == "-map"]
    assert expected in maps
    assert not any(m.startswith("0:v") for m in maps)
    assert "0:a?" in maps and "0:s?" in maps


def _run(argv):
    return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=30)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
@pytest.mark.parametrize("video_count", [1, 2])
def test_mobile_builtin_encodes_the_video_not_the_mp4_cover(tmp_path, video_count):
    cover, source, output = tmp_path / "cover.jpg", tmp_path / "source.mp4", tmp_path / "output.mp4"
    with Image.new("RGB", (32, 32), "red") as image:
        image.save(cover)
    args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=10:duration=0.3"]
    if video_count == 2:
        args += ["-f", "lavfi", "-i", "color=c=blue:size=96x64:rate=10:duration=0.3"]
    args += ["-i", str(cover)]
    for index in range(video_count + 1):
        args += ["-map", f"{index}:v"]
    args += ["-c:v", "libx264", "-threads", "1", f"-c:v:{video_count}", "copy",
             f"-disposition:v:{video_count}", "attached_pic", str(source)]
    _run(args)
    source_profile = json.loads(_run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)]).stdout)
    assert sum(s.get("disposition", {}).get("attached_pic", 0) for s in source_profile["streams"]) == 1
    cmd = shlex.split(BUILTIN_PRESETS["mobile_h264"]["command"].format(source, output))
    tuned, _ = apply_cgroup_tune(cmd, cgroup_mem_bytes=1024**3, cgroup_vcpus=2)
    _run(tuned)
    profile = json.loads(_run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)]).stdout)
    videos = [s for s in profile["streams"] if s["codec_type"] == "video"]
    assert len(videos) == video_count
    assert all(video["width"] == 96 and video["height"] == 64 for video in videos)
    assert all(not video["disposition"]["attached_pic"] for video in videos)
