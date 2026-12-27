"""A cancelled local comparison owns its workspace until workers stop."""

import asyncio
import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import compare_utils, os_utils


@pytest.mark.parametrize("phase", ["mkdir", "render", "cleanup"])
@pytest.mark.parametrize("cancel_count", [1, 3])
async def test_compare_workspace_survives_worker_cancellation(monkeypatch, tmp_path, phase, cancel_count):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    work_dir = tmp_path / "comparison"
    owned_paths = []
    render_observations = []
    real_makedirs = os.makedirs
    real_rmtree = os_utils.shutil.rmtree

    def block():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)

    def mkdir(path, *args, **kwargs):
        if Path(path).name.startswith("cmp_clips_") and phase == "mkdir":
            owned_paths.append(Path(path))
            try:
                block()
                real_makedirs(path, *args, **kwargs)
            finally:
                finished.set()
        else:
            real_makedirs(path, *args, **kwargs)

    def rmtree(path, *args, **kwargs):
        if Path(path).name.startswith("cmp_clips_") and phase == "cleanup":
            owned_paths.append(Path(path))
            try:
                block()
                real_rmtree(path, *args, **kwargs)
            finally:
                finished.set()
        else:
            real_rmtree(path, *args, **kwargs)

    async def extract(_path, _timestamp, output, **_kwargs):
        Path(output).write_bytes(b"neutral frame")
        return True

    def render(pairs, output, **_kwargs):
        paths = [Path(path) for pair in pairs for path in pair[2:]]
        if phase == "render":
            owned_paths.extend(paths)
            try:
                block()
                render_observations.append(all(path.is_file() for path in paths))
                Path(output).write_bytes(b"neutral comparison")
            finally:
                finished.set()
        else:
            Path(output).write_bytes(b"neutral comparison")

    monkeypatch.setattr(compare_utils.os, "makedirs", mkdir)
    monkeypatch.setattr(os_utils.shutil, "rmtree", rmtree)
    monkeypatch.setattr(compare_utils, "probe_media_details", AsyncMock(return_value={
        "duration": 10.0, "width": 64, "height": 64,
    }))
    monkeypatch.setattr(compare_utils, "check_libvmaf_available", AsyncMock(return_value=False))
    monkeypatch.setattr(compare_utils, "run_subprocess_exec", AsyncMock(return_value=(0, "", "SSIM All:1.0")))
    monkeypatch.setattr(compare_utils, "_extract_single_frame_png", extract)
    monkeypatch.setattr(compare_utils, "render_compare_png", render)

    task = asyncio.create_task(compare_utils.run_quality_comparison(
        "source.mp4", "encoded.mp4", str(work_dir),
    ))
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done(), "comparison returned while its worker was active"
        if phase != "mkdir":
            assert all(path.exists() for path in owned_paths)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(finished.wait, 3)

    assert not list(work_dir.glob("cmp_clips_*"))
    if phase == "render":
        assert render_observations == [True]
