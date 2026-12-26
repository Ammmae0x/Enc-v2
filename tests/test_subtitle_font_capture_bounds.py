"""The font attachment helper should retain only its advertised output limits."""
import sys
import tracemalloc

import pytest

from bot.utils.sub_utils import _run_subprocess_in_cwd


@pytest.mark.asyncio
async def test_font_capture_bounds_during_execution(tmp_path):
    code = (
        "import os,sys\n"
        "assert os.path.realpath(os.getcwd()) == os.path.realpath(sys.argv[1])\n"
        "sys.stdout.buffer.write(b'begin' + b'o' * 8_000_000)\n"
        "sys.stderr.buffer.write(b'e' * 8_000_000 + b'end')\n"
        "sys.exit(7)\n"
    )
    tracemalloc.start()
    try:
        rc, out, err = await _run_subprocess_in_cwd(
            [sys.executable, "-c", code, str(tmp_path)],
            cwd=str(tmp_path), timeout=15,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert (rc, out, err) == (7, "begin" + "o" * 65_531, "e" * 65_533 + "end")
    assert peak < 2 * 1024 * 1024, f"retained capture peak {peak:,} bytes"
