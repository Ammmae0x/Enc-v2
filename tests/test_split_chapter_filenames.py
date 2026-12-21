"""Chapter cuts keep distinct, writable names when source and chapter titles are long."""

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.workers.handlers import media_tools, media_trim


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["Intro", "مقدمة طويلة " * 15])
async def test_split_uploads_chapters_with_valid_output_names(monkeypatch, tmp_path, title):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")

    monkeypatch.chdir(tmp_path)
    source = tmp_path / (("حلقة " * 18).strip() + ".mkv")
    metadata = tmp_path / "chapters.txt"
    metadata.write_text(
        ";FFMETADATA1\n"
        f"[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle={title.strip()}\n"
        f"[CHAPTER]\nTIMEBASE=1/1000\nSTART=1000\nEND=2000\ntitle={title.strip()}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=64x64:r=12:d=2",
            "-f", "ffmetadata", "-i", str(metadata), "-map", "0:v", "-map_chapters", "1",
            "-c:v", "libx264", "-threads", "1", str(source),
        ],
        check=True,
        timeout=30,
    )
    event = SimpleNamespace(id=1)
    status = SimpleNamespace(id=2)
    editor = AsyncMock()
    uploaded = []

    async def upload(_chat, path, *_args, **_kwargs):
        file = Path(path)
        assert file.stat().st_size > 0
        uploaded.append(file.name)
        return True

    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=status))
    monkeypatch.setattr(media_tools, "edit_message", editor)
    monkeypatch.setattr(
        media_tools, "_acquire_media_source",
        AsyncMock(return_value=(str(source), source.name, None, event)),
    )
    monkeypatch.setattr(media_tools, "extract_chat_id", lambda _: 5)
    monkeypatch.setattr(
        media_tools, "uploader", lambda *_: SimpleNamespace(start=upload, is_cancelled=False),
    )

    await media_trim.split_cmd(event, "-ch -enc", None)

    assert editor.await_args.args == (status, "✅ `Split completed: uploaded 2/2 parts.`")
    assert len(set(uploaded)) == 2
    for index, filename in enumerate(uploaded, start=1):
        assert f"_Ch{index:02d}_" in filename
        assert filename.endswith(".mp4")
        assert len(filename.encode("utf-8")) <= 255
        if title == "Intro":
            assert filename == f"{source.stem}_Ch{index:02d}_Intro.mp4"
