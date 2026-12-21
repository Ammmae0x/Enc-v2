"""Queue ETA uses non-remux speed and finite normalized durations."""

import pytest

from bot.config import _bot
from bot.utils.history_utils import compute_speed_averages, estimate_job_seconds


@pytest.mark.parametrize("has_encode", [True, False])
def test_unseen_preset_does_not_forecast_from_stream_copy(monkeypatch, has_encode):
    remux = {"media_seconds": 1200, "encode_seconds": 2, "remuxed": True,
             "dl_seconds": 10, "up_seconds": 10}
    encode = {"media_seconds": 120, "encode_seconds": 60,
              "dl_seconds": 10, "up_seconds": 10}
    monkeypatch.setattr(
        _bot, "encode_history",
        {"records": [remux, encode] if has_encode else [remux], "speed_ewma": {}},
    )
    averages = compute_speed_averages()
    assert averages[:2] == ((0.5 if has_encode else None), 20)
    assert estimate_job_seconds(
        120, preset="unseen", _precomputed=averages
    ) == ((80, False) if has_encode else (122, True))


@pytest.mark.parametrize("raw_duration", ["120", "N/A", float("inf"), True])
def test_queue_totals_survive_restored_duration_values(monkeypatch, raw_duration):
    from bot.utils import queue_utils

    item = (1, 2)
    monkeypatch.setattr(_bot, "queue_meta", {item: {"media_seconds": raw_duration}})
    monkeypatch.setattr(_bot, "encode_history", {"records": []})
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: set())
    result = queue_utils.estimate_queue_totals({item: ["episode.mkv"]}, active_encoder=object())
    assert result["job_count"] == 1
    assert result["total_eta_s"] == (132 if raw_duration == "120" else 180)
    assert result["approx"] is True
