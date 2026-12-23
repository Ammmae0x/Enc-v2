"""Quality checks must interpret optional/legacy trim metadata consistently."""
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import quality_utils
from bot.web import media


CASES = [
    ({"source_offset": 3, "trim": None}, 3.0),
    ({"source_offset": 0, "trim": [5, 1]}, 0.0),
    ({"source_offset": "2.5", "trim": []}, 2.5),
    ({"source_offset": None, "trim": [4, 1]}, 4.0),
    ({"trim": None}, 0.0),
    ({"trim": []}, 0.0),
    ({"trim": "4.5"}, 0.0),
    ({"trim": ["3.5", 1]}, 3.5),
    ({"source_offset": math.inf}, 0.0),
    ({"source_offset": float("nan")}, 0.0),
    ({"source_offset": -3}, 0.0),
    ({"source_offset": True}, 0.0),
]


@pytest.mark.parametrize("metadata,offset", CASES)
async def test_quality_measurement_and_guard_accept_legacy_offset(monkeypatch, metadata, offset):
    mock = AsyncMock(return_value={"ssim": 1.0, "psnr": "inf"})
    monkeypatch.setattr(quality_utils, "metrics", mock)
    info = dict(metadata)
    await quality_utils.measure_and_retry(
        "source", "encoded", 10, info, {"quality_ssim_threshold": 0.93}, [], AsyncMock()
    )
    assert mock.await_args.args[3] == offset
    mock.reset_mock()
    info = dict(metadata)
    result = await quality_utils.min_ssim_guard(
        "source", "encoded", 10, info, {"quality_guard_enabled": True}, [], AsyncMock()
    )
    assert not result["triggered"]
    assert mock.await_args.args[3] == offset


@pytest.mark.parametrize("metadata,offset", CASES[:6])
async def test_visual_report_uses_same_validated_offset(monkeypatch, tmp_path, metadata, offset):
    src, enc = tmp_path / "source.mp4", tmp_path / "encoded.mp4"
    src.write_bytes(b"source")
    enc.write_bytes(b"encoded")
    profile = {"width": 320, "height": 180, "size_bytes": 10, "bitrate_bps": 1000}
    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value=profile))
    def aligned_window(*args):
        assert args[-1] == offset
        return offset, 0, 5
    monkeypatch.setattr(quality_utils, "_comparison_window", aligned_window)
    def frame(*args):
        return Image.new("RGB", (320, 180), "green")
    monkeypatch.setattr(quality_utils, "frame", AsyncMock(side_effect=frame))
    save = AsyncMock()
    monkeypatch.setattr(media, "save_midpoint", save)
    monkeypatch.setattr(quality_utils, "send_strip", AsyncMock())
    await quality_utils.visual(
        str(src), str(enc), 10, dict(metadata), SimpleNamespace(), 42,
        SimpleNamespace(OWNER="42", WEB_DASHBOARD_ENABLED=True),
        {"visual_diff_frames": 1, "hd_photo_mode": "document"},
    )
    assert save.await_args.kwargs["source_offset"] == offset


@pytest.mark.parametrize("metadata,offset", CASES)
def test_dashboard_and_quality_resolve_identical_offset(metadata, offset):
    assert media._source_offset(metadata) == offset
