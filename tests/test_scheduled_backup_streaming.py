"""Scheduled backup should not retain an in-memory gzip or payload during upload."""

import gzip
import json
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import conf
from bot.utils import backup_utils, db_utils
from bot.workers.auto import maintenance


@pytest.mark.parametrize("check", ["no_bytesio", "release_payload"])
async def test_scheduled_backup_streams_to_owned_file(monkeypatch, check):
    class Payload(dict):
        pass

    payload_refs = []
    paths = []

    async def export():
        payload = Payload(queue=[{"name": "neutral 🎥.mkv"}], batch_queue=[], version=1)
        payload_refs.append(weakref.ref(payload))
        return payload

    async def send(**kwargs):
        target = Path(kwargs["document"])
        paths.append(target)
        assert target.is_file()
        assert json.loads(gzip.decompress(target.read_bytes())) == {
            "queue": [{"name": "neutral 🎥.mkv"}], "batch_queue": [], "version": 1,
        }
        if check == "release_payload":
            assert payload_refs[0]() is None, "complete backup payload was kept during upload"

    def forbidden_buffer():
        pytest.fail("scheduled backup allocated a complete gzip buffer")

    monkeypatch.setattr(conf, "OWNER", "123456789")
    monkeypatch.setattr(db_utils, "export_portable_backup", export)
    if check == "no_bytesio":
        monkeypatch.setattr(maintenance, "io", SimpleNamespace(BytesIO=forbidden_buffer))
    else:
        # Deterministically model a completed executor work item whose callable
        # and arguments have not yet been released by the worker thread.
        retained_calls = []
        real_file_io = maintenance.file_io

        async def retaining_file_io(operation, *args, **kwargs):
            retained_calls.append((operation, args, kwargs))
            return await real_file_io(operation, *args, **kwargs)

        monkeypatch.setattr(maintenance, "file_io", retaining_file_io)
    client = SimpleNamespace(send_document=AsyncMock(side_effect=send))
    await maintenance.send_backup(123456789, client)
    assert client.send_document.await_count == 1
    assert len(paths) == 1 and not paths[0].exists()


async def test_stream_size_limit_still_cleans_partial_file(monkeypatch):
    # The real streaming limit is measured on expanded JSON, not gzip bytes.
    chunk = b"x" * (1024 * 1024)
    paths = []
    real_compress = maintenance._compress

    def compress(payload, target=None):
        if target is not None:
            paths.append(Path(target))
            return real_compress(payload, target)
        return real_compress(payload)

    monkeypatch.setattr(conf, "OWNER", "123456789")
    monkeypatch.setattr(db_utils, "export_portable_backup", AsyncMock(return_value={"queue": []}))
    monkeypatch.setattr(backup_utils, "iter_backup_bytes", lambda _payload: (chunk for _ in range(26)))
    monkeypatch.setattr(maintenance, "_compress", compress)
    client = SimpleNamespace(send_document=AsyncMock())
    with pytest.raises(ValueError, match="25 MiB"):
        await maintenance.send_backup(123456789, client)
    client.send_document.assert_not_awaited()
    assert len(paths) == 1 and not paths[0].parent.exists()
