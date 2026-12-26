"""History summary/facets retain legacy numeric semantics while normalizing once."""
import math

import pytest

from bot.web import ops


@pytest.fixture
def history_rows():
    return [
        {"name": "first", "preset": " High ", "codec": "x265", "category": "nsfw",
         "input_bytes": 1000, "output_bytes": 400, "saved_pct": None, "ssim": .98,
         "remuxed": True, "timestamp": 1},
        {"name": "second", "preset": "High", "codec": "x265", "category": "nsfw",
         "input_bytes": "500", "output_bytes": "600", "saved_pct": "-20", "ssim": ".9",
         "fallback": True, "timestamp": 2},
        {"name": "third", "preset": "", "codec": "", "category": None,
         "input_bytes": False, "output_bytes": 300, "saved_pct": True, "ssim": True,
         "timestamp": 3},
        {"name": "fourth", "preset": "Other", "codec": "AV1", "category": "general",
         "input_bytes": "invalid", "output_bytes": "invalid", "saved_pct": "12.5", "ssim": "nan",
         "timestamp": 4},
        {"name": "fifth", "preset": " ", "codec": None, "category": " ",
         "input_bytes": -3, "output_bytes": "50", "saved_pct": math.nan, "ssim": .8,
         "timestamp": 5},
        None, "legacy-invalid-row",
    ]


@pytest.mark.parametrize("sort", ["newest", "saved_pct", "size", "ssim"])
def test_history_summary_and_facets_for_legacy_numeric_values(monkeypatch, history_rows, sort):
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot",
                        lambda: {"records": history_rows})
    result = ops.history_snapshot({"sort": sort}, ("name",))
    summary = result["summary"]
    assert result["total"] == summary["total_jobs"] == 5
    assert summary["total_input_bytes"] == 1500
    assert summary["total_output_bytes"] == 1350
    assert summary["total_saved_bytes"] == 150
    assert summary["avg_savings_pct"] == 17.5
    assert summary["avg_ssim"] == .8933
    assert summary["remux_count"] == summary["fallback_count"] == 1
    assert result["facets"] == {
        "presets": ["High", "Other"], "codecs": ["AV1", "x265"], "categories": ["general", "nsfw"],
    }
    filtered = ops.history_snapshot({"sort": sort, "category": "NSFW"}, ("name",))
    assert filtered["total"] == filtered["summary"]["total_jobs"] == 2
    assert filtered["summary"]["total_input_bytes"] == 1500
    assert filtered["summary"]["total_output_bytes"] == 1000
    assert filtered["summary"]["total_saved_bytes"] == 500
    assert filtered["summary"]["avg_savings_pct"] == 20.0
    assert filtered["summary"]["avg_ssim"] == .94
    assert filtered["facets"] == result["facets"]
    empty = ops.history_snapshot({"q": "not-found"}, ("name",))
    assert empty["summary"]["total_jobs"] == 0
    assert empty["summary"]["avg_savings_pct"] is None
    assert empty["summary"]["avg_ssim"] is None


def test_history_measured_savings_excludes_unpaired_sizes(monkeypatch):
    rows = [
        {"name": "large", "input_bytes": 1000, "output_bytes": 100, "saved_pct": 90},
        {"name": "small", "input_bytes": 10, "output_bytes": 30, "saved_pct": -200},
        {"name": "unknown-output", "input_bytes": 10000, "output_bytes": None},
        {"name": "unknown-input", "input_bytes": False, "output_bytes": 5000},
        {"name": "invalid", "input_bytes": -9, "output_bytes": "bad"},
        {"name": "legacy-zero", "input_bytes": 100, "output_bytes": 0},
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})
    summary = ops.history_snapshot({}, ("name",))["summary"]
    assert summary["measured_size_jobs"] == 2
    assert summary["measured_input_bytes"] == 1010
    assert summary["measured_output_bytes"] == 130
    assert summary["measured_saved_bytes"] == 880
    filtered = ops.history_snapshot({"q": "unknown-output"}, ("name",))["summary"]
    assert filtered["measured_size_jobs"] == 0
    assert filtered["measured_saved_bytes"] is None


def test_saved_percent_order_display_and_csv_do_not_invent_missing_values(monkeypatch):
    import csv
    import io

    rows = [
        {"name": "known-reduction", "input_bytes": 100, "output_bytes": 60},
        {"name": "known-growth", "input_bytes": 100, "output_bytes": 150},
        {"name": "missing-output", "input_bytes": 100},
        {"name": "missing-input", "output_bytes": 90},
        {"name": "invalid-pct", "input_bytes": 100, "output_bytes": 120, "saved_pct": "nan"},
        {"name": "legacy-reported", "saved_pct": "10"},
        {"name": "missing-zero", "input_bytes": 100, "output_bytes": 0},
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})
    query = {"sort": "saved_pct"}
    result = ops.history_snapshot(query, ("name", "saved_pct"))
    names = [row["name"] for row in result["items"]]
    assert names[:4] == ["known-reduction", "legacy-reported", "invalid-pct", "known-growth"]
    assert set(names[4:]) == {"missing-output", "missing-input", "missing-zero"}
    metrics = {row["name"]: row["saved_pct"] for row in result["items"]}
    assert [metrics[n] for n in names[:4]] == [40.0, 10.0, -20.0, -50.0]
    assert all(metrics[n] is None for n in names[4:])
    assert result["summary"]["avg_savings_pct"] == -5.0

    data, _, count = ops.history_export_csv(query)
    exported = list(csv.DictReader(io.StringIO(data.decode("utf-8"))))
    assert count == len(rows)
    assert [row["name"] for row in exported] == names
    assert [float(row["saved_pct"]) for row in exported[:4]] == [40, 10, -20, -50]
    assert all(row["saved_pct"] == "" for row in exported[4:])


def test_history_saved_percent_matches_measured_sizes_and_analytics(monkeypatch):
    import csv
    import io

    from bot.utils import analytics_utils

    rows = [
        {"name": "growth", "preset": "HD", "input_bytes": 100, "output_bytes": 150, "saved_pct": 95},
        {"name": "reduction", "preset": "HD", "input_bytes": 100, "output_bytes": 75, "saved_pct": -10},
        {"name": "legacy", "preset": "HD", "saved_pct": 10},
        {"name": "invalid", "preset": "HD", "saved_pct": 120},
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})
    query = {"sort": "saved_pct"}
    result = ops.history_snapshot(query, ("name", "saved_pct"))
    expected = [("reduction", 25.0), ("legacy", 10.0), ("growth", -50.0), ("invalid", None)]
    assert [(row["name"], row["saved_pct"]) for row in result["items"]] == expected
    rank = analytics_utils.analytics(rows)["presets"][0]
    assert result["summary"]["avg_savings_pct"] == rank["avg_saved_pct"] == -5
    data, _, count = ops.history_export_csv(query)
    exported = list(csv.DictReader(io.StringIO(data.decode("utf-8"))))
    assert count == len(rows)
    assert [(row["name"], float(row["saved_pct"]) if row["saved_pct"] else None)
            for row in exported] == expected


def test_history_compact_samples_preserve_full_summary_and_lifetime(monkeypatch):
    from statistics import mean
    rows = [
        {"name": f"clip-{i}", "preset": "standard", "timestamp": i + 1,
         "input_bytes": 1000 + i, "output_bytes": 501 + i // 3,
         "ssim": str(0.8 + i / 10000)}
        for i in range(250)
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot",
                        lambda: {"records": [None, *rows, "invalid"]})
    query = {"page": 4, "sort": "saved_pct"}
    result = ops.history_snapshot(query, ("name",))
    assert result["page"] == 4 and len(result["items"]) == 50
    assert result["total"] == result["lifetime"]["retained_records"] == len(rows)
    assert result["lifetime"]["total_input_bytes"] == sum(row["input_bytes"] for row in rows)
    assert result["lifetime"]["total_output_bytes"] == sum(row["output_bytes"] for row in rows)
    expected_pct = mean(100 * (r["input_bytes"] - r["output_bytes"]) / r["input_bytes"] for r in rows)
    assert result["summary"]["avg_savings_pct"] == round(expected_pct, 1)
    assert result["summary"]["avg_ssim"] == round(mean(float(r["ssim"]) for r in rows), 4)


@pytest.mark.parametrize("sort", ["saved_pct", "ssim"])
def test_history_scalar_sort_keeps_extreme_finite_values_ahead_of_missing(sort):
    rows = [
        {"name": "missing-old", sort: None},
        {"name": "negative-old", sort: -1e300},
        {"name": "invalid", sort: "-inf"},
        {"name": "negative-new", sort: -1e300},
        {"name": "positive", sort: 0},
        {"name": "missing-new", sort: None},
    ]
    assert [r["name"] for r in ops._filter_sort_history(rows, {"sort": sort})] == [
        "positive", "negative-new", "negative-old", "missing-new", "invalid", "missing-old",
    ]
