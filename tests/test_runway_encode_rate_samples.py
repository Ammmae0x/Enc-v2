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


def test_runway_rejects_future_and_invalid_transfer_observations():
    now = 1_800_000_000.0
    jobs = [{"size_bytes": 2 * 1024**3, "media_seconds": 60, "preset": "HD"}] * 300
    history = [{"timestamp": now, "media_seconds": 60, "encode_seconds": 120, "preset": "HD"}] * 8
    valid = [{"mbps": 2.0, "ts": now - i} for i in range(3)]
    common = {"history_entries": history, "window_cfg": None, "now": now}
    expected = compute_queue_runway(
        jobs, throughput_stats={"recent_downloads": valid, "recent_uploads": valid}, **common,
    )
    future_samples = valid + [{"mbps": 1000, "ts": now + i + 1} for i in range(8)]
    assert compute_queue_runway(
        jobs, throughput_stats={"recent_downloads": future_samples, "recent_uploads": future_samples}, **common,
    ) == expected
    mixed = [
        {"mbps": str(r["mbps"]), "ts": str(r["ts"])} for r in valid
    ] + [
        {"mbps": 1000, "ts": now + 1},
        {"mbps": 1000, "ts": now + 10},
        {"mbps": 1000, "ts": now + 20},
        {"mbps": 1000, "ts": now - 86401},
        {"mbps": float("inf"), "ts": now},
        {"mbps": True, "ts": now},
        {"mbps": 1000, "ts": True},
        {"mbps": 1000, "ts": "invalid"},
        None,
    ]
    actual = compute_queue_runway(
        jobs, throughput_stats={"recent_downloads": mixed, "recent_uploads": mixed}, **common,
    )
    assert actual == expected
    assert actual["sample_coverage"] == "medium"


def test_runway_does_not_claim_coverage_from_invalid_legacy_transfer_totals():
    now = 1_800_000_000.0
    jobs = [{"size_bytes": 1024**3, "media_seconds": 120}] * 100
    history = [{"timestamp": now, "media_seconds": 120, "encode_seconds": 200}] * 8
    common = {"history_entries": history, "window_cfg": None, "now": now}
    expected = compute_queue_runway(jobs, throughput_stats={}, **common)
    assert compute_queue_runway(
        jobs, throughput_stats={"dl_samples": "8", "rolling_dl_mbps": "inf",
                                "ul_samples": True, "rolling_ul_mbps": "bad"}, **common,
    ) == expected
    assert compute_queue_runway(
        jobs, throughput_stats={"recent_downloads": None, "recent_uploads": "bad"}, **common,
    ) == expected
    measured = {"dl_samples": 8, "rolling_dl_mbps": 4, "ul_samples": 8, "rolling_ul_mbps": 3}
    assert compute_queue_runway(
        jobs, throughput_stats={k: str(v) for k, v in measured.items()}, **common,
    ) == compute_queue_runway(jobs, throughput_stats=measured, **common)


def test_runway_ignores_failed_held_or_cancelled_job_samples():
    now = 1_800_000_000.0
    jobs = [{"size_bytes": 1024**2, "media_seconds": 3600, "preset": "HD"}] * 100
    real = {
        "timestamp": now, "media_seconds": 3600, "encode_seconds": 3600,
        "preset": "HD", "input_bytes": 1000000, "output_bytes": 500000,
    }
    discarded = [
        {**real, "status": status, "encode_seconds": 2, "output_bytes": 1000}
        for status in ("failed", "pending", "held", "cancelled")
    ] + [
        {**real, "success": False, "encode_seconds": 1},
        {**real, "quarantined": True, "encode_seconds": 1},
    ]
    completed = [real, {**real, "status": "completed"}, {**real, "status": "success"}]
    common = {"throughput_stats": {}, "window_cfg": None, "now": now}
    expected = compute_queue_runway(jobs, history_entries=completed, **common)
    assert expected["typical_12h"] == 11
    assert compute_queue_runway(jobs, history_entries=completed + discarded * 10, **common) == expected
    assert compute_queue_runway(jobs, history_entries=discarded, **common) == compute_queue_runway(jobs, history_entries=[], **common)


def test_current_runway_projects_only_forecast_fields(monkeypatch):
    from types import SimpleNamespace

    from bot.utils import history_utils, telemetry
    from bot.workers.auto import transcode

    pending = [None, None, [None, None, None, None, [None, False]]]
    done = [None, None, [None, None, None, None, [None, True]]]
    meta = {
        1: {"size_bytes": "1000", "media_seconds": 30, "preset": "HD", "eligible_at": 1,
            "unrelated": [0] * 100},
        2: None,
        3: {"size_bytes": 9000, "preset": "SKIP"},
        4: [("preset", "legacy"), ("unrelated", True)],
    }
    monkeypatch.setattr(telemetry, "_bot", SimpleNamespace(
        queue={1: pending, 2: pending, 3: done, 4: pending}, queue_meta=meta,
        encode_history={"records": []}, encode_window=None, pipeline_overlap=False,
    ))
    now = 1_800_000_000.0
    deadlines = {1: now + 30}
    monkeypatch.setattr(transcode, "retry_deadlines", lambda *, now: deadlines)
    seen = []

    def eligible(qid, supplied):
        assert supplied is deadlines
        seen.append(qid)
        return supplied.get(qid)

    monkeypatch.setattr(transcode, "retry_eligible_at", eligible)
    actual_compute = history_utils.compute_queue_runway
    expected_rows = [dict(meta.get(qid) or {}, eligible_at=deadlines.get(qid)) for qid in (1, 2, 4)]
    expected = actual_compute(expected_rows, throughput_stats={}, history_entries=[],
                              window_cfg=None, now=now, overlap=False)

    def compute(rows, **kwargs):
        assert rows == [
            {"eligible_at": now + 30, "size_bytes": "1000", "media_seconds": 30, "preset": "HD"},
            {"eligible_at": None, "size_bytes": None, "media_seconds": None, "preset": None},
            {"eligible_at": None, "size_bytes": None, "media_seconds": None, "preset": "legacy"},
        ]
        return actual_compute(rows, **kwargs)

    monkeypatch.setattr(history_utils, "compute_queue_runway", compute)
    assert telemetry.current_queue_runway({}, now=now) == expected
    assert seen == [1, 2, 4]
    assert meta[1]["eligible_at"] == 1 and len(meta[1]["unrelated"]) == 100
