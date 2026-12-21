from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils.sample_utils import TrimNoVideoFramesError
from bot.workers.handlers import media_tools, media_trim


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receipts", "no_video_parts", "summary"),
    [
        ([True, True, True], [], "✅ `Split completed: uploaded 3/3 parts.`"),
        ([False, True, False], [], "⚠️ `Split incomplete: uploaded 1/3 parts. Failed parts: 1, 3.`"),
        ([False, False, False], [], "❌ `Split upload failed: uploaded 0/3 parts. Failed parts: 1, 2, 3.`"),
        (
            [True, False], [1],
            "⚠️ `Split incomplete: uploaded 1/3 parts. Failed parts: 1, 3. No video frames in parts: 1.`",
        ),
        (
            [], [1, 2, 3],
            "❌ `Split failed: uploaded 0/3 parts. Failed parts: 1, 2, 3. No video frames in parts: 1, 2, 3.`",
        ),
    ],
)
async def test_split_status_reports_the_parts_that_were_delivered(monkeypatch, receipts, no_video_parts, summary):
    event = SimpleNamespace(id=1)
    status = SimpleNamespace(id=2)
    editor = AsyncMock()
    upload = AsyncMock(side_effect=receipts)

    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _event: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _sender: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=status))
    monkeypatch.setattr(media_tools, "edit_message", editor)
    monkeypatch.setattr(
        media_tools,
        "_acquire_media_source",
        AsyncMock(return_value=("input.mp4", "input.mp4", None, event)),
    )
    monkeypatch.setattr(
        media_tools,
        "probe_media_details",
        AsyncMock(return_value={"duration": 180.0, "has_audio": True}),
    )
    monkeypatch.setattr(
        media_tools,
        "run_trim_clip",
        AsyncMock(side_effect=[
            TrimNoVideoFramesError("no video frames") if n in no_video_parts else f"part{n}.mp4"
            for n in range(1, 4)
        ]),
    )
    monkeypatch.setattr(media_tools, "extract_chat_id", lambda _msg: 5)
    monkeypatch.setattr(
        media_tools,
        "uploader",
        lambda *_args: SimpleNamespace(start=upload, is_cancelled=False),
    )
    monkeypatch.setattr(media_tools, "async_rmtree", AsyncMock())

    await media_trim.split_cmd(event, "-m 1", None)

    assert upload.await_count == len(receipts)
    assert editor.await_args.args == (status, summary)
