"""CRF sampling timeouts retain a bounded, useful reason and clean up."""

import asyncio
from types import SimpleNamespace

import pytest

from bot.utils import media_sampling


@pytest.mark.parametrize("completed", [0, 1, 2])
async def test_crf_sampling_timeout_reports_completed_samples(monkeypatch, completed):
    paths = []

    async def fake_sample(cmd, out, dest, start, length):
        paths.append(dest)
        dest.write_bytes(b"sample")
        if len(paths) > completed:
            raise TimeoutError("private source metadata")
        return 1000

    monkeypatch.setattr(media_sampling, "sample", fake_sample)
    with pytest.raises(TimeoutError, match=rf"\({completed}/3 samples completed; 90s total budget\)") as error:
        await media_sampling.crf_delta(["ffmpeg"], "test.mkv", 120, 2500)
    assert "private source metadata" not in str(error.value)
    assert len(paths) == completed + 1
    assert all(not p.parent.exists() for p in paths)


async def test_crf_sampling_actual_aggregate_deadline(monkeypatch):
    deadlines = []

    def short_deadline(seconds):
        deadlines.append(seconds)
        return asyncio.timeout(0)

    # Replace only this module's asyncio reference so unrelated tasks retain
    # their normal deadlines.
    monkeypatch.setattr(media_sampling, "asyncio", SimpleNamespace(timeout=short_deadline))

    async def sample(cmd, out, dest, start, length):
        await asyncio.sleep(0)

    monkeypatch.setattr(media_sampling, "sample", sample)
    with pytest.raises(TimeoutError, match=r"0/3 samples completed"):
        await media_sampling.crf_delta(["ffmpeg"], "test.mkv", 120, 2500)
    assert deadlines == [90]


async def test_crf_sampling_external_cancel_is_not_timeout(monkeypatch):
    started = asyncio.Event()
    paths = []

    async def sample(cmd, out, dest, start, length):
        paths.append(dest)
        dest.write_bytes(b"sample")
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(media_sampling, "sample", sample)
    job = asyncio.create_task(media_sampling.crf_delta(["ffmpeg"], "test.mkv", 120, 2500))
    await asyncio.wait_for(started.wait(), timeout=5)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert paths and all(not p.parent.exists() for p in paths)


async def test_crf_sampling_success_preserves_all_three_windows(monkeypatch):
    seeks = []

    async def sample(cmd, out, dest, start, length):
        seeks.append((start, length))
        return 1000

    monkeypatch.setattr(media_sampling, "sample", sample)
    assert await media_sampling.crf_delta(["ffmpeg"], "test.mkv", 120, 2500, start_time=10) == 0
    assert seeks == [(28.0, 5), (70.0, 5), (112.0, 5)]
