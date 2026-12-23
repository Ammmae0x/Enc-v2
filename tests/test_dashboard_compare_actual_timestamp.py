"""A live before/after pair should follow the frame selected by the output."""
import asyncio
import base64
import json
import shutil
from io import BytesIO
from types import SimpleNamespace as NS

import pytest
from PIL import Image, ImageChops, ImageStat

from bot.utils import media_sampling
from bot.web import media


def _distance(first, second):
    with Image.open(BytesIO(first)) as a, Image.open(BytesIO(second)) as b:
        return sum(ImageStat.Stat(ImageChops.difference(a.convert("RGB"), b.convert("RGB"))).mean)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
async def test_actual_frame_time_aligns_different_output_cadence(monkeypatch, tmp_path):
    raw, source, output = (tmp_path / name for name in ("source.rgb", "source.mkv", "output.mkv"))
    # Distinct per-frame colors make a wrong moment measurably different,
    # even after a genuine encode and JPEG preview.
    colors = [(255, 30, 10), (20, 210, 80), (25, 80, 240), (220, 215, 30)]
    raw.write_bytes(b"".join(bytes(colors[i % 4]) * (120 * 80) for i in range(60)))
    await media_sampling.run(
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "120x80", "-r", "10",
        "-i", str(raw), "-c:v", "ffv1", "-threads", "1", str(source),
    )
    await media_sampling.run(
        "-i", str(source), "-vf", "fps=3", "-t", "3",
        "-c:v", "ffv1", "-threads", "1", str(output),
    )
    before = await media.frame(str(source), 1.15)
    after, selected_time = await media.timed_frame(str(output), 1.15)
    assert selected_time == pytest.approx(1.333, abs=0.002)
    assert _distance(before, after) > 100

    encoder = NS(dashboard_preview_id="test-attempt", _progress_state=NS(get_processed_seconds=lambda: 2.3))
    job = NS(dl=str(source), out=str(output), input_duration=6, encode=encoder)
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    monkeypatch.setattr(media, "upload_pipeline", NS(active_context=None))
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "live_comparison", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())

    async def midpoints(*args):
        return 1.15, 1.15

    monkeypatch.setattr(media, "_comparison_midpoints", midpoints)
    response = await media.compare(NS(query={"live": "1", "preview_id": "test-attempt"}))
    pair = json.loads(response.text)
    first, second = (base64.b64decode(pair[key].split(",", 1)[1]) for key in ("before", "after"))
    assert _distance(first, second) < 15
    times = pair["frame_times"]
    assert times["before_seconds"] == pytest.approx(1.4, abs=0.002)
    assert times["after_seconds"] == pytest.approx(1.333, abs=0.002)
    assert times["alignment_error_ms"] == pytest.approx(67, abs=2)
    # Cached previews must preserve the actual timestamps with the two images,
    # and not re-extract frames or use new telemetry for an old pair.
    cached = await media.compare(NS(query={"live": "1", "preview_id": "test-attempt"}))
    assert json.loads(cached.text) == pair


async def test_measured_frame_diagnostics_remain_bounded():
    pipe = asyncio.StreamReader()
    pipe.feed_data(b"x" * 70000)
    pipe.feed_eof()
    assert await media._frame_diagnostics(pipe) is None
    assert pipe.at_eof()
