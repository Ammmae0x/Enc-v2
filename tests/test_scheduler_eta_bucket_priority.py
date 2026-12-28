"""Codec buckets should improve missing-duration forecasts without losing preset precision."""
import pytest

from bot.config import _bot
from bot.utils import history_utils, queue_scheduler


def test_known_preset_retains_its_own_timing(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "fast:720p": 0.5, "slow:any": 2.0, "hevc:720p": 1.0,
    }})
    common = dict(codec="libx265", height=720, size_bytes=100 << 20,
                  _precomputed=(None, 10, None))
    assert history_utils.estimate_job_seconds(100, preset="fast", **common) == (60, False)
    assert history_utils.estimate_job_seconds(100, preset="slow", **common) == (210, False)
    assert history_utils.estimate_job_seconds(100, preset="unknown", **common) == (110, False)
    # The scheduler uses the same encode-cost estimate, without transfer overhead.
    assert queue_scheduler.cost({"preset": "fast", "codec": "hevc", "height": 720,
                                 "media_seconds": 100, "size_bytes": 100 << 20}) == 50
    assert queue_scheduler.cost({"preset": "slow", "codec": "hevc", "height": 720,
                                 "media_seconds": 100, "size_bytes": 100 << 20}) == 200
    from types import SimpleNamespace
    from bot.utils import queue_intel

    rows = [(1, ["slow clip"]), (2, ["fast clip"])]
    common_meta = {"codec": "hevc", "height": 720, "media_seconds": 100, "size_bytes": 100 << 20}
    state = SimpleNamespace(
        queue_meta={1: dict(common_meta, preset="slow"), 2: dict(common_meta, preset="fast")},
        queue_scheduler="sjf",
    )
    assert queue_intel.choose(rows, state)[0] == 2
    state.queue_scheduler = "fifo"
    assert queue_intel.choose(rows, state)[0] == 1


def test_known_duration_precedes_exact_band_byte_fallback(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "hevc:any": 0.5, "mbs/hevc:720p": 10,
    }})
    assert history_utils.bucket_seconds(100, 100 << 20, "hevc", 720) == 50
    assert history_utils.estimate_job_seconds(
        100, codec="hevc", height=720, size_bytes=100 << 20, _precomputed=(None, 10, None)
    ) == (60, False)


@pytest.mark.parametrize("duration", [None, 100])
def test_bytes_based_prediction_is_always_approximate(monkeypatch, duration):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "mbs/hevc:720p": 2,
    }})
    assert history_utils.estimate_job_seconds(
        duration, codec="hevc", height=720, size_bytes=100 << 20, _precomputed=(None, 10, None)
    ) == (60, True)


def test_invalid_boolean_bucket_values_are_not_measurements(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "hevc:720p": True, "hevc:any": 0.5,
        "mbs/hevc:720p": True, "mbs/hevc:any": 2,
    }})
    assert history_utils.bucket_seconds(100, 100 << 20, "hevc", 720) == 50
    assert history_utils.bucket_seconds(0, 100 << 20, "hevc", 720) == 50
    assert history_utils.bucket_seconds(0, True, "hevc", 720) is None


def test_runway_uses_distinct_preset_estimates(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "slow:720p": 2, "hevc:720p": 0.5,
    }})
    jobs = [{"preset": "slow", "codec": "hevc", "height": 720,
             "media_seconds": 3600, "size_bytes": 1024}] * 50
    result = history_utils.compute_queue_runway(
        jobs, throughput_stats={}, history_entries=[], window_cfg=None, now=now
    )
    assert result["typical_12h"] == 5



def test_legacy_codec_rate_and_nonfinite_predictions(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "libx265:720p": 0.8, "mbs/hevc:720p": 10,
    }})
    assert history_utils.bucket_seconds(100, 100 << 20, "libx265", 720) == 80
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "hevc:720p": 1e308, "hevc:any": 0.5,
    }})
    assert history_utils.bucket_seconds(100, 0, "hevc", 720) == 50
