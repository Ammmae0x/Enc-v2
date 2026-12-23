"""Queue runway learns encode timing only from relevant encoding history."""

from bot.utils.history_utils import compute_queue_runway


def test_runway_does_not_use_remuxes_as_encode_throughput():
    now = 1_800_000_000.0
    jobs = [{"size_bytes": 1024, "media_seconds": 3600, "preset": "HD"}] * 50
    real_encode = {"media_seconds": 3600, "encode_seconds": 3600, "preset": "HD"}
    quick_remux = {"media_seconds": 3600, "encode_seconds": 5, "preset": "HD", "remuxed": True}
    common = {"throughput_stats": {}, "window_cfg": None, "now": now}
    expected = compute_queue_runway(jobs, history_entries=[real_encode], **common)
    actual = compute_queue_runway(jobs, history_entries=[real_encode] + [quick_remux] * 8, **common)
    assert expected["typical_12h"] == 11
    assert actual == expected


def test_runway_accepts_legacy_encode_measurements_and_rejects_future_rows():
    now = 1_800_000_000.0
    jobs = [{"size_bytes": 1024, "media_seconds": 3600, "preset": "HD"}] * 50
    real_encode = {
        "timestamp": now, "media_seconds": 3600, "encode_seconds": 3600, "preset": "HD",
        "input_bytes": 1000, "output_bytes": 500,
    }
    legacy_encode = {key: str(value) for key, value in real_encode.items()}
    future = {**real_encode, "timestamp": now + 1, "encode_seconds": 1}
    broken = {**real_encode, "timestamp": "never", "media_seconds": "inf"}
    common = {"throughput_stats": {}, "window_cfg": None, "now": now}
    expected = compute_queue_runway(jobs, history_entries=[real_encode], **common)
    actual = compute_queue_runway(jobs, history_entries=[legacy_encode, future, broken, None], **common)
    assert actual == expected


def test_runway_uses_iso_history_for_recent_throughput(monkeypatch):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from bot.workers.auto import schedule

    tz = ZoneInfo("Africa/Cairo")
    monkeypatch.setattr(schedule, "get_display_tz", lambda: tz)
    now_dt = datetime(2026, 12, 22, 12, tzinfo=tz)
    now = now_dt.timestamp()
    recent = now_dt - timedelta(days=1)
    jobs = [{"size_bytes": 1024, "media_seconds": 3600, "preset": "HD"}] * 50
    measurement = {
        "media_seconds": 3600, "encode_seconds": 7200, "preset": "HD",
        "input_bytes": 1000, "output_bytes": 500,
    }
    common = {
        "throughput_stats": {"dl_samples": 8, "ul_samples": 8,
                             "rolling_dl_mbps": 3, "rolling_ul_mbps": 2},
        "window_cfg": None, "now": now,
    }
    timestamps = [
        recent.isoformat(),
        recent.astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z"),
        recent.replace(tzinfo=None).isoformat(),
        str(recent.timestamp()),
    ]
    expected = compute_queue_runway(
        jobs, history_entries=[dict(measurement, timestamp=recent.timestamp())] * 8, **common,
    )
    mixed = [dict(measurement, timestamp=ts) for ts in timestamps] * 2
    excluded = [
        dict(measurement, timestamp=ts, encode_seconds=1)
        for ts in [
            (now_dt + timedelta(seconds=1)).isoformat(),
            (now_dt - timedelta(days=7, seconds=1)).isoformat(),
            "invalid", True,
        ]
    ]
    actual = compute_queue_runway(jobs, history_entries=mixed + excluded, **common)
    assert expected["sample_coverage"] == "high"
    assert expected["typical_12h"] == 5
    assert actual == expected


def test_runway_normalizes_restored_queue_metadata():
    now = 1_800_000_000.0
    history = [{"timestamp": now, "preset": "HD", "media_seconds": 60, "encode_seconds": 120}]
    common = {"throughput_stats": {}, "history_entries": history, "window_cfg": None, "now": now}
    expected_jobs = [
        {"size_bytes": 1024**3, "media_seconds": 1800, "preset": ""},
        {"size_bytes": 2 * 1024**3, "media_seconds": 3600, "preset": "HD", "eligible_at": now + 120},
        {"size_bytes": 1024**3, "media_seconds": 1800, "preset": ""},
    ]
    restored_jobs = [
        {"size_bytes": "N/A", "media_seconds": float("nan"), "preset": None, "eligible_at": "unknown"},
        {"size_bytes": str(2 * 1024**3), "media_seconds": "3600", "preset": "HD", "eligible_at": str(now + 120)},
        {"size_bytes": -1, "media_seconds": -1, "preset": "", "eligible_at": float("inf")},
    ]
    expected = compute_queue_runway(expected_jobs, **common)
    assert compute_queue_runway(restored_jobs, **common) == expected
