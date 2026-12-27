"""Local crop diagnostics must not require full-stream memory."""
import asyncio
import sys
import tracemalloc

import pytest

from bot.utils import os_utils, video_filters


def _local_probe(monkeypatch, script, *, read_limit=None):
    spawn = asyncio.create_subprocess_exec

    async def tracked_spawn(*args, **kwargs):
        proc = await spawn(sys.executable, "-u", "-c", script, **kwargs)
        if read_limit:
            real_read = proc.stderr.read

            async def fragmented_read(n=-1):
                return await real_read(n if n < 0 else min(n, read_limit))

            proc.stderr.read = fragmented_read
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked_spawn)
    monkeypatch.setattr(os_utils, "_wrap_helper_ffmpeg_priority", lambda argv: argv)


@pytest.mark.asyncio
async def test_crop_probe_large_diagnostics_retains_early_votes_with_bounded_memory(monkeypatch):
    _local_probe(monkeypatch, r"""
import os
os.write(2, b'crop=640:352:0:4\n' * 3)
for i in range(128):
    os.write(2, (b'x' * 1023 + b'\n') * 64)
os.write(2, b'crop=640:320:0:20\n' * 2)
""")
    tracemalloc.start()
    try:
        result = await video_filters._probe_crop_at_timestamp("neutral.mkv", 0, timeout=30)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == (640, 352, 0, 4)
    assert peak < 2 * 1024 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("read_limit", [1, 7, 19])
async def test_fragmented_crop_votes_keep_original_tie_and_unicode_boundaries(monkeypatch, read_limit):
    text = "écrop=10:10:0:0\ncrop=640:352:0:4\n(crop=640:320:0:20)\n"
    _local_probe(monkeypatch, f"import os; os.write(2, {text.encode()!r})", read_limit=read_limit)
    expected = video_filters.parse_cropdetect_stderr(text)
    assert expected == (640, 320, 0, 20)
    assert await video_filters._probe_crop_at_timestamp("neutral.mkv", 0) == expected


@pytest.mark.asyncio
async def test_oversized_unterminated_diagnostic_abstains(monkeypatch):
    _local_probe(monkeypatch, r"""
import os
os.write(2, b'crop=640:352:0:4\n' * 3)
os.write(2, b'x' * (1024 * 1024))
os.write(2, b'\ncrop=640:320:0:20\n' * 2)
""")
    assert await video_filters._probe_crop_at_timestamp("neutral.mkv", 0) is None


@pytest.mark.asyncio
async def test_too_many_distinct_votes_abstains_even_if_a_later_candidate_wins(monkeypatch):
    _local_probe(monkeypatch, r"""
import os
for i in range(5000):
    os.write(2, f'crop={i+1}:100:0:0\n'.encode())
os.write(2, b'crop=640:320:0:20\n' * 10)
""")
    assert await video_filters._probe_crop_at_timestamp("neutral.mkv", 0) is None


@pytest.mark.asyncio
async def test_eof_without_newline_and_last_seen_tiebreak(monkeypatch):
    text = "crop=640:352:0:4\ncrop=640:320:0:20"
    _local_probe(monkeypatch, f"import os; os.write(2, {text.encode()!r})", read_limit=3)
    assert await video_filters._probe_crop_at_timestamp("neutral.mkv", 0) == (640, 320, 0, 20)
