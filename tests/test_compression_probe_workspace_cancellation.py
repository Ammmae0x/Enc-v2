"""Cancellation during probe directory creation must release owned scratch."""

import asyncio
import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import sample_utils, target_size


TEMPLATE = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -crf 25 -c:a copy "{}"'


@pytest.mark.parametrize("tool,prefix", [("estimate", "est_"), ("target", "tsize_"), ("adaptive", "acrf_")])
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_probe_directory_creation_is_settled_and_cleaned(
    tmp_path, monkeypatch, tool, prefix, cancel_count,
):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"neutral fixture")
    work = tmp_path / "probe-root"
    work.mkdir()
    caller_file = work / "caller-owned.txt"
    caller_file.write_bytes(b"keep")
    profile = {
        "duration": 300.0, "width": 1280, "height": 720, "size_bytes": 10_000_000,
        "video_streams": [{"duration": "300"}], "audio_streams": [],
    }
    monkeypatch.setattr(sample_utils, "probe_media_details", AsyncMock(return_value=profile))
    probe = AsyncMock(return_value=1000)
    monkeypatch.setattr(target_size, "_run_probe_slices", probe)

    created, release = threading.Event(), threading.Event()
    original_mkdir = os.mkdir

    def blocking_mkdir(path, *args, **kwargs):
        result = original_mkdir(path, *args, **kwargs)
        if isinstance(path, (str, os.PathLike)) and Path(path).name.startswith(prefix):
            created.set()
            assert release.wait(5), "test did not release scratch creation"
        return result

    monkeypatch.setattr(os, "mkdir", blocking_mkdir)
    if tool == "estimate":
        job = sample_utils.run_compression_estimator(str(source), str(work))
    elif tool == "target":
        job = target_size.estimate_crf_for_target_size(
            str(source), TEMPLATE, 5_000_000, 300, str(work), meta=profile,
        )
    else:
        job = target_size.evaluate_adaptive_crf(
            str(source), TEMPLATE, 10_000_000, 300, str(work), mode="nudge", meta=profile,
        )

    task = asyncio.create_task(job)
    try:
        assert await asyncio.to_thread(created.wait, 4), "probe directory was not created"
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done(), "work escaped while mkdir was still running"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    probe.assert_not_awaited()
    assert source.read_bytes() == b"neutral fixture"
    assert caller_file.read_bytes() == b"keep"
    assert sorted(x.name for x in work.iterdir()) == ["caller-owned.txt"]


@pytest.mark.parametrize("tool", ["estimate", "target", "adaptive"])
async def test_cancelled_probe_cleans_active_scratch_without_touching_caller(
    tmp_path, monkeypatch, tool,
):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"neutral fixture")
    work = tmp_path / "new-probe-root"
    profile = {
        "duration": 300.0, "width": 1280, "height": 720, "size_bytes": 10_000_000,
        "video_streams": [{"duration": "300"}], "audio_streams": [],
    }
    monkeypatch.setattr(sample_utils, "probe_media_details", AsyncMock(return_value=profile))
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def probe(_src, _args, _flag, _slices, _crf, scratch, *_a, **_kw):
        Path(scratch, "partial.mkv").write_bytes(b"disposable")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(target_size, "_run_probe_slices", probe)
    if tool == "estimate":
        job = sample_utils.run_compression_estimator(str(source), str(work))
    elif tool == "target":
        job = target_size.estimate_crf_for_target_size(
            str(source), TEMPLATE, 5_000_000, 300, str(work), meta=profile,
        )
    else:
        job = target_size.evaluate_adaptive_crf(
            str(source), TEMPLATE, 10_000_000, 300, str(work), mode="nudge", meta=profile,
        )
    task = asyncio.create_task(job)
    try:
        await asyncio.wait_for(started.wait(), 4)
        (work / "keep.txt").write_bytes(b"caller")
        task.cancel()
    finally:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    assert stopped.is_set()
    assert source.read_bytes() == b"neutral fixture"
    assert (work / "keep.txt").read_bytes() == b"caller"
    assert sorted(p.name for p in work.iterdir()) == ["keep.txt"]
