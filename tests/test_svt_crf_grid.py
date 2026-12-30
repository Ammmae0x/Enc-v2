"""Regression witnesses for the pinned SVT rate grid."""
import asyncio
import math
from unittest.mock import AsyncMock

import pytest

from bot.utils import target_size
from bot.utils.svt_rate_control import rewrite_svt_nested_crf, svt_nested_crf
from bot.utils.target_size import compute_secant_crf


@pytest.mark.parametrize(
    ("requested", "applied"),
    [(33.1, 33.0), (33.2, 33.0), (33.25, 33.25), (33.3, 33.25),
     (33.7, 33.5), (33.9, 33.75), (34, 34.0), (0, 0.0), (63, 63.0)],
)
def test_svt_nested_crf_reports_effective_quarter_step(requested, applied):
    args = ["-svtav1-params", f"aq-mode=1:crf={requested}:lp=1"]
    original = args.copy()
    assert svt_nested_crf(args) == applied
    assert args == original
    assert rewrite_svt_nested_crf(args, applied) == [
        "-svtav1-params", f"aq-mode=1:crf={applied:g}:lp=1"
    ]


@pytest.mark.parametrize(
    ("step", "expected"),
    [(None, (33.2, 800_000)), (1.0, (34.0, 757_558)),
     (0.25, (33.25, 797_905))],
)
def test_target_size_projects_at_actual_svt_rate(step, expected):
    # Measured independent four-second probes. Only the size model is
    # asserted here: an unseen full encode is not guaranteed to hit target.
    assert compute_secant_crf(
        28, 1_147_362, 38, 574_415, 800_000,
        min_crf=18, max_crf=52, crf_step=step,
    ) == expected


@pytest.mark.parametrize("step", [0, -0.25, math.inf, math.nan])
def test_target_size_rejects_invalid_grid(step):
    with pytest.raises(ValueError, match="CRF step"):
        compute_secant_crf(28, 1000, 38, 500, 700, crf_step=step)


def test_target_size_grid_does_not_exceed_ceiling():
    rate, _ = compute_secant_crf(
        28, 1000, 38, 500, 1, min_crf=18, max_crf=52, crf_step=0.25,
    )
    assert rate == 52

@pytest.mark.parametrize(
    ("nested", "expected_rate", "expected_video_bytes"),
    [(False, 34.0, 757_558), (True, 33.25, 797_905)],
)
def test_target_size_uses_encoder_grid_in_probe_pipeline(
    monkeypatch, tmp_path, nested, expected_rate, expected_video_bytes,
):
    # Eight-second fixture, one four-second sample: scale factor 2.
    # Make the model budget exactly 800000 bytes after mux allowance.
    budget = 816_326
    template = "ffmpeg -i input.mkv -c:v libsvtav1 -preset 9 -crf 33 -an output.mkv"
    if nested:
        template = template.replace("-an", "-svtav1-params aq-mode=1:crf=33.3:lp=1 -an")
    monkeypatch.setattr(target_size, "_video_probe_interval", lambda _, duration: (0, duration))
    monkeypatch.setattr(target_size, "_estimate_audio_bytes", lambda *_: 0)
    # Use a full-length-equivalent mocked probe to avoid integer division
    # ambiguity: the rounded first size is even, second is odd.
    probe = AsyncMock(side_effect=[573_681, 287_208])
    monkeypatch.setattr(target_size, "_run_probe_slices", probe)
    rate, estimated, _ = asyncio.run(target_size.estimate_crf_for_target_size(
        "input.mkv", template, budget, 8, str(tmp_path), meta={"duration": 8},
    ))
    assert rate == expected_rate
    assert abs(estimated - (expected_video_bytes + int(budget * 0.02))) <= 2
    assert [call.args[4] for call in probe.await_args_list] == [28, 38]


def test_nested_adaptive_nudge_respects_fractional_cap(monkeypatch, tmp_path):
    template = "ffmpeg -i input.mkv -c:v libsvtav1 -preset 9 -svtav1-params aq-mode=1:crf=33.3:lp=1 -an output.mkv"
    monkeypatch.setattr(target_size, "_video_probe_interval", lambda _, duration: (0, duration))
    monkeypatch.setattr(target_size, "_estimate_audio_bytes", lambda *_: 0)
    monkeypatch.setattr(target_size, "_run_probe_slices", AsyncMock(return_value=100_000))
    result = asyncio.run(target_size.evaluate_adaptive_crf(
        "input.mkv", template, 1_000_000, 180, str(tmp_path),
        mode="nudge", meta={"duration": 180}, max_crf_delta=0.6,
    ))
    assert result["action"] == "nudge"
    assert result["old_crf"] == 33.25
    assert result["new_crf"] == 33.75
