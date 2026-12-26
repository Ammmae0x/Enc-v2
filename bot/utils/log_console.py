"""Console-only Railway log formatting; leave file and ring handlers unchanged."""

import json
import logging
import sys


class RailwayConsoleFormatter(logging.Formatter):
    """Wrap the existing formatted message in Railway's one-line log format."""

    def format(self, record: logging.LogRecord) -> str:
        if record.levelno >= logging.ERROR:
            level = "error"
        elif record.levelno >= logging.WARNING:
            level = "warn"
        elif record.levelno >= logging.INFO:
            level = "info"
        else:
            level = "debug"
        # Use the same formatter as the local text log, including any
        # formatted exception text, and do not serialize arbitrary extras.
        # JSON escaping keeps newlines in the message, not in the transport.
        return json.dumps(
            {"level": level, "message": super().format(record)},
            ensure_ascii=True,
            separators=(",", ":"),
        )


def make_console_handler(*, railway: bool, fmt: str, datefmt: str) -> logging.StreamHandler:
    if not railway:
        return logging.StreamHandler()
    # Railway labels stderr as error regardless of application severity.
    # Structured stdout allows the explicit severity to be respected.
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RailwayConsoleFormatter(fmt, datefmt))
    return handler
