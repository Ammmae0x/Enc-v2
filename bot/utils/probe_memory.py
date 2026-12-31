"""Memory pressure watcher for disposable local media subprocesses."""
from __future__ import annotations

import asyncio
import logging

from bot.utils.file_io import file_io

LOG = logging.getLogger(__name__)
_MIB = 1024**2
_POLL_SECONDS = 0.1
_STOP_FREE_BYTES = 128 * _MIB


class ProbeHeadroomError(RuntimeError):
    """Optional probe was blocked or stopped by its memory budget."""


async def run_watched_probe(operation, *, memory, read_memory, stage):
    """Cancel and reap optional work if a known small budget is exhausted.

    The operation owns subprocess teardown on cancellation. Do not return
    until its cleanup has finished, even on repeated cancellation.
    """
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    if type(limit) not in (int, float) or not 0 < limit <= 1024 * _MIB:
        return await operation()

    task = asyncio.create_task(operation())
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_POLL_SECONDS)
            if done:
                return task.result()
            try:
                current = await file_io(read_memory)
            except (OSError, TypeError, ValueError):
                continue
            if task.done():
                return task.result()
            available = current.get("available_bytes")
            if available is None:
                available = current.get("free_bytes")
            if type(available) in (int, float) and available < _STOP_FREE_BYTES:
                LOG.warning(
                    "[%s] Cancelling temporary probe: %.0f MiB RAM headroom",
                    stage, max(0, available) / _MIB,
                )
                raise ProbeHeadroomError(f"Insufficient headroom during {stage} probe")
    finally:
        if not task.done():
            task.cancel()
        completion = asyncio.gather(task, return_exceptions=True)
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError:
            while not completion.done():
                try:
                    await asyncio.shield(completion)
                except asyncio.CancelledError:
                    continue
            raise
