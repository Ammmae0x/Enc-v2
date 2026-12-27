"""Popped track sessions must settle owned cleanup even when the caller leaves."""

import asyncio

import pytest

from bot.utils.track_utils import cleanup_track_session_async


@pytest.mark.parametrize("cleanup_dir", [True, False])
async def test_track_cleanup_settles_repeated_cancellation(tmp_path, cleanup_dir):
    work = tmp_path / "tracks_neutral"
    work.mkdir()
    local = work / "sample.bin"
    local.write_bytes(b"neutral")
    started = asyncio.Event()
    finish = asyncio.Event()
    cleaned = asyncio.Event()

    class LocalOwner:
        async def clean_download(self):
            started.set()
            await finish.wait()
            assert local.exists()
            cleaned.set()

    session = {"work_dir": str(work), "download_obj": LocalOwner()}
    task = asyncio.create_task(cleanup_track_session_async(session, cleanup_dir=cleanup_dir))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert local.exists()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert cleaned.is_set()
    assert work.exists() is not cleanup_dir
    assert "download_obj" not in session


@pytest.mark.parametrize("cleanup_dir", [True, False])
@pytest.mark.parametrize("failure", [False, True])
async def test_track_cleanup_success_or_failure(tmp_path, cleanup_dir, failure):
    work = tmp_path / "tracks_neutral"
    work.mkdir()
    calls = []

    class LocalOwner:
        async def clean_download(self):
            calls.append(True)
            if failure:
                raise OSError("simulated local cleanup failure")

    session = {"work_dir": str(work), "download_obj": LocalOwner()}
    await cleanup_track_session_async(session, cleanup_dir=cleanup_dir)
    await cleanup_track_session_async(session, cleanup_dir=cleanup_dir)
    assert calls == [True]
    assert work.exists() is not cleanup_dir
    assert "download_obj" not in session


async def test_track_cleanup_owner_reports_cancellation(tmp_path):
    work = tmp_path / "tracks_neutral"
    work.mkdir()

    class LocalOwner:
        async def clean_download(self):
            raise asyncio.CancelledError()

    session = {"work_dir": str(work), "download_obj": LocalOwner()}
    with pytest.raises(asyncio.CancelledError):
        await cleanup_track_session_async(session)
    assert not work.exists()
    assert "download_obj" not in session
