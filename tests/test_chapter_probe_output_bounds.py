"""Bound the optional standalone chapter JSON reader using neutral child processes."""
import asyncio
import sys

import pytest

from bot.utils import frame_selection


async def test_standalone_chapter_probe_caps_oversize_and_reaps_child(monkeypatch, tmp_path):
    target = tmp_path / "fixture.mkv"
    target.write_bytes(b"fixture")
    spawn = asyncio.create_subprocess_exec
    children = []

    async def fake_probe(*args, **kwargs):
        # A benign chapter object with a too-large title, emitted incrementally.
        # An incomplete JSON prefix must not be presented as measured chapters.
        script = """
import sys
sys.stdout.write('{"chapters":[{"start_time":"0","end_time":"10","title":"')
for _ in range(512):
    sys.stdout.write("x" * 16384)
    sys.stdout.flush()
sys.stdout.write('"}]}')
"""
        proc = await spawn(sys.executable, "-c", script, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_probe)
    chapters = await frame_selection.extract_video_chapters(str(target))
    assert chapters == []
    assert len(children) == 1 and children[0].returncode is not None


@pytest.mark.parametrize("payload", [
    b'{"chapters":[{"start_time":"0","end_time":"10","title":"Main"}]}',
    b'{"chapters":[{"start_time":"0","end_time":"10","title":"Main"}]}\n',
])
async def test_standalone_chapter_probe_keeps_exact_valid_json(monkeypatch, tmp_path, payload):
    target = tmp_path / "fixture.mkv"
    target.write_bytes(b"fixture")
    spawn = asyncio.create_subprocess_exec

    async def fake_probe(*args, **kwargs):
        return await spawn(sys.executable, "-c", f"import sys; sys.stdout.buffer.write({payload!r})", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_probe)
    assert await frame_selection.extract_video_chapters(str(target)) == [{"start": 0.0, "end": 10.0, "title": "Main"}]


@pytest.mark.parametrize("extra,expected", [(0, True), (1, False)])
async def test_chapter_byte_budget_exact_boundary(monkeypatch, tmp_path, extra, expected):
    target = tmp_path / "fixture.mkv"
    target.write_bytes(b"fixture")
    monkeypatch.setattr(frame_selection, "_CHAPTER_JSON_MAX", 1024)
    payload = b'{"chapters":[{"start_time":"0","end_time":"10","title":"Main"}]}'
    payload += b" " * (1024 + extra - len(payload))
    spawn = asyncio.create_subprocess_exec

    async def fake_probe(*args, **kwargs):
        return await spawn(sys.executable, "-c", f"import sys; sys.stdout.buffer.write({payload!r})", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_probe)
    result = await frame_selection.extract_video_chapters(str(target))
    assert bool(result) is expected


async def test_chapter_probe_timeout_stops_partial_child(monkeypatch, tmp_path):
    target = tmp_path / "fixture.mkv"
    target.write_bytes(b"fixture")
    spawn = asyncio.create_subprocess_exec
    children = []

    async def fake_probe(*args, **kwargs):
        proc = await spawn(sys.executable, "-c", "import time; print('{', flush=True); time.sleep(30)", **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_probe)
    assert await frame_selection.extract_video_chapters(str(target), timeout=1) == []
    assert len(children) == 1 and children[0].returncode is not None
