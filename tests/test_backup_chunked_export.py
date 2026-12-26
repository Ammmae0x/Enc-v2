"""Portable file and gzip formats remain byte-compatible after batching."""
import asyncio
import gzip
import threading
from unittest.mock import AsyncMock

import pytest

from bot.utils import backup_utils as backup
from bot.web import ops
from bot.workers.auto import maintenance


@pytest.mark.parametrize("count", [0, 1, 127, 128, 129, 300])
async def test_export_bytes_and_order(tmp_path, monkeypatch, count):
    payload = {
        "queue": [{"name": f'雪\n"🎥{i}', "entry": (i, None, [True, {}, []])} for i in range(count)],
        "nested": {"subtitle": "hello\r\n", "values": [None, False, 1.25]},
        "empty": [],
    }
    expected = backup.serialize_backup_json(payload).encode()
    path = tmp_path / "snapshot"
    backup.write_backup_file(str(path), payload)
    assert path.read_bytes() == expected
    assert gzip.decompress(maintenance._compress(payload)) == expected
    monkeypatch.setattr(ops.db_utils, "export_portable_backup", AsyncMock(return_value=payload))
    compressed, _, _ = await ops.build_gzip_backup_with_warnings()
    assert gzip.decompress(compressed) == expected


def test_partial_export_does_not_replace_previous_backup(tmp_path):
    path = tmp_path / "previous"
    path.write_bytes(b"original")
    with pytest.raises(TypeError):
        backup.write_backup_file(str(path), {"queue": ["x" * 100] * 128 + [object()]})
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == b"original"


async def test_dashboard_offloads_encoding_and_rejects_nonfinite(monkeypatch):
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = backup.iter_backup_bytes

    def blocked(*args, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        yield from original(*args, **kwargs)

    monkeypatch.setattr(backup, "iter_backup_bytes", blocked)
    monkeypatch.setattr(ops.db_utils, "export_portable_backup", AsyncMock(return_value={"queue": [float("nan")]}))
    task = asyncio.create_task(ops.build_gzip_backup_with_warnings())
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        release.set()
        with pytest.raises(ValueError):
            await task
