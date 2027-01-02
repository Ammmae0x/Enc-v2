"""Ownership of isolated subprocesses across cancellation and timeout."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import signal

from bot.utils.file_io import await_worker_completion


async def spawn_child(factory, *args, **kwargs):
    """Cancellation must not lose the handle between fork and registration."""
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs.pop("start_new_session", None)
    child = None

    async def create():
        nonlocal child
        child = await factory(*args, **kwargs)
        return child

    try:
        return await await_worker_completion(create())
    except asyncio.CancelledError:
        if child is not None:
            await reap_child(child, drain=True)
        raise


def _group(proc):
    pid = getattr(proc, "pid", None)
    if os.name == "posix" and isinstance(pid, int) and pid > 1:
        try:
            group = os.getpgid(pid)
            if group > 1 and group != os.getpgrp():
                return group
        except ProcessLookupError:
            # The leader may have exited with a descendant still holding a pipe.
            if isinstance(proc, asyncio.subprocess.Process) and pid != os.getpgrp():
                return pid
        except OSError:
            pass
    return None


def _signal(proc, group, force):
    if group:
        try:
            os.killpg(group, signal.SIGKILL if force else signal.SIGTERM)
            return
        except OSError:
            pass
    if getattr(proc, "returncode", None) is None:
        with contextlib.suppress(OSError, AttributeError):
            if force or not hasattr(proc, "terminate"):
                proc.kill()
            else:
                proc.terminate()


async def reap_child(
    proc, *, grace=0.35, drain=False, readers=(), stopped=False, exit_task=None
):
    """Keep existing readers alive or drain unowned pipes, then join the group."""

    async def finish():
        group = _group(proc)
        tasks = [task for task in readers if task is not None]
        if not stopped:
            _signal(proc, group, False)
        if drain and inspect.iscoroutinefunction(getattr(proc, "communicate", None)):
            # Stop writers before collecting the bounded residual pipe contents.
            # Waiting for the transport first can deadlock on a paused stream.
            if isinstance(proc, asyncio.subprocess.Process):
                deadline = asyncio.get_running_loop().time() + grace
                while (
                    proc.returncode is None
                    and asyncio.get_running_loop().time() < deadline
                ):
                    await asyncio.sleep(0.01)
                if group or proc.returncode is None:
                    _signal(proc, group, True)
                group = None
            waiter = asyncio.create_task(proc.communicate())
        else:
            waiter = (
                exit_task if exit_task is not None else asyncio.create_task(proc.wait())
            )
        tasks.append(waiter)
        try:
            _, pending = await asyncio.wait(tasks, timeout=grace)
            # A leader exiting on TERM does not imply that its children exited.
            if (
                group
                or waiter in pending
                or waiter.cancelled()
                or (hasattr(proc, "terminate") and getattr(proc, "returncode", None) is None)
            ):
                _signal(proc, group, True)
            if pending:
                _, pending = await asyncio.wait(pending, timeout=2)
                if pending:
                    logging.getLogger(__name__).warning(
                        "Subprocess cleanup exceeded deadline"
                    )
                    transport = getattr(proc, "_transport", None)
                    if transport is not None:
                        transport.close()
            if waiter.cancelled():
                raise asyncio.CancelledError
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    await await_worker_completion(finish())
