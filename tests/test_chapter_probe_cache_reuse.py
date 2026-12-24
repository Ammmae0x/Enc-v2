"""Reuse measured local chapters without launching a second FFprobe."""
import asyncio
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

from bot.utils import frame_selection, media_profile


@pytest.fixture
def chapter_sources(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")
    bare = tmp_path / "bare.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:r=12:d=2",
                    "-c:v", "libx264", "-threads", "1", str(bare)], check=True, timeout=20)
    with_chapters = tmp_path / "chapters.mkv"
    metadata = tmp_path / "chapters.txt"
    metadata.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle=Intro\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=500\nEND=2000\ntitle=Main\n")
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(bare), "-f", "ffmetadata", "-i", str(metadata),
                    "-map", "0", "-map_chapters", "1", "-c", "copy", str(with_chapters)], check=True, timeout=20)
    return bare, with_chapters


@pytest.mark.parametrize("has_chapters", [False, True])
async def test_chapter_cache_matches_standalone_without_second_probe(monkeypatch, chapter_sources, has_chapters):
    path = str(chapter_sources[has_chapters])
    media_profile.clear_media_profile_cache()
    standalone = await frame_selection.extract_video_chapters(path)
    await media_profile.probe_media_profile(path, raise_on_error=True)
    assert bool(standalone) is has_chapters
    spawn = AsyncMock(side_effect=AssertionError("redundant chapter probe"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert await frame_selection.extract_video_chapters(path) == standalone
    spawn.assert_not_awaited()


async def test_chapter_cache_not_reused_after_file_replacement(monkeypatch, chapter_sources, tmp_path):
    bare, with_chapters = chapter_sources
    target = tmp_path / "active.mkv"
    shutil.copyfile(with_chapters, target)
    assert (await media_profile.probe_media_profile(str(target), raise_on_error=True))["chapters"]
    replacement = tmp_path / "replacement.mkv"
    shutil.copyfile(bare, replacement)
    replacement.replace(target)
    spawn = AsyncMock(wraps=asyncio.create_subprocess_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert await frame_selection.extract_video_chapters(str(target)) == []
    spawn.assert_awaited_once()
