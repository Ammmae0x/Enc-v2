"""A live compare must not mix frames from a changed file or job."""

import asyncio
from types import SimpleNamespace as NS

import pytest
from aiohttp import web

from bot.web import media


@pytest.fixture
def files(monkeypatch, tmp_path):
    source, output = tmp_path / "source.mkv", tmp_path / "output.mkv"
    source.write_bytes(b"source")
    output.write_bytes(b"output")
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media, "upload_pipeline", NS(active_context=None))
    monkeypatch.setattr(media.job_control, "active", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    async def midpoints(*_):
        return 1, 1

    monkeypatch.setattr(media, "_comparison_midpoints", midpoints)
    return source, output


@pytest.mark.parametrize("which", ["source", "output"])
async def test_replaced_file_during_pair_extraction_is_not_cached(
    monkeypatch, files, tmp_path, which
):
    source, output = files
    media.remember_pair(NS(dl=str(source), out=str(output), input_duration=2))
    calls = []

    async def frame(path, timestamp):
        calls.append(path)
        if len(calls) == 1:
            changed = source if which == "source" else output
            replacement = tmp_path / "replacement.mkv"
            replacement.write_bytes(b"another file")
            replacement.replace(changed)
        return b"synthetic jpeg"

    monkeypatch.setattr(media, "frame", frame)
    with pytest.raises(web.HTTPConflict):
        await media.compare(NS(query={}))
    assert media.live_comparison is None
    result = await media.compare(NS(query={}))
    assert result.status == 200
    assert media.live_comparison is not None


async def test_active_output_growth_is_allowed_but_not_cached_as_current(
    monkeypatch, files
):
    source, output = files
    job = NS(dl=str(source), out=str(output), input_duration=2)
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    calls = []

    async def frame(path, timestamp):
        calls.append(path)
        if len(calls) == 1:
            with output.open("ab") as handle:
                handle.write(b"more bytes")
        return b"synthetic jpeg", timestamp

    monkeypatch.setattr(media, "timed_frame", frame)
    assert (await media.compare(NS(query={}))).status == 200
    assert media.live_comparison is None
    assert (await media.compare(NS(query={}))).status == 200
    assert media.live_comparison is not None
    assert len(calls) == 4, "an output that grew must be sampled again"


async def test_job_switch_during_pair_extraction_is_not_returned(
    monkeypatch, files, tmp_path
):
    source, output = files
    job = NS(dl=str(source), out=str(output), input_duration=2)
    successor = NS(
        dl=str(tmp_path / "next.mkv"),
        out=str(tmp_path / "next-out.mkv"),
        input_duration=2,
    )
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    calls = []

    async def frame(path, timestamp):
        calls.append(path)
        if len(calls) == 1:
            media.job_control.active = NS(stage="encode", job=successor)
        return b"synthetic jpeg", timestamp

    monkeypatch.setattr(media, "timed_frame", frame)
    with pytest.raises(web.HTTPConflict):
        await media.compare(NS(query={}))
    assert media.live_comparison is None


async def test_live_compare_picks_encoding_attempt_not_overlapping_upload(monkeypatch, files, tmp_path):
    source, output = files
    up_source, up_output = tmp_path / "upload-in.mkv", tmp_path / "upload-out.mkv"
    up_source.write_bytes(b"other source")
    up_output.write_bytes(b"other output")
    job = NS(dl=str(source), out=str(output), input_duration=2,
             encode=NS(dashboard_preview_id="active-attempt"))
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    monkeypatch.setattr(media.upload_pipeline, "active_context",
                        NS(dl_to_clean=str(up_source), out=str(up_output), input_duration=2))
    calls = []

    async def frame(path, timestamp):
        calls.append(path)
        return b"synthetic jpeg", timestamp

    monkeypatch.setattr(media, "timed_frame", frame)
    assert (await media.compare(NS(query={"live": "1", "preview_id": "active-attempt"}))).status == 200
    assert calls == [str(output), str(source)]
    with pytest.raises(web.HTTPConflict):
        await media.compare(NS(query={"live": "1", "preview_id": "old-attempt"}))
    assert len(calls) == 2


async def test_live_compare_rejects_retry_of_same_job_mid_extraction(monkeypatch, files):
    source, output = files
    job = NS(dl=str(source), out=str(output), input_duration=2,
             encode=NS(dashboard_preview_id="first"))
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))

    async def frame(path, timestamp):
        job.encode.dashboard_preview_id = "next"
        return b"synthetic jpeg", timestamp

    monkeypatch.setattr(media, "timed_frame", frame)
    with pytest.raises(web.HTTPConflict):
        await media.compare(NS(query={"live": "1", "preview_id": "first"}))
    assert media.live_comparison is None
