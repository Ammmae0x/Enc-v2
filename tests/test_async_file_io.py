"""Local filesystem work must yield control and finish before dependent cleanup."""

import ast
import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot
from bot.utils.file_io import file_io
from bot.workers.handlers import manage, settings


def test_direct_disk_calls_outside_event_loop():
    violations = []
    blocking = set(
        "open os.stat os.remove os.listdir os.path.exists os.path.isfile os.makedirs "
        "os.path.getsize os.replace os.unlink os.path.isdir os.path.islink os.rmdir "
        "file_exists s_remove shutil.rmtree shutil.move shutil.copyfile shutil.copy "
        "shutil.copy2 shutil.disk_usage tempfile.NamedTemporaryFile tempfile.mkdtemp "
        "load_watermark_config is_watermark_configured save_watermark_config apply_watermark_to_ffmpeg_cmd".split()
    )

    class Check(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            pass  # sync helpers run in the worker thread

        def visit_Lambda(self, node):
            pass

        def visit_Call(self, node):
            if isinstance(node.func, (ast.Name, ast.Attribute)):
                name = ast.unparse(node.func)
                if name in blocking or name.endswith((".write_text", ".write_bytes", ".read_text", ".read_bytes")):
                    violations.append(f"{path}:{node.lineno} {name}")
            self.generic_visit(node)

    for path in (Path(__file__).resolve().parents[1] / "bot").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.AsyncFunctionDef):
                Check().visit(node)
    assert not violations, violations


async def test_file_io_waits_for_cancelled_writer(tmp_path):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    path = tmp_path / "output"

    def writer():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        path.write_bytes(b"done")

    task = asyncio.create_task(file_io(writer))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert path.read_bytes() == b"done"


@pytest.mark.parametrize("cancel_count", [2, 3])
async def test_file_io_defers_cleanup_after_repeated_cancellation(tmp_path, cancel_count):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    cleanup = asyncio.Event()
    path = tmp_path / "output"
    results = []

    def writer():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        path.write_bytes(b"finished")

    async def write_then_clean():
        try:
            await file_io(writer)
        finally:
            results.append(path.exists())
            cleanup.set()

    task = asyncio.create_task(write_then_clean())
    try:
        await asyncio.wait_for(started.wait(), 1)
        for _ in range(cancel_count):
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
        assert not cleanup.is_set()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert cleanup.is_set()
    assert results == [True]


@pytest.mark.parametrize("failed", [True, False])
async def test_owner_flag_persistence(monkeypatch, tmp_path, failed):
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(_bot, "smart_remux", True)
    monkeypatch.setattr(manage, "msg_sleep_delete", AsyncMock())
    event = SimpleNamespace(sender_id=123456789)
    if failed:
        monkeypatch.setattr(settings, "atomic_write_text", Mock(return_value=False))
        with pytest.raises(RuntimeError):
            await manage.discap(event, "remux off", None)
        assert _bot.smart_remux
        manage.msg_sleep_delete.assert_not_awaited()
    else:
        await manage.discap(event, "remux off", None)
        assert not _bot.smart_remux
        manage.msg_sleep_delete.assert_awaited_once()
