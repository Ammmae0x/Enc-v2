"""Regression tests for Railway's console-only severity transport."""

import json
import logging
import sys

import pytest

from bot.utils.log_console import make_console_handler


FMT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
DATEFMT = "%d-%b-%y %H:%M:%S"


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        (logging.DEBUG, "debug"),
        (logging.INFO, "info"),
        (logging.WARNING, "warn"),
        (logging.ERROR, "error"),
        (logging.CRITICAL, "error"),
        (25, "info"),
    ],
)
def test_railway_console_preserves_actual_level_and_existing_message(capsys, level, expected):
    handler = make_console_handler(railway=True, fmt=FMT, datefmt=DATEFMT)
    record = logging.LogRecord("bot.neutral", level, __file__, 1, "Done %s", ("fixture",), None)
    record.extra_diagnostic = "not part of the original message"
    legacy = logging.Formatter(FMT, DATEFMT).format(record)
    try:
        handler.handle(record)
    finally:
        handler.close()

    out, err = capsys.readouterr()
    assert not err
    assert len(out.splitlines()) == 1
    assert json.loads(out) == {"level": expected, "message": legacy}


def test_railway_multiline_unicode_and_traceback_remain_one_transport_record(capsys):
    handler = make_console_handler(railway=True, fmt=FMT, datefmt=DATEFMT)
    try:
        raise ValueError("neutral exception")
    except ValueError:
        record = logging.LogRecord("bot.neutral", logging.ERROR, __file__, 1,
                                   "First\nSecond – مرحبا", (), sys.exc_info())
    legacy = logging.Formatter(FMT, DATEFMT).format(record)
    try:
        handler.handle(record)
    finally:
        handler.close()

    out, err = capsys.readouterr()
    assert not err
    assert len(out.splitlines()) == 1
    assert json.loads(out) == {"level": "error", "message": legacy}
    assert "ValueError: neutral exception" in legacy


def test_non_railway_handler_retains_existing_stderr_and_default_formatter(capsys):
    handler = make_console_handler(railway=False, fmt=FMT, datefmt=DATEFMT)
    assert handler.formatter is None  # basicConfig will configure as before.
    handler.setFormatter(logging.Formatter(FMT, DATEFMT))
    record = logging.LogRecord("bot.neutral", logging.INFO, __file__, 1, "fixture", (), None)
    try:
        handler.handle(record)
    finally:
        handler.close()

    out, err = capsys.readouterr()
    assert not out
    assert err == logging.Formatter(FMT, DATEFMT).format(record) + "\n"


def test_railway_console_does_not_change_rotating_file_format(tmp_path, capsys):
    from logging.handlers import RotatingFileHandler

    path = tmp_path / "Logs.txt"
    console = make_console_handler(railway=True, fmt=FMT, datefmt=DATEFMT)
    local_file = RotatingFileHandler(path, maxBytes=1024, backupCount=1, encoding="utf-8")
    local_file.setFormatter(logging.Formatter(FMT, DATEFMT))
    record = logging.LogRecord("bot.neutral", logging.WARNING, __file__, 1,
                               "line one\nline two", (), None)
    try:
        local_file.handle(record)
        console.handle(record)
    finally:
        local_file.close()
        console.close()

    out, err = capsys.readouterr()
    assert not err
    legacy = logging.Formatter(FMT, DATEFMT).format(record)
    assert path.read_text(encoding="utf-8") == legacy + "\n"
    assert json.loads(out) == {"level": "warn", "message": legacy}
