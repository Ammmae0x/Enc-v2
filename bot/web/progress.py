"""Only the latest status for each transfer stage is retained."""

import math
import time
from uuid import uuid4

from bot.config import conf

_samples = {}


class TransferSlot:
    """Last sample for a caller-owned individual transfer."""

    def __init__(self):
        self.sample = None
        self.closed = False
        self.display_name = None
        self.expected_bytes = None


def finish_transfer(stage, slot, *, keep_complete=False):
    """Clear only the terminal owner's sample, never that of a newer transfer."""
    if slot is None or slot.closed:
        return
    sample = slot.sample
    slot.closed = True
    slot.sample = None
    if (
        sample is not None and _samples.get(stage) is sample
        and not (keep_complete and sample[2]["progress"] == 100)
    ):
        _samples.pop(stage, None)


def _byte_count(value):
    if isinstance(value, bool):
        return None
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return count if count >= 0 else None


def _positive_float(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 and math.isfinite(number) else None


def display_basename(value):
    """Return a bounded logical filename, not a URL, full path or transfer identity."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if "://" in value or value.lower().startswith(("http:", "https:", "magnet:")):
        return None
    label = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
    label = "".join(ch for ch in label if ord(ch) >= 32 and ord(ch) != 127).strip()
    return label[:256] if label and label not in (".", "..") else None


def transfer(
    stage, filename, current, total, *, start=None, speed=None, slot=None,
    category=None, display_name=None, fragment_index=None, fragment_count=None,
):
    if not conf.WEB_DASHBOARD_ENABLED or (slot is not None and slot.closed):
        return
    current = _byte_count(current)
    total = _byte_count(total) or None
    if current is None:
        return
    # Ownership-bound metadata may know the expected Telegram size even
    # when the callback reports total=0. Treat that denominator as an
    # estimate, not a completion receipt. If bytes exceed it, stop using it.
    expected = getattr(slot, "expected_bytes", None) if slot is not None else None
    estimated = total is None and type(expected) is int and expected > 0 and current <= expected
    if estimated:
        total = expected
    now = time.monotonic()
    identity = str(filename or "").removeprefix("File: ")
    # A caller may explicitly supply a logical name. Never expose the
    # internal staging identity or its directory as the dashboard label.
    label = display_basename(display_name)
    prior = slot.sample if slot is not None else _samples.get(stage)
    wall_start = _positive_float(start)
    continuing = (
        prior is not None and prior[4] == identity and prior[3] <= current
        and prior[2]["progress"] != 100 and prior[5] == wall_start
    )
    if continuing:
        began = prior[1]
        initial_bytes = prior[6]
    else:
        # Convert a known caller start once, then measure monotonic elapsed time.
        # Without that start, the first callback may already include many bytes
        # (e.g. a resumed prefetch), so use its byte count as the baseline too.
        elapsed_hint = max(0.0, time.time() - wall_start) if wall_start else 0.0
        began = now - elapsed_hint
        initial_bytes = 0 if elapsed_hint else current
    if speed is None:
        try:
            speed = (current - initial_bytes) / (now - began) if now > began else None
        except OverflowError:
            speed = None
    speed = _positive_float(speed)
    eta = None
    if speed is not None and total is not None and (not estimated or current < total):
        try:
            estimate = max(0, total - current) / speed
            if math.isfinite(estimate):
                eta = int(estimate)
        except OverflowError:
            pass
    percent = None
    if total and total > 0:
        # Rounding must not mark an unfinished sample complete and shorten its lifetime.
        percent = 100.0 if not estimated and current >= total else min(99.9, max(0.0, round(100 * current / total, 1)))
    # The browser can animate between two confirmed samples only when the
    # owner/generation is known to be the same. This random presentation
    # token is unrelated to filename, queue ID, paths or credentials.
    progress_token = None
    if slot is not None:
        progress_token = (prior[2].get("progress_token") if continuing else None) or uuid4().hex
    # Optional already-reported part counts are presentation metadata only.
    # Never infer a byte percentage, completion, or network work from them.
    parts = {}
    if (
        type(fragment_index) is int and type(fragment_count) is int
        and 0 <= fragment_index <= fragment_count <= 2**53 - 1
        and fragment_count > 0
    ):
        parts = {"fragment_index": fragment_index, "fragment_count": fragment_count}
    sample = (
        now,
        began,
        {
            "progress": percent,
            "speed": f"{speed / 1048576:.2f} MiB/s" if speed else None,
            "eta": eta,
            "current_bytes": current,
            "total_bytes": total,
            **({"progress_estimated": True} if estimated else {}),
            **({"progress_token": progress_token} if progress_token else {}),
            **({"category": "nsfw"} if category == "nsfw" else {}),
            **({"display_name": label} if label else {}),
            **parts,
        },
        current,
        identity,  # Private transfer identity for timing. Only the metrics reach Overview.
        wall_start,
        initial_bytes,
    )
    _samples[stage] = sample
    if slot is not None:
        slot.sample = sample


def latest(stage, *, slot=None):
    row = slot.sample if slot is not None else _samples.get(stage)
    if row and time.monotonic() - row[0] < (2 if row[2]["progress"] == 100 else 45):
        return row[2]
    return None
