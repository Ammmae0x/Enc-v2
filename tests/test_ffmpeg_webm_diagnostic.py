import shutil
import subprocess

import pytest

from bot.utils.ffmpeg_errors import diagnose


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg not installed")
def test_incompatible_webm_codec_gives_container_specific_hint(tmp_path):
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi",
            "-i", "testsrc2=size=32x32:rate=5", "-t", "0.5",
            "-c:v", "mpeg4", str(tmp_path / "sample.webm"),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode != 0
    assert "supported for WebM" in result.stderr
    hint = diagnose(result.stderr, result.returncode)
    assert "WebM" in hint
    assert "VP9" in hint
    assert "MKV" in hint
