"""History CSV export must retain exact UTF-8 bytes without a full Unicode copy."""
import csv
import io
import tracemalloc

from bot.web import ops


def _baseline_csv(rows, query):
    matches = ops._filter_sort_history(rows, query)
    with io.StringIO() as buf:
        writer = csv.writer(buf, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(ops.HISTORY_CSV_COLUMNS)
        for rec in matches:
            writer.writerow([
                ops._csv_safe_cell(ops._history_display_value(rec, col))
                for col in ops.HISTORY_CSV_COLUMNS
            ])
        return buf.getvalue().encode("utf-8")


def test_csv_bytes_match_existing_unicode_newline_quoting_filter_order(monkeypatch):
    rows = [
        {"name": 'مقطع, "عربي" 🎞️\r\npart', "preset": "standard", "input_bytes": 20,
         "output_bytes": 10, "timestamp": 3, "ssim": .97, "remuxed": True},
        {"name": "long-" + "文🙂" * 20000, "preset": "standard", "timestamp": 1},
        {"name": "not included", "preset": "other", "timestamp": 4},
        {"name": "sample\nseparate", "preset": "standard", "timestamp": 2, "fallback": False},
    ]
    query = {"preset": "standard"}
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})
    expected = _baseline_csv(rows, query)
    payload, name, count = ops.history_export_csv(query)
    assert payload == expected
    assert count == 3
    assert name.startswith("enc-v2-history-") and name.endswith(".csv")
    assert payload.endswith(b"\r\n")
    exported = list(csv.DictReader(io.StringIO(payload.decode("utf-8"), newline="")))
    assert [row["name"] for row in exported] == [rows[0]["name"], rows[3]["name"], rows[1]["name"]]


def test_csv_export_bounded_temporary_allocation_on_multilingual_history(monkeypatch):
    rows = [
        {"name": f"Neutral {i:05} " + "abc " * 35 + "🎞️", "preset": "standard",
         "codec": "libx265", "category": "general", "input_bytes": 2000 + i,
         "output_bytes": 1000, "timestamp": i + 1, "ssim": .98}
        for i in range(2000)
    ]
    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": rows})
    tracemalloc.start()
    try:
        payload, _, count = ops.history_export_csv({})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert count == len(rows)
    assert payload == _baseline_csv(rows, {})
    # Generous bound for sort scratch, CSV writer and byte buffer; this
    # rejects retaining the full widened Unicode string plus wire payload.
    assert peak < len(payload) * 3 + 256 * 1024
