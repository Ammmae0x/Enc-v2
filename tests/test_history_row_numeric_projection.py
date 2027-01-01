"""History rows and CSV should not invent numeric values from legacy fields."""
import csv
import io

from bot.web import api, ops


def test_history_projects_invalid_metrics_as_unknown_and_retains_numeric_strings(monkeypatch):
    rows = [
        {"name": "invalid", "input_bytes": False, "output_bytes": " ",
         "ssim": True, "quality_warning_threshold": "https://private.example/", "psnr": "nan", "crf": "bad", "media_seconds": "",
         "encode_seconds": -1, "timestamp": False, "remuxed": True},
        {"name": "valid", "input_bytes": "1000", "output_bytes": "400",
         "ssim": ".95", "quality_warning_threshold": ".97", "psnr": "42.7", "crf": "28", "media_seconds": "120",
         "encode_seconds": "60.5", "timestamp": "1700000000", "remuxed": False},
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})

    snapshot = ops.history_snapshot({}, api.HISTORY_KEYS)
    items = {row["name"]: row for row in snapshot["items"]}
    invalid, valid = items["invalid"], items["valid"]
    for field in (
        "input_bytes", "output_bytes", "ssim", "psnr", "crf", "media_seconds",
        "encode_seconds", "timestamp", "saved_pct", "quality_warning_threshold",
    ):
        assert invalid[field] is None, field
    assert invalid["remuxed"] is True
    assert valid["input_bytes"] == 1000 and valid["output_bytes"] == 400
    assert valid["saved_pct"] == 60
    assert valid["ssim"] == .95 and valid["psnr"] == 42.7 and valid["crf"] == 28
    assert valid["quality_warning_threshold"] == .97
    assert "private.example" not in str(snapshot)
    assert valid["media_seconds"] == 120 and valid["encode_seconds"] == 60.5
    assert valid["timestamp"] == 1700000000
    assert snapshot["summary"]["avg_ssim"] == .95
    assert snapshot["summary"]["measured_size_jobs"] == 1
    payload, _, count = ops.history_export_csv({})
    exported = {row["name"]: row for row in csv.DictReader(io.StringIO(payload.decode()))}
    assert count == 2
    for field in ("input_bytes", "output_bytes", "ssim", "media_seconds", "encode_seconds", "timestamp"):
        assert exported["invalid"][field] == "", field
    assert exported["invalid"]["remuxed"] == "true"
    assert int(exported["valid"]["input_bytes"]) == 1000
    assert float(exported["valid"]["ssim"]) == .95


def test_history_keeps_iso_dates_and_rejects_negative_sizes_and_invalid_dates():
    assert ops._history_display_value({"timestamp": "2026-12-22T13:00:00+02:00"}, "timestamp") == "2026-12-22T13:00:00+02:00"
    for value in (False, True, "", "nan", "not a date", 0, -1):
        assert ops._history_display_value({"timestamp": value}, "timestamp") is None
    for value in (-0.1, -500, "bad", True, "inf"):
        assert ops._history_display_value({"input_bytes": value}, "input_bytes") is None


def test_legacy_naive_history_dates_project_the_same_instant_as_sort_and_csv(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Africa/Cairo")
    monkeypatch.setattr(ops, "get_display_tz", lambda: tz)
    monkeypatch.setattr(ops.history_utils, "get_display_tz", lambda: tz)
    rows = [
        {"name": "winter", "timestamp": "2026-12-22T13:00:00"},
        {"name": "summer", "timestamp": "2026-07-15T00:30:00"},
        {"name": "date-only", "timestamp": "2026-12-20"},
        {"name": "compact", "timestamp": "20261222T130000+0200"},
        {"name": "utc", "timestamp": "2026-12-22T11:00:00Z"},
        {"name": "second-offset", "timestamp": "2026-12-22T13:00:00+02:00:30"},
        {"name": "pre-epoch", "timestamp": "1900-01-01T00:00:00"},
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})
    snapshot = ops.history_snapshot({}, ("name", "timestamp"))
    items = {row["name"]: row["timestamp"] for row in snapshot["items"]}
    payload, _, _ = ops.history_export_csv({})
    exported = {row["name"]: row["timestamp"] for row in csv.DictReader(io.StringIO(payload.decode()))}
    for row in rows[:-1]:
        value = items[row["name"]]
        dt = datetime.fromisoformat(value)
        assert dt.tzinfo is not None, row["name"]
        assert dt.timestamp() == ops.history_utils.parse_history_timestamp(row["timestamp"], tz=tz)
        assert dt.utcoffset().total_seconds() % 60 == 0
        # The browser and exported CSV receive a timezone-explicit ISO value.
        assert "T" in value and ":" in value
        assert exported[row["name"]] == value
    assert items["pre-epoch"] is None
    assert exported["pre-epoch"] == ""


def test_history_projection_exposes_verified_subtitle_metadata_without_private_fields(monkeypatch):
    rows = [
        {"name": "legacy"},
        {"name": "off", "auto_sub_effective": {"mode": "off", "origin": "global"}},
        {"name": "tag", "auto_sub_effective": {"mode": "soft", "origin": "job", "profile": "low_ram"},
         "auto_sub_attempt": {"mode": "soft", "profile": "low_ram", "status": "planned",
                              "output_tag_status": "matching_track_present", "srt_path": "/private/secret.srt"}},
        {"name": "missing", "auto_sub_attempt": {"mode": "soft", "profile": "standard",
                                                 "status": "planned", "output_tag_status": "tag_absent"}},
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})
    items = {r["name"]: r for r in ops.history_snapshot({}, ("name",))["items"]}
    assert "auto_sub" not in items["legacy"]
    assert items["off"]["auto_sub"] == {"mode": "off", "origin": "global", "status": "off"}
    assert items["tag"]["auto_sub"] == {"mode": "soft", "origin": "job", "profile": "low_ram",
                                       "status": "planned", "output_tag_status": "matching_track_present"}
    assert items["missing"]["auto_sub"]["output_tag_status"] == "tag_absent"
    assert "/private/" not in str(items)

def test_quality_warning_threshold_is_bounded():
    for value in (-0.01, 1.01, False, True, "nan", "inf", "<secret>"):
        assert ops._history_display_value({"quality_warning_threshold": value}, "quality_warning_threshold") is None
    assert ops._history_display_value({"quality_warning_threshold": 0.95}, "quality_warning_threshold") == .95

def test_local_quality_summary_bounds_numeric_fields():
    for value in (-1, 4, False, "2", 1.5):
        assert ops._history_display_value({"quality_low_window_count": value}, "quality_low_window_count") is None
    assert ops._history_display_value({"quality_sample_windows": 3}, "quality_sample_windows") == 3
    assert ops._history_display_value({"quality_worst_ssim": .889343}, "quality_worst_ssim") == .889343
    assert ops._history_display_value({"quality_worst_ssim": "private"}, "quality_worst_ssim") is None
    assert ops._history_display_value({"quality_local_below_threshold": "true"}, "quality_local_below_threshold") is None
