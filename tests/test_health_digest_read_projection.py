"""Health and digest formatting must not normalize unrelated history state."""
import copy
from datetime import datetime

from bot.config import _bot
from bot.utils import history_utils, queue_intel, telemetry
from bot.workers.auto import schedule


def _history():
    now = datetime.now(queue_intel.get_display_tz())
    row = {"timestamp": now.timestamp(), "input_bytes": 100, "output_bytes": 50,
           "media_seconds": 10, "encode_seconds": 5}
    return {
        "records": [None, row, dict(row, media_seconds=30)],
        "daily": {"midnight": now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
                  "jobs": 2, "input_bytes": 200, "output_bytes": 100},
        "seen_unique_ids": {str(i): {"name": "fixture.mkv"} for i in range(5000)},
        "speed_ewma": {"default:720p": 1.2},
    }


def _mock_health(monkeypatch):
    monkeypatch.setattr(telemetry, "collect_health_snapshot", lambda: {
        "memory": {"pct": 0.0, "used_bytes": 0, "limit_bytes": 100, "source": "test"},
        "disk": {"free_bytes": 100, "total_bytes": 100, "pct": 0.0},
        "queue": {"count": 0, "approx": False, "eta_str": "", "finish_clock": ""},
        "media": {}, "failed_count": 0, "error_ring_count": 0, "cpu_pct": 0.0,
        "uptime_s": 1, "vcpus": 2, "db_mode": "test", "active_encoders": [],
        "paused": False, "window": None, "prefetch": {"ready": 0, "inflight": 0},
    })
    monkeypatch.setattr(_bot, "queue", {})


def test_health_hud_does_not_rewrite_history(monkeypatch):
    history = _history()
    before = copy.deepcopy(history)
    identity = {key: id(value) for key, value in history.items()}
    monkeypatch.setattr(_bot, "encode_history", history)
    _mock_health(monkeypatch)
    html, _ = telemetry.render_health_card()
    assert "Last 10 speed 4.00×" in html
    assert history == before
    assert identity == {key: id(value) for key, value in history.items()}


def test_digest_does_not_rewrite_history(monkeypatch):
    history = _history()
    before = copy.deepcopy(history)
    monkeypatch.setattr(_bot, "encode_history", history)
    _mock_health(monkeypatch)
    html = schedule.build_daily_digest_html(now_ts=history["records"][1]["timestamp"])
    assert "<b>Completed:</b> <code>2</code>" in html
    assert history == before


def test_report_snapshot_retains_same_valid_window_and_copies_daily(monkeypatch):
    history = _history()
    history["records"] = [{"name": "old"}, None, {"name": "a"}, {"name": "b"}, None]
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 2)
    retained, daily = history_utils.history_hud_snapshot()
    assert [r["name"] for r in retained] == ["a", "b"]
    assert retained == history_utils.retained_history_records_snapshot()
    assert daily == history["daily"] and daily is not history["daily"]
    history["records"].clear()
    history["daily"]["jobs"] = 999
    assert [r["name"] for r in retained] == ["a", "b"] and daily["jobs"] == 2
