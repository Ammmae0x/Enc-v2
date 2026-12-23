"""Run local filesystem operations away from Telegram's event loop."""

import asyncio
import tempfile
from contextlib import asynccontextmanager


async def file_io(operation, /, *args, **kwargs):
    """Finish an in-flight operation before cancellation can start file cleanup."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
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
