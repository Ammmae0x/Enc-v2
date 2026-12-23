"""Non-finite or invalid height metadata must not break ETA estimation."""
import pytest

from bot.config import _bot
from bot.utils.history_utils import estimate_job_seconds, lookup_speed_ewma_rtf, res_bucket_for_height


@pytest.mark.parametrize("height", [float("inf"), -float("inf"), float("nan"), "Infinity", None, "unknown"])
def test_bad_height_uses_resolution_independent_speed(monkeypatch, height):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {"p:720p": 0.5, "p:any": 2.0}})
    assert res_bucket_for_height(height) == "any"
    assert lookup_speed_ewma_rtf(preset="p", height=height) == 2
    assert estimate_job_seconds(100, preset="p", height=height, _precomputed=(1.0, 30.0, None)) == (230.0, False)


def test_valid_height_keeps_specific_speed(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {"p:720p": 0.5, "p:any": 2.0}})
    assert estimate_job_seconds(100, preset="p", height=720, _precomputed=(1.0, 30.0, None)) == (80.0, False)
