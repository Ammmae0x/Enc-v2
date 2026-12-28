"""Invalid predictions must not poison calibration or suppress diagnostics."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bot.utils import adaptive_brain, job_timeline
from bot.workers.auto.transcode_encode_calibration import record_calibration


@pytest.mark.parametrize(("prediction", "actual_bytes"), [
    (None, 1048576), (float("nan"), 1048576), (float("inf"), 1048576),
    (True, 1048576), (0, 1048576), (-1, 1048576),
    (2, None), (2, float("nan")), (2, float("inf")),
    (2, True), (2, 0), (2, -1), (1e308, 1),
])
def test_reject_invalid_measurements_without_changing_last_good_calibration(monkeypatch, prediction, actual_bytes):
    prior = {"fixture": {"count": 3, "ratio_bias": 1.1, "mae_mb": 1, "mape_pct": 10, "updated_at": 1}}
    monkeypatch.setattr(adaptive_brain, "_calibration", prior.copy())
    monkeypatch.setattr(adaptive_brain, "_loaded", True)
    save = Mock(return_value=True)
    monkeypatch.setattr(adaptive_brain.local_db_utils, "_commit", save)
    with pytest.raises(ValueError):
        adaptive_brain.record_actual_outcome(
            {"bucket_key": "fixture", "predicted_output_mb": prediction}, actual_bytes, persist=True,
        )
    assert adaptive_brain._calibration == prior
    save.assert_not_called()


def test_positive_tiny_measurement_retains_existing_rounding(monkeypatch):
    monkeypatch.setattr(adaptive_brain, "_calibration", {})
    monkeypatch.setattr(adaptive_brain, "_loaded", True)
    result = adaptive_brain.record_actual_outcome({"bucket_key": "fixture", "predicted_output_mb": 0.005}, 1)
    assert result["predicted_mb"] == 0.01
    assert result["actual_mb"] == 0.01
    assert result["samples"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError("invalid prediction"), RuntimeError("storage unavailable")])
async def test_failed_calibration_still_records_encoded_timeline(monkeypatch, error):
    monkeypatch.setattr(adaptive_brain, "is_enabled", lambda: True)
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    record = Mock(side_effect=error)
    timeline = Mock()
    monkeypatch.setattr(adaptive_brain, "record_actual_outcome", record)
    monkeypatch.setattr(job_timeline, "record_event", timeline)
    ctx = SimpleNamespace(
        decisions={"adaptive_decision": {"mode": "auto"}, "adaptive_applied": True},
        _id="fixture", name="neutral", _job_preset_name="fast", nani=["ffmpeg"],
        _set=1, eet=2,
    )
    await record_calibration(ctx, 1000, 500)
    record.assert_called_once()
    timeline.assert_called_once()
    assert timeline.call_args.args == ("fixture", "encoded")
    assert timeline.call_args.kwargs["duration_ms"] == 1000
    assert timeline.call_args.kwargs["persist"] is True
