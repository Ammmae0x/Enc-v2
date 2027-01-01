"""An interrupted prefetch promotion must not leak or overwrite ready bytes."""
import asyncio
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_ready", [False, True])
async def test_cancel_during_prefetch_rename_cleans_only_its_own_ready_file(
    tmp_path, monkeypatch, preserve_ready,
):
    manager = dl_helpers.PrefetchManager()
    destination = tmp_path / "source.mkv"
    qid = (1, 23)
    for name in ("_cache_task", "_cache_dl_path", "_cache_stage_path", "_cache_target_qid",
                 "_cache_run_token", "_cache_progress_slot", "_self_cached_qid"):
        monkeypatch.setattr(dl_helpers, name, None)
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(dl_helpers, "_prefetch_heartbeats", {})

    @asynccontextmanager
    async def slot(**kwargs):
        yield

    async def download(*, file_name, message, **kwargs):
        Path(file_name).write_bytes(message.encode())
        return file_name

    monkeypatch.setattr(dl_helpers.tg_gate, "media_download_slot", slot)
    monkeypatch.setattr(dl_helpers.pyro, "download_media", download)
    monkeypatch.setattr(dl_helpers, "_wait_prefetch_memory", lambda _: asyncio.sleep(0, result=True))

    replaced = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original_replace = dl_helpers.os.replace
    first_ready = []

    def controlled_replace(source, target):
        original_replace(source, target)
        if Path(target).suffix == ".ready" and not first_ready:
            first_ready.append(Path(target))
            loop.call_soon_threadsafe(replaced.set)
            # Interrupt the first rename after bytes land on disk, but before
            # the caller has returned from file_io and registered the result.
            assert release.wait(5)

    monkeypatch.setattr(dl_helpers.os, "replace", controlled_replace)
    old = await dl_helpers.download2(str(destination), "old-content", target_qid=qid, stage_as_ready=True)
    new = None
    try:
        await asyncio.wait_for(replaced.wait(), 5)
        assert first_ready[0].is_file()
        assert not manager.has_ready(qid, prune=False)
        assert await asyncio.to_thread(manager.cleanup_orphaned_staging_files, str(tmp_path)) == (0, 0)
        assert first_ready[0].is_file()
        dl_helpers.cancel_prefetch(qid, preserve_ready=preserve_ready)
        new = await dl_helpers.download2(str(destination), "replacement-content", target_qid=qid, stage_as_ready=True)
        await asyncio.wait_for(new, 5)
        assert manager.has_ready(qid)
        new_ready = Path(manager.ready[qid]["ready_path"])
        assert new_ready != first_ready[0], "two runs shared a vulnerable ready path"
    finally:
        release.set()
        await asyncio.gather(old, *([new] if new else []), return_exceptions=True)

    assert not first_ready[0].exists(), "cancel left unregistered cached bytes on disk"
    assert not manager.is_in_flight(qid)
    assert manager.has_ready(qid)
    assert manager.claim_ready(qid, str(destination)) == str(destination)
    assert destination.read_bytes() == b"replacement-content"
