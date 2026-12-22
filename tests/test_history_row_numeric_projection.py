"""History rows and CSV should not invent numeric values from legacy fields."""
import csv
import io

from bot.web import api, ops


def test_history_projects_invalid_metrics_as_unknown_and_retains_numeric_strings(monkeypatch):
    rows = [
        {"name": "invalid", "input_bytes": False, "output_bytes": " ",
         "ssim": True, "psnr": "nan", "crf": "bad", "media_seconds": "",
         "encode_seconds": -1, "timestamp": False, "remuxed": True},
        {"name": "valid", "input_bytes": "1000", "output_bytes": "400",
         "ssim": ".95", "psnr": "42.7", "crf": "28", "media_seconds": "120",
         "encode_seconds": "60.5", "timestamp": "1700000000", "remuxed": False},
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})

    snapshot = ops.history_snapshot({}, api.HISTORY_KEYS)
    items = {row["name"]: row for row in snapshot["items"]}
    invalid, valid = items["invalid"], items["valid"]
    for field in (
        "input_bytes", "output_bytes", "ssim", "psnr", "crf", "media_seconds",
        "encode_seconds", "timestamp", "saved_pct",
    ):
        assert invalid[field] is None, field
    assert invalid["remuxed"] is True
    assert valid["input_bytes"] == 1000 and valid["output_bytes"] == 400
    assert valid["saved_pct"] == 60
    assert valid["ssim"] == .95 and valid["psnr"] == 42.7 and valid["crf"] == 28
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
