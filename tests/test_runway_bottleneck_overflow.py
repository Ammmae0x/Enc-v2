"""Large finite legacy timings must not break the runway report."""

import pytest

from bot.utils import history_utils, telemetry


def _runway(jobs, history=(), throughput=None):
    return history_utils.compute_queue_runway(
        jobs, throughput_stats=throughput or {}, history_entries=history,
        window_cfg=None, now=1_800_000_000.0,
    )


def test_finite_large_stage_share_does_not_overflow_percentage():
    result = _runway([{"media_seconds": 1e308, "size_bytes": 1024}])
    assert result["typical_48h"] == 0
    assert result["bottleneck_stage"] == "encode"
    assert result["bottleneck_share_pct"] == 100


def test_finite_stage_totals_are_normalized_before_overflowing_sum():
    result = _runway(
        [{"media_seconds": 1e308, "size_bytes": 1e308}],
        throughput={"dl_samples": 8, "rolling_dl_mbps": 1 / (1024 ** 2),
                    "ul_samples": 8, "rolling_ul_mbps": 2},
    )
    assert result["typical_48h"] == 0
    assert result["bottleneck_stage"] == "download"
    assert result["bottleneck_share_pct"] == 54


@pytest.mark.parametrize("jobs,history,throughput", [
    ([{"media_seconds": 1e308, "size_bytes": 1024}],
     [{"media_seconds": 100, "encode_seconds": 200}], {}),
    ([{"media_seconds": 100, "size_bytes": 1e308}], [],
     {"dl_samples": 8, "rolling_dl_mbps": 1e-300}),
])
def test_nonfinite_stage_spans_have_unknown_bottleneck(jobs, history, throughput):
    result = _runway(jobs, history, throughput)
    assert result["typical_48h"] == result["pessimistic_48h"] == 0
    assert result["bottleneck_stage"] == "unknown"
    assert result["bottleneck_share_pct"] is None


def test_runway_report_renders_unavailable_limiting_stage(monkeypatch):
    result = {
        "bottleneck_stage": "unknown", "bottleneck_share_pct": None,
        "sample_coverage": "low",
        **{f"{name}_{hours}h": 0 for name in ("typical", "pessimistic") for hours in (12, 24, 48)},
    }
    monkeypatch.setattr(telemetry, "current_queue_runway", lambda: result)
    assert "Limiting stage · N/A" in telemetry.render_queue_runway()
    assert "None%" not in telemetry.render_queue_runway()


def test_unrepresentable_job_preserves_prior_confirmed_forecast_count():
    result = _runway(
        [{"media_seconds": 100, "size_bytes": 1024},
         {"media_seconds": 1e308, "size_bytes": 1024},
         {"media_seconds": 100, "size_bytes": 1024}],
        [{"media_seconds": 100, "encode_seconds": 200}],
    )
    assert all(result[f"{name}_{hours}h"] == 1
               for name in ("typical", "pessimistic") for hours in (12, 24, 48))
    assert result["bottleneck_share_pct"] is None
