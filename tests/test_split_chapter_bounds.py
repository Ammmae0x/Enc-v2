"""Chapter splits only produce clips that contain source media."""

import shutil
import subprocess

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
async def test_chapter_split_clips_to_probed_video_duration(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    metadata = tmp_path / "chapters.txt"
    metadata.write_text(
        ";FFMETADATA1\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=Intro\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1500\nEND=1750\ntitle=Middle\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1900\nEND=2500\ntitle=TinyTail\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=4000\nEND=5000\ntitle=Outside\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=12:d=2",
            "-f", "ffmetadata", "-i", str(metadata), "-map", "0:v",
            "-map_metadata", "1", "-map_chapters", "1", "-c:v", "libx264",
            "-threads", "1", str(source),
        ],
        check=True,
        timeout=30,
    )
    meta = await sample_utils.probe_media_details(str(source))
    assert meta["duration"] == pytest.approx(2.0)
    assert len(meta["chapters"]) == 4
    assert sample_utils.compute_split_ranges(
        meta["duration"], chapters=meta["chapters"]
    ) == [(0.0, 1.0, "Ch01_Intro"), (1.5, 1.75, "Ch02_Middle")]


def test_chapter_split_keeps_a_partial_chapter_with_enough_video():
    assert sample_utils.compute_split_ranges(
        2.0, chapters=[{"start": 1.5, "end": 3.0, "title": "Ending"}]
    ) == [(1.5, 2.0, "Ch01_Ending")]
