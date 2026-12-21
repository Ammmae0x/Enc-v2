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
