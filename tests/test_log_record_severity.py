"""Log diagnostics must inspect structured header levels, not message text."""
from bot.utils import os_utils


def test_log_severity_ignores_embedded_level_markers(tmp_path):
    p = tmp_path / "Logs.txt"
    rows = [
        "01-Jan-27 18:00:00 - bot - INFO - file name - ERROR - fake",
        "01-Jan-27 18:00:01 - bot - ERROR - payload - INFO - expected",
        "01-Jan-27 18:00:02 - bot - WARNING - message - CRITICAL - quoted",
        "01-Jan-27 18:00:03 - bot - CRITICAL - payload - INFO - quoted",
        "01-Jan-27 18:00:04 - bot - DEBUG - text - ERROR - fake",
        "01-Jan-27 18:00:05 - bot - INFO - title Traceback (most recent call last): inside",
        "01-Jan-27 18:00:06 - bot - ERROR - Traceback (most recent call last):",
        "  File test.py",
        "ValueError: expected",
        "01-Jan-27 18:00:07 - bot - INFO - normal",
        "non-record - WARNING - embedded",
    ]
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    filtered, count = os_utils.read_filtered_log_lines(str(p), mode="errors", limit=30)
    assert count == 4
    assert filtered.splitlines() == [rows[1], rows[2], rows[3], rows[6], rows[7], rows[8]]
    summary = os_utils.summarize_log_file(str(p))
    assert summary["total_lines"] == len(rows)
    assert [summary[k] for k in ("info_count", "warning_count", "error_count", "critical_count")] == [3, 1, 2, 1]
    assert summary["recent_issues"] == [rows[1], rows[2], rows[3], rows[6]]
    # Literal search intentionally still matches message contents.
    grep, hits = os_utils.read_filtered_log_lines(str(p), mode="grep", query="fake")
    assert hits == 2 and grep.splitlines() == [rows[0], rows[4]]


def test_bare_traceback_continuation_and_next_record(tmp_path):
    p = tmp_path / "Logs.txt"
    rows = [
        "01-Jan-27 18:00:00 - bot - ERROR - failed",
        "Traceback (most recent call last):",
        "  File test.py",
        "ValueError: bad",
        "01-Jan-27 18:00:01 - bot - INFO - recovered",
    ]
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    filtered, count = os_utils.read_filtered_log_lines(str(p), mode="errors")
    assert count == 2 and filtered.splitlines() == rows[:4]
