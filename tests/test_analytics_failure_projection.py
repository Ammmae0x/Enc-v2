"""Terminal analytics rows should not retain full retry metadata."""

from copy import deepcopy

from bot.config import _bot
from bot.utils import analytics_utils


def _ledger(monkeypatch):
    history = [
        {"preset": "balanced", "category": "general", "codec": "hevc", "height": 720,
         "input_bytes": 1000, "output_bytes": 400, "media_seconds": 10, "encode_seconds": 5},
        {"preset": "balanced", "category": "general", "codec": "hevc", "height": 720,
         "input_bytes": 1000, "output_bytes": 600, "media_seconds": 10, "encode_seconds": 5},
        None,
    ]
    rich = {
        "preset": "balanced", "codec": "hevc", "category": "general",
        "height": 720, "is_hdr": False, "hdr_tonemap": False, "remuxed": False,
        "quarantined": True, "status": "completed", "timestamp": 0,
        **{f"unused_{index}": {"metadata": index} for index in range(100)},
    }
    failed = [
        {"queue_meta": rich, "timestamp": 10, "err_type": "ERROR"},
        {"queue_meta": {"preset": "balanced", "height": 1080}, "timestamp": 11},
        {"queue_meta": {"preset": "balanced", "height": 720, "remuxed": True}, "timestamp": 12},
        {"queue_meta": {"preset": "other"}, "err_type": "CANCELLED"},
        {"queue_meta": None, "timestamp": 13},
        None,
    ]
    quarantine = {
        "held": {"held": True, "record": {"queue_meta": rich, "timestamp": 14}},
        "waiting": {"held": False, "record": {"queue_meta": rich, "timestamp": 15}},
        "legacy": {"held": True, "record": {"queue_meta": "legacy", "timestamp": 16}},
        "malformed": None,
    }
    monkeypatch.setattr(_bot, "encode_history", {"records": history})
    monkeypatch.setattr(_bot, "failed_jobs", failed)
    monkeypatch.setattr(_bot, "quarantine", quarantine)

    baseline = [row for row in history if isinstance(row, dict)]
    for item, status in [(row, "failed") for row in failed] + [
        (row["record"], "quarantined") for row in quarantine.values()
        if isinstance(row, dict) and row.get("held")
    ]:
        if isinstance(item, dict) and item.get("err_type") not in ("CANCELLED", "SHUTDOWN"):
            meta = item.get("queue_meta")
            baseline.append({
                **(meta if isinstance(meta, dict) else {}),
                "timestamp": item.get("timestamp"), "status": status,
            })
    return baseline, (history, failed, quarantine)


def test_terminal_analytics_projects_only_report_fields(monkeypatch):
    baseline, inputs = _ledger(monkeypatch)
    original = deepcopy(inputs)
    rows = analytics_utils._records()
    assert rows[:2] == baseline[:2]
    assert len(rows) == len(baseline)
    for row in rows[2:]:
        assert set(row) <= {
            "preset", "codec", "category", "height", "is_hdr", "hdr_tonemap",
            "remuxed", "quarantined", "timestamp", "status",
        }
    assert [row["status"] for row in rows[2:]] == [row["status"] for row in baseline[2:]]
    assert analytics_utils.analytics(now=100) == analytics_utils.analytics(baseline, now=100)
    assert inputs == original


def test_terminal_projection_preserves_preset_recommendation(monkeypatch):
    baseline, inputs = _ledger(monkeypatch)
    original = deepcopy(inputs)
    actual = analytics_utils.recommend("general", 720, False, {"balanced"})
    assert actual["jobs"] == 4
    assert actual["completed"] == 2
    # Compare the exact recommendation from the previous full-row representation.
    monkeypatch.setattr(analytics_utils, "_records", lambda: baseline)
    assert actual == analytics_utils.recommend("general", 720, False, {"balanced"})
    assert inputs == original
