"""Live comparisons align the trimmed output with its source timeline."""
import asyncio
import json
import shutil
from types import SimpleNamespace as NS

import pytest

from bot.utils import media_sampling
from bot.web import media


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
@pytest.mark.parametrize("phase", ["encode", "upload", "last"])
async def test_compare_obeys_source_trim_offset(monkeypatch, tmp_path, phase):
    source, output = tmp_path / "source.mkv", tmp_path / "trimmed.mkv"
    await media_sampling.run(
        "-f", "lavfi", "-i", "testsrc2=s=64x64:r=10:d=8",
        "-c:v", "libx264", "-threads", "1", str(source),
    )
    await media_sampling.run(
        "-ss", "4", "-i", str(source), "-t", "2",
        "-c:v", "libx264", "-threads", "1", str(output),
    )
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media.job_control, "active", None)
    monkeypatch.setattr(media, "upload_pipeline", NS(active_context=None))
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    job = NS(dl=str(source), out=str(output), input_duration=2, decisions={"source_offset": 4})
    if phase == "encode":
        media.job_control.active = NS(stage="encode", job=job)
    elif phase == "upload":
        media.upload_pipeline.active_context = NS(
            dl_to_clean=str(source), out=str(output), input_duration=2,
            lineage={"source_offset": 4},
        )
    else:
        media.remember_pair(job)

    timestamps = []
    real_frame = media.timed_frame if phase == "encode" else media.frame

    async def measured(path, seconds):
        timestamps.append(seconds)
        return await real_frame(path, seconds)

    monkeypatch.setattr(media, "timed_frame" if phase == "encode" else "frame", measured)
    response = await media.compare(NS(query={"live": "1"} if phase == "encode" else {}))
    assert response.status == 200
    assert timestamps == ([1.0, 5.0] if phase == "encode" else [5.0, 1.0])
    data = json.loads(response.text)
    if phase == "encode":
        assert data["frame_times"] == {"before_seconds": 5.0, "after_seconds": 1.0, "alignment_error_ms": 0}
    else:
        assert "frame_times" not in data


@pytest.mark.parametrize("saved_offset", [0, 4])
async def test_only_matching_trim_report_is_reused(monkeypatch, tmp_path, saved_offset):
    from PIL import Image

    source, output = tmp_path / "source.mkv", tmp_path / "output.mkv"
    source.write_bytes(b"source")
    output.write_bytes(b"output")
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media.job_control, "active", None)
    monkeypatch.setattr(media, "upload_pipeline", NS(active_context=None))
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    images = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
    await media.save_midpoint(str(source), str(output), 2, images, source_offset=saved_offset)
    saved = (await media.compare(NS(query={"saved": "1"}))).text
    job = NS(dl=str(source), out=str(output), input_duration=2, decisions={"source_offset": 4})
    media.remember_pair(job)
    timestamps = []

    async def midpoints(src, out, duration, offset):
        return offset + duration / 2, duration / 2

    async def sample(path, sec):
        timestamps.append(sec)
        return b"fresh frame"

    monkeypatch.setattr(media, "_comparison_midpoints", midpoints)
    monkeypatch.setattr(media, "frame", sample)
    response = await media.compare(NS(query={}))
    if saved_offset == 4:
        assert response.text == saved
        assert timestamps == []
    else:
        assert response.text != saved
        assert timestamps == [5.0, 1.0]
        assert (await media.compare(NS(query={"saved": "1"}))).text == saved
