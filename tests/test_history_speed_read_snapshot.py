"""Queue ETA only needs recent valid metrics, not a full history rewrite."""
from copy import deepcopy

import pytest

from bot.config import _bot
from bot.utils import history_utils


def test_speed_average_reads_valid_tail_without_normalizing_ledger(monkeypatch):
    history = {
        "records": [
            {"media_seconds": 100, "encode_seconds": 100, "dl_seconds": 70},
            {"media_seconds": 100, "encode_seconds": 50, "dl_seconds": 4},
            {"media_seconds": 100, "encode_seconds": 1, "remuxed": True, "up_seconds": 8},
            None,
        ],
        "total_jobs": "10",
        "total_elapsed_s": "1200",
        "seen_unique_ids": {"old": {"name": "keep exactly"}},
    }
    before = deepcopy(history)
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 2)
    def no_rewrite(*args, **kwargs):
        raise AssertionError("A queue ETA read must not rebuild history")
    monkeypatch.setattr(history_utils, "ensure_history_dict", no_rewrite)
    assert history_utils.compute_speed_averages() == (0.5, 6.0, 120.0)
    assert _bot.encode_history == before


def test_speed_average_reads_last_30_valid_records(monkeypatch):
    history = {
        "records": [{"media_seconds": 100, "encode_seconds": 100, "dl_seconds": 60}]
        + [{"media_seconds": 100, "encode_seconds": 50, "dl_seconds": 6} for _ in range(30)]
        + [None, "old garbage"],
        "total_jobs": 10, "total_elapsed_s": 900,
    }
    monkeypatch.setattr(_bot, "encode_history", history)
    assert history_utils.compute_speed_averages() == (0.5, 6.0, 90.0)
    assert len(history["records"]) == 33


@pytest.mark.parametrize("invalid", [float("inf"), "inf", float("nan"), True, "bad"])
def test_nonfinite_or_invalid_ewma_uses_next_valid_speed(monkeypatch, invalid):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "named:1080p": invalid,
        "named:any": "0.75",
        "default:any": 0.85,
    }})
    assert history_utils.lookup_speed_ewma_rtf(preset="named", height=1080) == 0.75
    assert history_utils.estimate_job_seconds(
        100, preset="named", height=1080, _precomputed=(None, 10, None)
    ) == (85, False)


def test_speed_average_uses_completed_samples_despite_failed_tail(monkeypatch):
    completed = {"media_seconds": 100, "encode_seconds": 50, "dl_seconds": 6}
    failed = {"media_seconds": 100, "encode_seconds": 1, "dl_seconds": 600}
    history = {
        "records": [completed, None] + [
            dict(failed, **status)
            for status in (
                {"status": "failed"}, {"status": "pending"},
                {"success": False}, {"quarantined": True},
            )
            for _ in range(10)
        ],
    }
    before = deepcopy(history)
    monkeypatch.setattr(_bot, "encode_history", history)
    assert history_utils.compute_speed_averages() == (0.5, 6.0, None)
    assert history_utils.estimate_job_seconds(100) == (56, False)
    assert history == before


def test_speed_average_does_not_reach_outside_retained_history(monkeypatch):
    records = [
        {"media_seconds": 100, "encode_seconds": 99, "dl_seconds": 80},
        {"media_seconds": 100, "encode_seconds": 1, "status": "failed"},
        None,
        {"media_seconds": 100, "encode_seconds": 50, "dl_seconds": 4},
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": records})
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 2)
    assert history_utils.compute_speed_averages() == (0.5, 4.0, None)


@pytest.mark.parametrize("total_jobs,total_elapsed", [(True, 90), (2, True)])
def test_speed_average_ignores_boolean_measurements(monkeypatch, total_jobs, total_elapsed):
    history = {
        "records": [
            {"media_seconds": 100, "encode_seconds": True, "dl_seconds": True},
            {"media_seconds": True, "encode_seconds": 20, "up_seconds": True},
        ],
        "total_jobs": total_jobs,
        "total_elapsed_s": total_elapsed,
    }
    monkeypatch.setattr(_bot, "encode_history", history)
    assert history_utils.compute_speed_averages() == (None, 30.0, None)
    assert history_utils.estimate_job_seconds(100) == (115, True)
    assert history_utils.estimate_job_seconds(None) == (180, True)


def test_speed_average_does_not_return_infinite_legacy_totals(monkeypatch):
    history = {"records": [
        {"media_seconds": 10, "encode_seconds": 1e308,
         "dl_seconds": 1e308, "up_seconds": 1e308}
        for _ in range(30)
    ]}
    monkeypatch.setattr(_bot, "encode_history", history)
    assert history_utils.compute_speed_averages() == (None, 30.0, None)
