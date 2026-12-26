import asyncio
import gc
import sys

import pytest

from bot.utils import sample_utils


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", [TimeoutError, asyncio.CancelledError])
@pytest.mark.parametrize("runner", ["sample", "subtitle_cwd"])
async def test_interrupted_subprocess_wait_observes_reader_group_and_reaps_child(
    monkeypatch, interruption, runner, tmp_path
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
                argv = [sys.executable, "-c", "import time; time.sleep(10)"]
                if runner == "subtitle_cwd":
                    from bot.utils.sub_utils import _run_subprocess_in_cwd

                    await _run_subprocess_in_cwd(argv, cwd=str(tmp_path), timeout=1)
                else:
                    await sample_utils.run_subprocess_exec(argv, timeout=1)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("runner", ["sample", "shell"])
@pytest.mark.parametrize("stdout_limit,stderr_limit", [(0, 1), (8193, 8193), (32768, 0)])
async def test_captured_output_preserves_byte_bounds_and_decoding(runner, stdout_limit, stderr_limit):
    from bot.utils.os_utils import enshell

    # Exercise a split UTF-8 character at either retained-byte boundary,
    # chunks beyond the retained cap, and the existing unbounded stderr mode.
    raw_stdout = b"a" * 8192 + "雪".encode() + b"b" * 20000
    raw_stderr = b"x" * 8192 + "界".encode() + b"y" * 8192
    command = [
        sys.executable, "-c",
        "import sys; sys.stdout.buffer.write(b'a'*8192 + bytes.fromhex('e99baa') + b'b'*20000); "
        "sys.stderr.buffer.write(b'x'*8192 + bytes.fromhex('e7958c') + b'y'*8192); sys.exit(7)",
    ]
    invoke = sample_utils.run_subprocess_exec if runner == "sample" else enshell
    status, stdout, stderr = await invoke(
        command, max_stdout=stdout_limit, max_stderr=stderr_limit,
    )
    assert (status if runner == "sample" else status.returncode) == 7
    expected_stderr = raw_stderr[-stderr_limit:] if stderr_limit > 0 else raw_stderr
    assert stdout == raw_stdout[:stdout_limit].decode("utf-8", errors="replace")
    assert stderr == expected_stderr.decode("utf-8", errors="replace")
