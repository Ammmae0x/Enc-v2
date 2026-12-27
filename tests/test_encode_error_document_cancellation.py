"""An in-flight diagnostic file writer must not outlive its own cleanup."""
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import msg_utils


@pytest.mark.parametrize("cancellations", [1, 2, 3])
async def test_cancel_diagnostic_write_does_not_leave_file(monkeypatch, tmp_path, cancellations):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_bot, "report_failed_enc", False)
    monkeypatch.setattr(msg_utils, "edit_message", AsyncMock())
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    paths = []
    real_write = msg_utils._write_file

    def blocked_write(path, content):
        paths.append(Path(path))
        entered.set()
        try:
            if not release.wait(5):
                raise AssertionError("test did not release worker")
            real_write(path, content)
        finally:
            finished.set()

    monkeypatch.setattr(msg_utils, "_write_file", blocked_write)
    # Only a mocked log target; no actual Telegram interaction.
    log = SimpleNamespace(chat_id=1, id=2, reply_document=AsyncMock())
    task = asyncio.create_task(msg_utils.report_encode_status(
        SimpleNamespace(returncode=1), "1:2", b"neutral failure\n" * 400,
        None, 1, log_msg=log, exe_prefix="neutral",
    ))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        for _ in range(cancellations):
            task.cancel()
            await asyncio.sleep(0)
        # Let the event loop finish the already scheduled cleanup in baseline
        # without permitting the delayed writer to create the file yet.
        try:
            await asyncio.wait_for(asyncio.shield(task), 0.1)
        except asyncio.TimeoutError:
            finished_early = False
        except asyncio.CancelledError:
            finished_early = True
        else:
            finished_early = True
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert await asyncio.to_thread(finished.wait, 3)
        assert not paths[0].exists()
        assert not finished_early
        log.reply_document.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(finished.wait, 3)


async def test_diagnostic_writer_failure_still_removes_file(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_bot, "report_failed_enc", False)
    monkeypatch.setattr(msg_utils, "edit_message", AsyncMock())
    real_write = msg_utils._write_file

    def failed_writer(path, content):
        real_write(path, content)
        raise OSError("synthetic write failure")

    monkeypatch.setattr(msg_utils, "_write_file", failed_writer)
    log = SimpleNamespace(chat_id=1, id=2, reply_document=AsyncMock())
    with pytest.raises(OSError, match="synthetic write failure"):
        await msg_utils.report_encode_status(
            SimpleNamespace(returncode=1), "1:2", b"neutral failure\n" * 400,
            None, 1, log_msg=log, exe_prefix="neutral",
        )
    assert not list(tmp_path.glob("*_error.txt"))
    log.reply_document.assert_not_awaited()
