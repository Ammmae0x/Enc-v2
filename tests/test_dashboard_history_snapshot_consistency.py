"""A dashboard thread must read completed history updates as coherent snapshots."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from bot.config import _bot
from bot.utils import history_utils
from bot.web import api, ops


def test_history_dashboard_snapshot_waits_for_inflight_rollup(monkeypatch):
    first = {"name": "first", "input_bytes": 1000, "output_bytes": 500, "timestamp": time.time()}
    second = {"name": "second", "input_bytes": 1000, "output_bytes": 250, "timestamp": time.time()}
    history = {"records": [first], "total_jobs": 1, "total_input_bytes": 1000, "total_output_bytes": 500}
    monkeypatch.setattr(_bot, "encode_history", history)
    entered = threading.Event()
    started = threading.Event()
    original_filter = ops._filter_sort_history

    def observed_filter(records, query):
        entered.set()
        return original_filter(records, query)

    monkeypatch.setattr(ops, "_filter_sort_history", observed_filter)

    def read():
        started.set()
        return ops.history_snapshot({}, api.HISTORY_KEYS)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with history_utils._history_thread_lock:
            # This simulates the actual update ordering: lifetime totals are
            # changed before appending the new detail record, under the lock.
            history.update(total_jobs=2, total_input_bytes=2000, total_output_bytes=750)
            future = pool.submit(read)
            assert started.wait(1)
            read_partial = entered.wait(0.3)
            history["records"].append(second)
        result = future.result(timeout=2)

    assert not read_partial, "dashboard must not expose an in-progress history write"
    assert result["summary"]["total_jobs"] == result["lifetime"]["total_jobs"] == 2
    assert result["summary"]["total_saved_bytes"] == result["lifetime"]["total_saved_bytes"] == 1250


def test_overview_does_not_read_daily_rollup_during_writer_lock(monkeypatch):
    now = time.time()
    day = history_utils.day_key_for_timestamp(now)
    history = {
        "records": [{"timestamp": now, "input_bytes": 1000, "output_bytes": 500}],
        "daily_history": {day: {"jobs": 1, "input_bytes": 1000, "output_bytes": 500}},
    }
    monkeypatch.setattr(_bot, "encode_history", history)
    started, entered = threading.Event(), threading.Event()
    original_today = ops.today_summary

    def observed_today(*args, **kwargs):
        entered.set()
        return original_today(*args, **kwargs)

    monkeypatch.setattr(ops, "today_summary", observed_today)

    def read():
        started.set()
        return api.overview()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with history_utils._history_thread_lock:
            history["daily_history"][day]["jobs"] = 2
            future = pool.submit(read)
            assert started.wait(1)
            read_partial = entered.wait(0.3)
            history["daily_history"][day].update(input_bytes=3000, output_bytes=1000)
            history["records"].append({"timestamp": now, "input_bytes": 2000, "output_bytes": 500})
        result = future.result(timeout=3)

    assert not read_partial
    assert result["today"]["jobs"] == 2
    assert result["today"]["saved_bytes"] == result["daily"][-1]["saved_bytes"] == 2000


def test_dashboard_snapshot_copies_rollups_but_not_unrelated_caches(monkeypatch):
    history = {"records": [{"input_bytes": 10}], "daily_history": {"2026-12-22": {"jobs": 1}},
               "daily": {"2026-12-22": {"jobs": 1}}, "seen_unique_ids": {"large": {}}, "speed_ewma": {"x": 5}}
    monkeypatch.setattr(_bot, "encode_history", history)
    snap = history_utils.dashboard_history_snapshot()
    history["daily_history"]["2026-12-22"]["jobs"] = 2
    history["daily"]["2026-12-22"]["jobs"] = 2
    history["records"].append({"input_bytes": 20})
    assert snap["daily_history"]["2026-12-22"]["jobs"] == snap["daily"]["2026-12-22"]["jobs"] == 1
    assert snap["records"] == [{"input_bytes": 10}]
    assert "seen_unique_ids" not in snap and "speed_ewma" not in snap
