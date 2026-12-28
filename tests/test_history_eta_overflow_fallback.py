"""A finite but corrupt stored rate must not produce an infinite ETA."""

import math

import pytest

from bot.config import _bot
from bot.utils import history_utils, queue_utils


@pytest.mark.parametrize("rates,precomputed,expected", [
    ({"default:720p": 1e308}, (0.5, 10, None), (60, False)),
    ({}, (1e308, 10, None), (95, True)),
    ({"default:720p": 1e308, "default:any": 0.5}, (None, 10, None), (60, False)),
    ({"hevc:720p": 1e306}, (None, 1e308, None), (1e308, True)),
    ({}, (None, 1e308, 1e308), (180, True)),
])
def test_eta_falls_back_when_finite_inputs_overflow(monkeypatch, rates, precomputed, expected):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": rates})
    duration = None if not rates and precomputed[2] is not None else 100
    assert history_utils.estimate_job_seconds(
        duration, codec="hevc", height=720, _precomputed=precomputed
    ) == expected


def test_queue_estimate_survives_bad_default_speed_sample(monkeypatch):
    qid = (1, 1)
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {"default:720p": 1e308}})
    monkeypatch.setattr(_bot, "queue_meta", {qid: {"media_seconds": 100, "height": 720}})
    monkeypatch.setattr(queue_utils, "_delivery_eta_qids", lambda: set())
    result = queue_utils.estimate_queue_totals({qid: ["neutral.mp4"]}, _precomputed=(0.5, 10, None))
    assert result["total_eta_s"] == 60
    assert math.isfinite(result["total_eta_s"])
    assert result["job_count"] == 1
