"""Screenshot and sheet timestamps must correspond to the delayed video track."""
import shutil
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils import screenshot_utils, sheet_utils


async def test_screenshots_and_sheet_seek_after_video_starts_and_respect_chapters(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    source = tmp_path / "delayed-video.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:d=12",
            "-itsoffset", "5", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=20:d=4",
            "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-threads", "1",
            "-c:a", "aac", str(source),
        ], check=True, timeout=30,
    )
    monkeypatch.setattr(_bot, "chapter_skip_frames", True)
    monkeypatch.setattr(screenshot_utils, "extract_video_chapters", AsyncMock(
        return_value=[{"title": "Opening", "start": 4.0, "end": 6.2}]
    ))
    frames = await screenshot_utils.generate_screenshots(
        str(source), count=3, work_dir=str(tmp_path / "frames"), overlay_timestamps=False
    )
    assert len(frames) == 3
    assert all(6.2 < ts < 9 for ts, _ in frames), [ts for ts, _ in frames]

    render = Mock(wraps=sheet_utils.render_contact_sheet)
    monkeypatch.setattr(sheet_utils, "render_contact_sheet", render)
    out, info = await sheet_utils.generate_contact_sheet(
        str(source), str(tmp_path / "sheet"), sheet_utils.SheetOptions(rows=2, cols=2, as_doc=True),
    )
    assert out and info["duration"] == pytest.approx(12)
    assert all(6.2 < ts < 9 for ts, _ in render.call_args.args[0])
    assert render.call_args.kwargs["duration"] == pytest.approx(4)
    caption = sheet_utils.format_sheet_caption(source.name, sheet_utils.SheetOptions(rows=2, cols=2), info)
    assert "<code>00:00:04</code>" in caption
    assert "<code>00:00:12</code>" not in caption
