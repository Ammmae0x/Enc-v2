"""Bound exceptional log tails without changing ordinary log output."""
import pytest

from bot.utils import os_utils


@pytest.mark.parametrize("content,n,expected", [
    (b"", 5, ""),
    (b"one\ntwo\nthree\n", 2, "two\nthree\n"),
    (b"one\ntwo\nthree", 2, "two\nthree\n"),
    (b"one\r\ntwo\r\nthree", 2, "two\nthree\n"),
    (("A" * 20000 + "\nعربي\n😀").encode(), 2, "عربي\n😀\n"),
    (b"one\n\nthree\n", 2, "\nthree\n"),
    (b"one\n", 0, ""),
])
def test_normal_log_tail_is_preserved(tmp_path, content, n, expected):
    p = tmp_path / "log"
    p.write_bytes(content)
    assert os_utils.read_last_n_lines(str(p), n) == expected


def test_oversized_single_line_is_bounded_and_explicit(tmp_path):
    p = tmp_path / "log"
    cap = os_utils._LOG_TAIL_MAX_BYTES
    p.write_bytes(b"X" * (cap * 4) + b"\nlast event\n")
    result = os_utils.read_last_n_lines(str(p), 2)
    assert result.startswith("[Earlier log text omitted: tail byte limit.")
    assert result.endswith("\nlast event\n")
    assert len(result.encode()) <= cap + 128
    # An ordinary last line is still complete even if a previous one is huge.
    assert os_utils.read_last_n_lines(str(p), 1) == "last event\n"


def test_sufficient_complete_lines_do_not_claim_truncation(tmp_path):
    p = tmp_path / "log"
    p.write_bytes(b"X" * (os_utils._LOG_TAIL_MAX_BYTES * 2) + b"\nA\nB")
    assert os_utils.read_last_n_lines(str(p), 2) == "A\nB\n"


def test_missing_log_is_empty(tmp_path):
    assert os_utils.read_last_n_lines(str(tmp_path / "missing"), 2) == ""
