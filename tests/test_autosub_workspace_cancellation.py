"""Keep neutral local transcription workspaces owned until handoff succeeds."""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from bot.utils import autosub_utils as a, telemetry


@pytest.mark.parametrize("phase", ["initial_mkdir", "staged_mkdir", "old_cleanup", "failure_cleanup", "success_reclaim"])
@pytest.mark.parametrize("cancel_count", [1, 3])
async def test_cancelled_autosub_does_not_orphan_workspace(monkeypatch, tmp_path, phase, cancel_count):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    real_mkdtemp = a.tempfile.mkdtemp
    real_rmtree = a.shutil.rmtree
    created = []
    source = tmp_path / "neutral.mp4"
    source.touch()
    is_long = phase in ("staged_mkdir", "old_cleanup")

    def block():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)

    def mkdir(*, prefix, dir=None):
        blocked = (phase == "initial_mkdir" and dir is None) or (phase == "staged_mkdir" and dir is not None)
        try:
            if blocked:
                block()
            path = real_mkdtemp(prefix=prefix, dir=dir or tmp_path)
            created.append(Path(path))
            return path
        finally:
            if blocked:
                finished.set()

    def rmtree(path, *args, **kwargs):
        blocked = (phase in ("old_cleanup", "failure_cleanup") and created and Path(path) == created[0])
        try:
            if blocked:
                block()
            return real_rmtree(path, *args, **kwargs)
        finally:
            if blocked:
                finished.set()

    def reclaim(reason):
        if phase == "success_reclaim" and reason == "post_autosub":
            try:
                block()
            finally:
                finished.set()

    async def run(argv, **_kwargs):
        if "--preflight" in argv:
            if phase == "failure_cleanup":
                return 1, "", "neutral preflight failure"
            staged = "--staged-pcm" in argv
            return 0, json.dumps({
                "status": "preflight_passed", "duration": 360.0 if is_long else 60.0,
                "staged_pcm": staged, "staging_max_bytes": 1000 if staged else None,
            }), ""
        dest = Path(argv[argv.index("--output-dir") + 1])
        (dest / "neutral.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        return 0, "", ""

    monkeypatch.setattr(a.tempfile, "mkdtemp", mkdir)
    monkeypatch.setattr(a.shutil, "rmtree", rmtree)
    monkeypatch.setattr(telemetry, "reclaim_memory", reclaim)
    monkeypatch.setattr(a, "run_subprocess_exec", run)
    monkeypatch.setattr(a, "resolve_stt_config", lambda _: {
        "backend": "faster-whisper", "model": "/neutral-model", "memory_mib": 384,
        "max_duration": 14400,
    })

    task = asyncio.create_task(a.generate_auto_sub_srt(str(source), model_profile="low_ram"))
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done(), "transcription returned while its admitted worker was active"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)
    assert all(not path.exists() for path in created)
    assert source.is_file()


async def test_cancelled_reclaim_never_removes_caller_owned_workspace(monkeypatch, tmp_path):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    source = tmp_path / "neutral.mp4"
    source.touch()
    dest = tmp_path / "sidecars"
    dest.mkdir()
    sentinel = dest / "caller-owned.txt"
    sentinel.write_text("keep")

    def reclaim(_reason):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)

    async def run(argv, **_kwargs):
        if "--preflight" in argv:
            return 0, '{"status":"preflight_passed","duration":60}', ""
        (dest / "neutral.srt").write_text("neutral subtitle")
        return 0, "", ""

    monkeypatch.setattr(telemetry, "reclaim_memory", reclaim)
    monkeypatch.setattr(a, "run_subprocess_exec", run)
    monkeypatch.setattr(a, "resolve_stt_config", lambda _: {
        "backend": "faster-whisper", "model": "/neutral-model", "memory_mib": 384,
        "max_duration": 14400,
    })
    task = asyncio.create_task(a.generate_auto_sub_srt(str(source), out_dir=str(dest)))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sentinel.read_text() == "keep"
    assert (dest / "neutral.srt").read_text() == "neutral subtitle"
