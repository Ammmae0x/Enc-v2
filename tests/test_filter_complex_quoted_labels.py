import shutil
import subprocess

import pytest

from bot.utils.video_filters import _insert_into_filter_complex


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg not installed")
def test_quoted_output_label_does_not_swallow_injected_filter():
    metadata = "metadata=mode=add:key=title:value='[vout]'"
    graph = f"[0:v]{metadata}[vout]"

    def frame_hash(filter_graph):
        return subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi",
                "-i", "testsrc2=size=48x48:rate=5", "-filter_complex",
                filter_graph, "-map", "[vout]", "-frames:v", "1",
                "-f", "hash", "-hash", "md5", "-",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout

    injected = _insert_into_filter_complex(graph, "hflip")
    expected = frame_hash(f"[0:v]{metadata},hflip[vout]")
    assert expected != frame_hash(graph)
    assert frame_hash(injected) == expected
