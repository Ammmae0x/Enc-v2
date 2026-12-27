import asyncio
import threading

import pytest

from bot.utils import os_utils


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_count', [1, 2])
@pytest.mark.parametrize('worker_error', [False, True])
async def test_async_rmtree_keeps_ownership_until_worker_finishes(tmp_path, monkeypatch, cancel_count, worker_error):
    owned = tmp_path / 'owned'
    owned.mkdir()
    (owned / 'frame.bin').write_bytes(b'frame')
    later = tmp_path / 'later'
    later.mkdir()
    (later / 'keep.bin').write_bytes(b'keep')
    real_rmtree = os_utils.shutil.rmtree
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    def gated_rmtree(path, **kwargs):
        if path == owned:
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(5), 'test did not release removal'
                if worker_error:
                    raise OSError('synthetic failure')
                real_rmtree(path, **kwargs)
            finally:
                finished.set()
        else:
            real_rmtree(path, **kwargs)

    monkeypatch.setattr(os_utils.shutil, 'rmtree', gated_rmtree)
    task = asyncio.create_task(os_utils.async_rmtree(owned, later))
    observed = []
    try:
        await asyncio.wait_for(entered.wait(), 3)
        for _ in range(cancel_count):
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            observed.append((task.done(), finished.is_set()))
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert await asyncio.to_thread(finished.wait, 3)
    # The caller's finally-block can now safely release its workspace lease.
    assert observed == [(False, False)] * cancel_count
    assert later.joinpath('keep.bin').read_bytes() == b'keep'
    assert owned.exists() is worker_error
    if not worker_error:
        owned.mkdir()
        owned.joinpath('new.bin').write_bytes(b'new owner')
        assert owned.joinpath('new.bin').read_bytes() == b'new owner'


@pytest.mark.asyncio
async def test_async_rmtree_skips_blank_and_continues_after_failure(tmp_path, monkeypatch):
    broken = tmp_path / 'broken'
    healthy = tmp_path / 'healthy'
    broken.mkdir()
    healthy.mkdir()
    real_rmtree = os_utils.shutil.rmtree

    def remove(path, **kwargs):
        if path == broken:
            raise OSError('synthetic failure')
        real_rmtree(path, **kwargs)

    monkeypatch.setattr(os_utils.shutil, 'rmtree', remove)
    await os_utils.async_rmtree(None, '', broken, healthy)
    assert broken.is_dir()
    assert not healthy.exists()
