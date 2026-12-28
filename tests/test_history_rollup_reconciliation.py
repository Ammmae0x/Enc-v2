"""Reconcile overlapping legacy totals before adding or trimming history detail."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from bot.config import _bot
from bot.utils import history_utils, queue_intel

TZ = ZoneInfo("Africa/Cairo")
NOW = datetime(2026, 12, 21, 12, tzinfo=TZ)
TODAY = NOW.date().isoformat()
YESTERDAY = (NOW.date() - timedelta(days=1)).isoformat()
MIDNIGHT = NOW.replace(hour=0).timestamp()


def record(stamp, size=1000, out=400):
    return {"name": "test.mkv", "timestamp": stamp, "input_bytes": size, "output_bytes": out}


@pytest.mark.parametrize("legacy", [
    None,
    {"midnight": MIDNIGHT, "jobs": 1, "input_bytes": 1000, "output_bytes": 400},
])
async def test_append_reconciles_stale_today_rollup_before_retention(monkeypatch, legacy):
    records = [record(NOW.timestamp()-20), record(NOW.timestamp()-10)]
    prior = {"jobs": 2, "input_bytes": 2000, "output_bytes": 800}
    history = {"records": records, "daily_history": {YESTERDAY: dict(prior)}}
    if legacy is not None:
        history["daily"] = legacy
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 2)
    monkeypatch.setattr(history_utils.time, "time", lambda: NOW.timestamp())
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(history_utils, "save2db2", persist)
    await history_utils.record_encode_history(
        name="new.mkv", input_bytes=1000, output_bytes=400, elapsed_s=1,
    )
    rollup = {"jobs": 3, "input_bytes": 3000, "output_bytes": 1200}
    assert history["daily_history"][TODAY] == rollup
    assert history["daily_history"][YESTERDAY] == prior
    assert all(history["daily"][k] == v for k, v in rollup.items())
    assert len(history["records"]) == 2
    assert persist.await_args.args[0]["daily_history"][TODAY] == rollup


def test_cap_reduction_reconciles_existing_rollups_and_legacy_date_list(monkeypatch):
    prev = NOW - timedelta(days=1)
    older = (NOW.date() - timedelta(days=2)).isoformat()
    hist = {
        "records": [record(prev.timestamp()-1), record(prev.timestamp()), record(NOW.timestamp())],
        "daily_history": {YESTERDAY: {"jobs": 1, "input_bytes": 1000, "output_bytes": 400}},
        "daily": [{"date": older, "jobs": 5, "input_bytes": 9000, "output_bytes": 3000}],
    }
    monkeypatch.setattr(_bot, "encode_history", hist)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 1)
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    result = history_utils.ensure_history_dict(now_ts=NOW.timestamp())
    assert len(result["records"]) == 1
    assert result["daily_history"][YESTERDAY] == {"jobs": 2, "input_bytes": 2000, "output_bytes": 800}
    assert result["daily_history"][TODAY] == {"jobs": 1, "input_bytes": 1000, "output_bytes": 400}
    assert result["daily_history"][older] == {"jobs": 5, "input_bytes": 9000, "output_bytes": 3000}


async def test_append_keeps_larger_measured_rollup_and_repairs_evicted_previous_day(monkeypatch):
    prev = NOW - timedelta(days=1)
    hist = {
        "records": [record(prev.timestamp()-1), record(prev.timestamp()), record(NOW.timestamp()-10)],
        "daily_history": {TODAY: {"jobs": 5, "input_bytes": 5000, "output_bytes": 2000}},
    }
    monkeypatch.setattr(_bot, "encode_history", hist)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 3)
    monkeypatch.setattr(history_utils.time, "time", lambda: NOW.timestamp())
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(history_utils, "save2db2", AsyncMock(return_value=True))
    await history_utils.record_encode_history(
        name="new.mkv", input_bytes=1000, output_bytes=400, elapsed_s=1,
    )
    assert hist["daily_history"][TODAY] == {"jobs": 6, "input_bytes": 6000, "output_bytes": 2400}
    assert hist["daily_history"][YESTERDAY] == {"jobs": 2, "input_bytes": 2000, "output_bytes": 800}
    assert len(hist["records"]) == 3


def test_backfill_does_not_count_future_details_or_invent_missing_jobs(monkeypatch):
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    rows = [record(NOW.timestamp()-5), record(NOW.timestamp()), record(NOW.timestamp()+1)]
    totals = queue_intel.daily_totals(rows, timestamp=NOW.timestamp())
    assert totals["jobs"] == 2
    observed = history_utils._backfill_daily_history(rows, now_ts=NOW.timestamp())
    assert observed[TODAY] == {"jobs": 2, "input_bytes": 2000, "output_bytes": 800}


async def test_failed_persistence_rolls_back_reconciled_totals_and_new_record(monkeypatch):
    records = [record(NOW.timestamp()-20), record(NOW.timestamp()-10)]
    stale = {"jobs": 1, "input_bytes": 1000, "output_bytes": 400}
    daily = {"midnight": MIDNIGHT, **stale}
    history = {"records": list(records), "daily_history": {TODAY: dict(stale)}, "daily": dict(daily)}
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(history_utils.time, "time", lambda: NOW.timestamp())
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(queue_intel, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(history_utils, "save2db2", AsyncMock(return_value=False))
    await history_utils.record_encode_history(
        name="new.mkv", input_bytes=1000, output_bytes=400, elapsed_s=1,
    )
    assert _bot.encode_history["records"] == records
    assert _bot.encode_history["daily_history"][TODAY] == stale
    assert _bot.encode_history["daily"] == daily


def test_reconciliation_skips_provably_old_details_before_timezone_conversion(monkeypatch):
    old = (NOW - timedelta(days=120)).timestamp()
    near = (NOW - timedelta(days=89)).timestamp()
    near_key = datetime.fromtimestamp(near, TZ).date().isoformat()
    calls = []

    class Clock(datetime):
        @classmethod
        def fromtimestamp(cls, stamp, tz=None):
            calls.append(stamp)
            return datetime.fromtimestamp(stamp, tz)

    monkeypatch.setattr(history_utils, "datetime", Clock)
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    result = history_utils._backfill_daily_history(
        [record(old), record(near), record(NOW.timestamp())], now_ts=NOW.timestamp()
    )
    assert set(result) == {near_key, TODAY}
    assert old not in calls and near in calls


@pytest.mark.parametrize("existing", [{}, {YESTERDAY: {"jobs": 1, "input_bytes": 1000, "output_bytes": 400}}])
def test_dated_legacy_rollup_survives_normalization_without_any_detail(monkeypatch, existing):
    legacy = [{"date": TODAY, "jobs": 4, "input_bytes": 4000, "output_bytes": 1500}]
    monkeypatch.setattr(_bot, "encode_history", {
        "records": [], "daily_history": dict(existing), "daily": legacy,
    })
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    hist = history_utils.ensure_history_dict(now_ts=NOW.timestamp())
    assert hist["daily_history"][TODAY] == {"jobs": 4, "input_bytes": 4000, "output_bytes": 1500}
    for day, entry in existing.items():
        assert hist["daily_history"][day] == entry


def test_rollup_backfill_never_persists_unfinished_attempts(monkeypatch):
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 1)
    complete = record(NOW.timestamp() - 10)
    incomplete = [
        dict(record(NOW.timestamp() - 5, size=99999, out=1), status="failed"),
        dict(record(NOW.timestamp() - 4, size=99999, out=1), status="held"),
        dict(record(NOW.timestamp() - 3, size=99999, out=1), success=False),
        dict(record(NOW.timestamp() - 2, size=99999, out=1), quarantined=True),
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": [complete, *incomplete]})
    result = history_utils.ensure_history_dict(now_ts=NOW.timestamp())
    assert len(result["records"]) == 1
    assert result["daily_history"][TODAY] == {"jobs": 1, "input_bytes": 1000, "output_bytes": 400}


def test_future_rollup_cannot_evict_valid_retained_day(monkeypatch):
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    totals = {"jobs": 1, "input_bytes": 1000, "output_bytes": 400}
    valid = {(NOW.date() - timedelta(days=i)).isoformat(): dict(totals) for i in range(90)}
    tomorrow = (NOW.date() + timedelta(days=1)).isoformat()
    restored = {**valid, tomorrow: {"jobs": 999, "input_bytes": 999999, "output_bytes": 1}}
    assert history_utils.prune_daily_history(restored, now_ts=NOW.timestamp()) == valid
    assert tomorrow in restored


@pytest.mark.parametrize("legacy_format", ["mapping", "list", "midnight"])
def test_reconciliation_rejects_future_legacy_rollups(monkeypatch, legacy_format):
    monkeypatch.setattr(history_utils, "get_display_tz", lambda: TZ)
    tomorrow = NOW + timedelta(days=1)
    future_key = tomorrow.date().isoformat()
    totals = {"jobs": 999, "input_bytes": 999999, "output_bytes": 1}
    legacy = {
        "mapping": {future_key: totals},
        "list": [{"date": future_key, **totals}],
        "midnight": {"midnight": tomorrow.replace(hour=0).timestamp(), **totals},
    }[legacy_format]
    result = history_utils._reconcile_daily_history({}, [record(NOW.timestamp())], legacy, now_ts=NOW.timestamp())
    assert result == {TODAY: {"jobs": 1, "input_bytes": 1000, "output_bytes": 400}}
