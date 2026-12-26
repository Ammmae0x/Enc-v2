"""Small, process-local alert state. Only terminal outcomes affect the streak."""

import math
import time
from array import array
from statistics import fmean, mean

from bot import LOGS, pyro, pyro_errors
from bot.config import _bot, conf
from bot.utils.analytics_utils import _measure_row, is_completed_record, number
from bot.utils.bot_utils import track_background_task
from bot.utils.tg_gate import tg_gate

_last = {}
_failures = 0


def speed(row):
    if not is_completed_record(row):
        return None
    media = number(row.get("media_seconds"))
    elapsed = number(row.get("encode_seconds"))
    if not row.get("remuxed") and elapsed > 0 and media > 0:
        return number(media / elapsed, None)
    return None


async def notify_owners(text, **kwargs):
    for owner in conf.OWNER.split():
        try:
            await tg_gate.execute(pyro.send_message, int(owner), text, **kwargs)
        except (OSError, RuntimeError, ValueError, pyro_errors.RPCError) as exc:
            LOGS.exception("Owner notification failed: %s", exc)


def alert(kind, text):
    now = time.monotonic()
    if now - _last.get(kind, -math.inf) >= 1800:
        _last[kind] = now
        track_background_task(notify_owners(text), name=f"anomaly_{kind}")


def check_speed(value, records):
    if not getattr(_bot, "anomaly_alerts_enabled", False):
        return
    try:
        current = float(str(value).rstrip("x"))
    except ValueError:
        return
    if not math.isfinite(current) or current <= 0:
        return
    samples = []
    for row in reversed(records):
        sample = speed(row)
        if sample:
            samples.append(sample)
            if len(samples) == 10:
                baseline = mean(samples)
                if current < baseline / 2:
                    alert(
                        "speed",
                        f"Slow encode {current:.2f}x vs {baseline:.2f}x over 10 jobs. Check Railway CPU.",
                    )
                return


def outcome(failed):
    global _failures
    if not failed or not getattr(_bot, "anomaly_alerts_enabled", False):
        _failures = 0
        return
    _failures += 1
    if _failures >= 3:
        alert(
            "failures",
            f"{_failures} consecutive failures or size rejections. Check /failed.",
        )


def benchmarks(records):
    groups = {}
    for row in records:
        if not isinstance(row, dict):
            continue
        good, _held, rate, score, pct, saved = _measure_row(row)
        if not good:
            continue
        name = str(row.get("preset") or "default")
        group = groups.get(name)
        if group is None:
            group = groups[name] = {"jobs": 0, **{metric: array("d") for metric in ("speeds", "savings", "scores", "sizes")}}
        group["jobs"] += 1
        if rate is not None:
            group["speeds"].append(rate)
        if score is not None:
            group["scores"].append(score)
        # Preserve valid legacy percentage-only samples if they have a
        # measured input; do not infer bytes saved without a positive pair.
        if pct is not None and (saved is not None or number(row.get("input_bytes")) > 0):
            group["savings"].append(pct)
        if saved is not None:
            group["sizes"].append(saved)

    def average(values):
        return fmean(values) if values else None

    return [
        {
            "preset": name,
            "jobs": group["jobs"],
            "speed": average(group["speeds"]),
            "savings": average(group["savings"]),
            "ssim": average(group["scores"]),
            "saved_gb": sum(group["sizes"]) / 1e9,
        }
        for name, group in sorted(groups.items())
    ]


def stats_pages(records):
    rows = benchmarks(records or [])
    if not rows:
        yield "No completed jobs in history."
        return
    header = "Preset                 Jobs     x    Save%   SSIM    GB"
    lines = [header]
    for row in rows:

        def fmt(v, digits=2):
            return "—" if v is None else f"{v:.{digits}f}"

        lines.append(
            f"{row['preset']:<22} {row['jobs']:4} {fmt(row['speed']):>5} {fmt(row['savings'], 1):>7} {fmt(row['ssim'], 3):>6} {fmt(row['saved_gb']):>6}"
        )
        if len(lines) >= 42:
            yield "\n".join(lines)
            lines = [header]
    if len(lines) > 1:
        yield "\n".join(lines)
