import asyncio
import gc
import sys

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", [TimeoutError, asyncio.CancelledError])
async def test_interrupted_subprocess_wait_observes_reader_group_and_reaps_child(
    monkeypatch, interruption
):
    loop = asyncio.get_running_loop()
    reports = []
    children = []
    spawn = asyncio.create_subprocess_exec
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reports.append(context))

    async def tracked_spawn(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        children.append(proc)
        return proc

    async def interrupted_wait(awaitable, timeout):
        # Interrupt the outer wait before it has begun awaiting the reader group.
        await asyncio.sleep(0)
        raise interruption()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
            patch.setattr(asyncio, "wait_for", interrupted_wait)
            with pytest.raises(interruption):
                await sample_utils.run_subprocess_exec(
                    [sys.executable, "-c", "import time; time.sleep(10)"], timeout=1
                )
        assert len(children) == 1 and children[0].returncode is not None
        gc.collect()
        await asyncio.sleep(0)
        assert reports == []
    finally:
        loop.set_exception_handler(old_handler)


@pytest.mark.asyncio
async def test_bounded_shell_output_keeps_prefix_of_the_chunk_that_crosses_the_limit():
    from bot.utils.os_utils import enshell

    proc, output, error = await enshell(
        [sys.executable, "-c", "print('abcdefghijklmnopqrst', end='')"], max_stdout=12
    )
    assert proc.returncode == 0
    assert output == "abcdefghijkl"
    assert error == ""
