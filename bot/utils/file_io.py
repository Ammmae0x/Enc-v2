"""Run local filesystem operations away from Telegram's event loop."""

import asyncio
import os
import stat
import tempfile
from contextlib import asynccontextmanager


def advise_clean_file_cache(path: str) -> bool:
    """Request eviction of clean pages only; never read, write or remove file data."""
    if not hasattr(os, "posix_fadvise") or not hasattr(os, "POSIX_FADV_DONTNEED"):
        return False
    fd = None
    try:
        # The transient admission retry may see a just-changed path. Do not
        # follow a symlink or block opening a FIFO/device in that case.
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        return True
    except (OSError, ValueError):
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def read_size_limited_file(path, max_bytes: int, size_hint: int) -> bytes:
    """Read at most max_bytes + 1; the extra byte signals an oversized file.

    A recent size hint keeps ordinary small reads small. If the file grew,
    consume only the remaining budget instead of truncating a valid image.
    """
    cap = max_bytes + 1
    first_size = min(cap, max(1, size_hint + 1))
    with open(path, "rb") as stream:
        data = stream.read(first_size)
        if len(data) == first_size and first_size < cap:
            data += stream.read(cap - first_size)
        return data


async def await_worker_completion(operation):
    """Keep an owned worker coroutine alive until its effects have stopped."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A later cancellation must not cancel the task wrapping the thread.
        # The thread would keep writing even after the caller began cleanup.
        completion = asyncio.gather(task, return_exceptions=True)
        while not completion.done():
            try:
                await asyncio.shield(completion)
            except asyncio.CancelledError:
                continue
        raise


async def file_io(operation, /, *args, **kwargs):
    """Finish an in-flight operation before cancellation can start file cleanup."""
    return await await_worker_completion(asyncio.to_thread(operation, *args, **kwargs))


@asynccontextmanager
async def temporary_directory(**kwargs):
    folder = None

    def create_folder():
        nonlocal folder
        folder = tempfile.TemporaryDirectory(**kwargs)

    try:
        # Creation may finish after cancellation was requested. Keep the
        # object in this owner rather than discarding the cancelled result.
        await file_io(create_folder)
        yield folder.name
    finally:
        if folder is not None:
            await file_io(folder.cleanup)
