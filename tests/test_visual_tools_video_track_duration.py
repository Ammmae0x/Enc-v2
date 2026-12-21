"""Screenshot and sheet positions must land inside the visual track."""

import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from bot.utils.screenshot_utils import generate_screenshots
from bot.utils import sheet_utils


@pytest.mark.asyncio
async def test_screenshots_and_sheet_ignore_an_audio_only_tail(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "audio-tail.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=20:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:d=15",
            "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-c:a", "aac",
            "-threads", "1", str(source),
        ],
        check=True, timeout=30,
    )
    frames = await generate_screenshots(
        str(source), count=4, work_dir=str(tmp_path / "frames"), overlay_timestamps=False,
    )
    render = Mock(wraps=sheet_utils.render_contact_sheet)
    monkeypatch.setattr(sheet_utils, "render_contact_sheet", render)
    out, info = await sheet_utils.generate_contact_sheet(
        str(source), str(tmp_path / "sheet"), sheet_utils.SheetOptions(rows=2, cols=2, as_doc=True),
    )
    assert len(frames) == 2 and all(0 <= ts < 1.0 for ts, _ in frames)
    assert Path(out).is_file()
    assert info["duration"] == pytest.approx(15.0)
    assert render.call_args.kwargs["duration"] == pytest.approx(1.0)
