"""Still extraction bounds all FFmpeg stages, retaining real image output."""
import shutil
import subprocess

import pytest
from PIL import Image

from bot.utils import compare_utils, os_utils


@pytest.fixture
def source(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=12:d=3",
         "-c:v", "libx264", "-threads", "1", str(clip)],
        check=True, timeout=20,
    )
    return clip


def assert_thread_budget(argv):
    i = argv.index("-i")
    before, after = argv[:i], argv[i + 2:]
    assert before[before.index("-threads") + 1] == "1"
    assert before[before.index("-filter_threads") + 1] == "1"
    assert after[after.index("-threads") + 1] == "1"


@pytest.mark.parametrize("kind", ["smart", "legacy", "cover", "compare"])
async def test_still_helpers_bound_input_and_filter_threads(monkeypatch, tmp_path, source, kind):
    calls = []
    monkeypatch.setattr(os_utils, "_helper_ffmpeg_threads", lambda: 1)
    monkeypatch.setattr(os_utils, "_wrap_helper_ffmpeg_priority", lambda args: args)
    original_shell = os_utils.enshell
    original_exec = compare_utils.run_subprocess_exec

    async def shell(argv, *args, **kwargs):
        if isinstance(argv, list) and argv[0] == "ffmpeg" and "-frames:v" in argv:
            calls.append(argv)
        return await original_shell(argv, *args, **kwargs)

    async def execute(argv, *args, **kwargs):
        calls.append(argv)
        return await original_exec(argv, *args, **kwargs)

    monkeypatch.setattr(os_utils, "enshell", shell)
    monkeypatch.setattr(compare_utils, "run_subprocess_exec", execute)
    out = tmp_path / ("frame.png" if kind == "compare" else "frame.jpg")
    if kind == "smart":
        assert await os_utils.select_best_video_thumbnail(str(source), str(out), duration=3)
    elif kind == "legacy":
        assert await os_utils.get_video_thumbnail(str(source), str(out), duration=3, force_legacy=True)
    elif kind == "cover":
        assert await os_utils.prepare_hd_video_cover(str(source), output=str(out), timestamp=0.5)
    else:
        assert await compare_utils._extract_single_frame_png(str(source), 0.5, str(out), vf="scale=160:-2")
    assert calls
    for argv in calls:
        assert_thread_budget(argv)
    with Image.open(out) as image:
        assert image.width > 0 and image.height > 0
