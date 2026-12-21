"""An unavailable encoder profile does not hide independently measured estimates."""

from unittest.mock import AsyncMock

import pytest

from bot.utils import sample_utils, target_size


async def test_estimator_keeps_successful_profile_and_displays_the_failed_one(tmp_path, monkeypatch):
    monkeypatch.setattr(sample_utils, "probe_media_details", AsyncMock(return_value={
        "duration": 60.0, "width": 1280, "height": 720, "size_bytes": 8_000_000,
    }))
    used = []

    async def probe(_src, _args, _flag, _slices, _crf, _dir, key, **_kw):
        used.append(key)
        if key == "fast":
            raise RuntimeError("encoder unavailable")
        return 120_000

    monkeypatch.setattr(target_size, "_run_probe_slices", probe)
    report = await sample_utils.run_compression_estimator("test.mkv", str(tmp_path))
    assert used == ["fast", "10bit"]
    assert [row["key"] for row in report["results"]] == ["10bit", "copy"]
    assert report["failed_profiles"] == {"fast": "Fast (720p 8-bit)"}
    card = sample_utils.format_estimator_report(report, "test.mkv")
    assert "10-bit (720p HEVC)" in card and "Unavailable" in card and "Fast (720p 8-bit)" in card


async def test_estimator_does_not_present_copy_only_as_a_measured_result(tmp_path, monkeypatch):
    monkeypatch.setattr(sample_utils, "probe_media_details", AsyncMock(return_value={"duration": 65.0}))
    monkeypatch.setattr(target_size, "_run_probe_slices", AsyncMock(side_effect=RuntimeError("encoder unavailable")))
    with pytest.raises(RuntimeError, match="No compression profile could be measured"):
        await sample_utils.run_compression_estimator("test.mkv", str(tmp_path))
