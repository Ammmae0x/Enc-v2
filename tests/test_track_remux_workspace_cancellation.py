"""A retired remux session keeps local workspace cleanup ownership."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import conf
from bot.utils import track_utils
from bot.workers.handlers import media_tools


@pytest.mark.parametrize("cancel_phase", ["answer", "cleanup"])
async def test_retired_remux_workspace_cleaned_on_cancellation(tmp_path, monkeypatch, cancel_phase):
    work = tmp_path / "tracks_neutral"
    work.mkdir()
    source = work / "sample.mkv"
    source.write_bytes(b"neutral")
    started = asyncio.Event()
    finish = asyncio.Event()
    cleaned = asyncio.Event()

    class LocalOwner:
        async def clean_download(self):
            if cancel_phase == "cleanup":
                started.set()
                await finish.wait()
            assert source.exists()
            cleaned.set()

    owner = int(conf.OWNER.split()[0])
    session = {
        "owner_id": owner,
        "work_dir": str(work),
        "src": str(source),
        "display_name": "sample.mkv",
        "streams": [{"index": 0, "type": "video", "selected": True}],
        "download_obj": LocalOwner(),
    }
    retired = {}
    monkeypatch.setattr(media_tools, "get_track_session", lambda token: session)

    def pop(token, *, cleanup_dir=True):
        assert cleanup_dir is False
        retired[token] = session
        return session

    monkeypatch.setattr(media_tools, "pop_track_session", pop)
    monkeypatch.setattr(media_tools, "cleanup_track_session_async", track_utils.cleanup_track_session_async)
    monkeypatch.setattr(media_tools, "edit_message", AsyncMock())
    # Fail the neutral local remux intentionally, then exercise final cleanup.
    run = AsyncMock(return_value=(1, "", "fixture"))
    monkeypatch.setattr(media_tools, "run_subprocess_exec", run)

    async def answer(*args, **kwargs):
        if cancel_phase == "answer":
            started.set()
            await finish.wait()

    monkeypatch.setattr(media_tools, "safe_callback_answer", answer)
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=owner),
        message=SimpleNamespace(chat=SimpleNamespace(id=1), id=2),
        data="trk_m_neutral",
        answer=AsyncMock(),
    )
    task = asyncio.create_task(media_tools.tracks_callback(None, query))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert "neutral" in retired
        task.cancel()
        await asyncio.sleep(0)
        if cancel_phase == "cleanup":
            assert not task.done()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert source.exists()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
    assert cleaned.is_set()
    assert not work.exists()
    assert "download_obj" not in session
    if cancel_phase == "answer":
        run.assert_not_awaited()
    else:
        run.assert_awaited_once()
