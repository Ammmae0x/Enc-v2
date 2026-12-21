"""Only the latest status for each transfer stage is retained."""

import time

from bot.config import conf

_samples = {}


def transfer(stage, filename, current, total, *, start=None, speed=None):
    if not conf.WEB_DASHBOARD_ENABLED:
        return
    now = time.time()
    identity = str(filename or "").removeprefix("File: ")
    prior = _samples.get(stage)
    if not start:
        start = (
            prior[1]
            if prior and prior[4] == identity and prior[3] <= current and prior[2]["progress"] != 100
            else now
        )
    if speed is None:
        speed = current / (now - start) if now > start else None
    percent = None
    if total and total > 0:
        # Rounding must not mark an unfinished sample complete and shorten its lifetime.
        percent = 100.0 if current >= total else min(99.9, max(0.0, round(100 * current / total, 1)))
    _samples[stage] = (
        time.monotonic(),
        start,
        {
            "progress": percent,
            "speed": f"{speed / 1048576:.2f} MiB/s" if speed else None,
            "eta": int(max(0, total - current) / speed) if speed and total else None,
        },
        current,
        identity,  # Private transfer identity for timing. Only the metrics reach Overview.
    )


def latest(stage):
    row = _samples.get(stage)
    if row and time.monotonic() - row[0] < (2 if row[2]["progress"] == 100 else 45):
        return row[2]
    return None
