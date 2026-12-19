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
        await asyncio.gather(task, return_exceptions=True)
        raise


@asynccontextmanager
async def temporary_directory(**kwargs):
    folder = await file_io(tempfile.TemporaryDirectory, **kwargs)
    try:
        yield folder.name
    finally:
        await file_io(folder.cleanup)
