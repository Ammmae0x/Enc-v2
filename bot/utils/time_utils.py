"""Timezone, DST fallback, and human-friendly completion-clock ETA formatting helpers."""

from __future__ import annotations

import logging
import math
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

_LOGS = logging.getLogger(__name__)
DEFAULT_DISPLAY_TIMEZONE = "Africa/Cairo"


def _last_weekday_of_month(year: int, month: int, weekday: int) -> int:
    """Return day-of-month for the last occurrence of `weekday` (Mon=0..Sun=6)."""
    if month == 12:
        nxt_first = datetime(year + 1, 1, 1)
    else:
        nxt_first = datetime(year, month + 1, 1)
    last_day = nxt_first - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day.day - offset


@lru_cache(maxsize=16)
def _egypt_local_transitions(year: int) -> tuple[datetime, datetime, datetime, datetime]:
    """Cache immutable annual transition boundaries, shared across fallback instances."""
    spring = datetime(year, 4, _last_weekday_of_month(year, 4, 4))
    autumn = datetime(year, 10, _last_weekday_of_month(year, 10, 3), 23)
    return spring, spring + timedelta(hours=1), autumn, autumn + timedelta(hours=1)


class _EgyptRuleTZ(tzinfo):
    """Exact Africa/Cairo EET (+02:00) / EEST (+03:00) fallback if system tzdata is missing.

    Rule (restored April 2023):
      - DST begins at 00:00 EET on the last Friday of April (clocks spring forward to 01:00).
      - DST ends at 24:00 EEST on the last Thursday of October (00:00 Friday EEST -> 23:00 Thursday EET,
        i.e. 21:00 UTC Thursday).
    """

    def _dst_bounds_utc(self, year: int) -> tuple[datetime, datetime]:
        spring, _, _, autumn_end = _egypt_local_transitions(year)
        start_utc = spring - timedelta(hours=2)
        end_utc = autumn_end - timedelta(hours=3)
        return start_utc, end_utc

    def _is_dst(self, dt: datetime | None) -> bool:
        if dt is None:
            return False
        naive = dt.replace(tzinfo=None)
        if dt.tzinfo is self:
            spring, start_local, end_fold_start, end_local = _egypt_local_transitions(naive.year)
            # PEP 495 selects the post-transition offset for fold=1, even
            # during the nonexistent spring hour. The repeated autumn hour
            # uses fold=1 to select standard time.
            if spring <= naive < start_local:
                return bool(dt.fold)
            if end_fold_start <= naive < end_local:
                return not dt.fold
            return start_local <= naive < end_local
        utc_naive = (dt.astimezone(UTC) if dt.tzinfo else dt).replace(tzinfo=None)
        start_utc, end_utc = self._dst_bounds_utc(utc_naive.year)
        return start_utc <= utc_naive < end_utc

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=3) if self._is_dst(dt) else timedelta(hours=2)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1) if self._is_dst(dt) else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "EEST" if self._is_dst(dt) else "EET"

    def fromutc(self, dt: datetime) -> datetime:
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        utc_naive = dt.replace(tzinfo=None)
        start_utc, end_utc = self._dst_bounds_utc(utc_naive.year)
        is_dst = start_utc <= utc_naive < end_utc
        offset = timedelta(hours=3 if is_dst else 2)
        fold = 1 if (end_utc <= utc_naive < end_utc + timedelta(hours=1)) else 0
        return (utc_naive + offset).replace(tzinfo=self, fold=fold)


def _get_configured_tz_name(name: str | None = None) -> str:
    if name is not None:
        cleaned = str(name).strip()
        return cleaned or DEFAULT_DISPLAY_TIMEZONE
    try:
        from bot.config import conf

        cfg = getattr(conf, "DISPLAY_TIMEZONE", DEFAULT_DISPLAY_TIMEZONE)
        return str(cfg or DEFAULT_DISPLAY_TIMEZONE).strip() or DEFAULT_DISPLAY_TIMEZONE
    except Exception:
        return DEFAULT_DISPLAY_TIMEZONE


def validate_display_timezone(name: str | None = None) -> str:
    """Validate configured timezone name, warning once and falling back cleanly if invalid."""
    tz_name = _get_configured_tz_name(name)
    try:
        ZoneInfo(tz_name)
        return tz_name
    except Exception as exc:
        if tz_name == DEFAULT_DISPLAY_TIMEZONE:
            _LOGS.warning(
                "[time] system ZoneInfo unavailable for %s (%s); using built-in Cairo DST fallback",
                tz_name,
                exc,
            )
            return DEFAULT_DISPLAY_TIMEZONE
        _LOGS.warning(
            "[time] invalid DISPLAY_TIMEZONE=%r (%s); falling back to %s",
            tz_name,
            exc,
            DEFAULT_DISPLAY_TIMEZONE,
        )
        return DEFAULT_DISPLAY_TIMEZONE


@lru_cache(maxsize=8)
def get_display_tz(name: str | None = None) -> tzinfo:
    """Resolve display tzinfo via ZoneInfo (using tzdata) with Egypt DST fallback."""
    tz_name = _get_configured_tz_name(name)
    try:
        return ZoneInfo(tz_name)
    except Exception:
        if tz_name != DEFAULT_DISPLAY_TIMEZONE:
            try:
                return ZoneInfo(DEFAULT_DISPLAY_TIMEZONE)
            except Exception:
                pass
        if tz_name == DEFAULT_DISPLAY_TIMEZONE or tz_name:
            return _EgyptRuleTZ()
        return timezone(timedelta(hours=2), "EET")


def _format_stdr(seconds: int) -> str:
    minutes, sec = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{sec:02d}"


def format_finish_clock(
    eta_s: float,
    *,
    now: datetime | None = None,
    tz: tzinfo | None = None,
) -> str:
    """Format expected completion wall-clock time in 12-hour format (e.g. '03:05 PM')."""
    tz_obj = tz or get_display_tz()
    if now is None:
        cur = datetime.now(tz_obj)
    elif now.tzinfo is None:
        cur = now.replace(tzinfo=tz_obj)
    else:
        cur = now.astimezone(tz_obj)

    try:
        seconds = float(eta_s)
        if not math.isfinite(seconds):
            return "N/A"
        delta_s = max(0, int(round(seconds)))
        end = (cur.astimezone(UTC) + timedelta(seconds=delta_s)).astimezone(tz_obj)
    except (TypeError, ValueError, OverflowError):
        # A corrupt legacy ETA or unrepresentable calendar projection must
        # not take down the status/dashboard that displays it.
        return "N/A"
    days = (end.date() - cur.date()).days
    clock = end.strftime("%I:%M %p").lstrip("0")
    if days <= 0:
        return clock
    if days == 1:
        return f"Tomorrow {clock}"
    return f"+{days}d {clock}"


def _parse_hhmm_pair(val: Any) -> tuple[int, int] | None:
    raw = str(val or "").strip()
    if ":" not in raw:
        return None
    parts = raw.split(":", 1)
    if not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def iter_encode_window_segments(
    start: datetime,
    tz_obj: tzinfo,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
    *,
    segment_limit: int = 366,
) -> Iterator[tuple[datetime, datetime, bool]]:
    """Yield UTC segments whose local clock remains inside or outside the window."""
    start_min = start_hm[0] * 60 + start_hm[1]
    end_min = end_hm[0] * 60 + end_hm[1]
    overnight = start_min > end_min

    # Window edges are wall times, but encoding consumes elapsed UTC seconds.
    # Include both folds for repeated wall times and split at any offset jump
    # before the next edge (the jump itself may open or close the window).
    cursor = start.astimezone(UTC)
    for _ in range(segment_limit):
        local = cursor.astimezone(tz_obj)
        candidates = []
        for day in (local, local + timedelta(days=1)):
            for hour, minute in (start_hm, end_hm):
                for fold in (0, 1):
                    edge = day.replace(
                        hour=hour, minute=minute, second=0, microsecond=0, fold=fold
                    ).astimezone(UTC)
                    if edge > cursor:
                        candidates.append(edge)
        boundary = min(candidates)
        offset = local.utcoffset()
        if boundary.astimezone(tz_obj).utcoffset() != offset:
            lo, hi = cursor, boundary
            while hi - lo > timedelta(microseconds=1):
                mid = lo + (hi - lo) // 2
                if mid.astimezone(tz_obj).utcoffset() == offset:
                    lo = mid
                else:
                    hi = mid
            boundary = hi

        cur_min = local.hour * 60 + local.minute
        is_open = (
            cur_min >= start_min or cur_min < end_min
            if overnight
            else start_min <= cur_min < end_min
        )
        yield cursor, boundary, is_open
        cursor = boundary


def project_finish_datetime_with_window(
    eta_s: float,
    *,
    now: datetime,
    window_cfg: dict[str, Any] | None = None,
) -> datetime | None:
    """Project a local ETA, or return None beyond the bounded window forecast."""
    tz_obj = now.tzinfo or get_display_tz()
    cur = now if now.tzinfo is not None else now.replace(tzinfo=tz_obj)
    try:
        remaining = float(eta_s or 0.0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(remaining):
        return None
    remaining = max(0.0, remaining)
    cfg = window_cfg if isinstance(window_cfg, dict) else {}
    start_hm = _parse_hhmm_pair(cfg.get("start"))
    end_hm = _parse_hhmm_pair(cfg.get("end"))
    if not remaining:
        return cur
    try:
        if start_hm is None or end_hm is None or start_hm == end_hm:
            return (cur.astimezone(UTC) + timedelta(seconds=remaining)).astimezone(tz_obj)

        # Keep projections bounded, but never consume the unprojected remainder
        # as continuous work after exhausting the recurring window segments.
        for opened, closed, is_open in iter_encode_window_segments(
            cur, tz_obj, start_hm, end_hm, segment_limit=1500
        ):
            if is_open:
                avail_s = (closed - opened).total_seconds()
                if remaining <= avail_s:
                    return (opened + timedelta(seconds=remaining)).astimezone(tz_obj)
                remaining -= avail_s
    except (ValueError, OverflowError):
        return None
    return None


def project_finish_clock_with_window(
    eta_s: float,
    *,
    now: datetime | None = None,
    window_cfg: dict[str, Any] | None = None,
    tz: tzinfo | None = None,
) -> str:
    """Project local finish wall-clock time accounting for recurring `/window` open/closed pauses."""
    if not isinstance(window_cfg, dict):
        return format_finish_clock(eta_s, now=now, tz=tz)

    start_hm = _parse_hhmm_pair(window_cfg.get("start"))
    end_hm = _parse_hhmm_pair(window_cfg.get("end"))
    if start_hm is None or end_hm is None or start_hm == end_hm:
        return format_finish_clock(eta_s, now=now, tz=tz)

    tz_obj = tz or get_display_tz()
    if now is None:
        cur = datetime.now(tz_obj)
    elif now.tzinfo is None:
        cur = now.replace(tzinfo=tz_obj)
    else:
        cur = now.astimezone(tz_obj)

    sim = project_finish_datetime_with_window(eta_s, now=cur, window_cfg=window_cfg)
    if sim is None:
        return "N/A"
    start_date = cur.date()
    days = (sim.date() - start_date).days
    clock = sim.strftime("%I:%M %p").lstrip("0")
    if days <= 0:
        return clock
    if days == 1:
        return f"Tomorrow {clock}"
    return f"+{days}d {clock}"


def _is_finish_clock_enabled(override: bool | None = None) -> bool:
    if override is not None:
        return bool(override)
    try:
        from bot.config import conf

        return bool(getattr(conf, "SHOW_FINISH_CLOCK", True))
    except Exception:
        return True


def format_eta_value(
    eta_s: float | None,
    *,
    paused: bool = False,
    show_clock: bool | None = None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
) -> tuple[str, str]:
    """Return `(base_duration_str, clock_suffix_str)` for flexible Markdown or HTML card rendering."""
    if eta_s is None:
        return "N/A", " (Paused ⏸)" if paused else ""
    try:
        val = float(eta_s)
    except (TypeError, ValueError):
        return "N/A", " (Paused ⏸)" if paused else ""
    if not math.isfinite(val) or val < 0:
        return "N/A", " (Paused ⏸)" if paused else ""

    eta_int = max(0, int(round(val)))
    base = _format_stdr(eta_int)
    if paused:
        return base, " (Paused ⏸)"
    if not _is_finish_clock_enabled(show_clock):
        return base, ""
    clock = format_finish_clock(eta_int, now=now, tz=tz)
    return base, f" (Ends ~{clock})"


def format_eta_line(
    eta_s: float | None,
    *,
    paused: bool = False,
    show_clock: bool | None = None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    short: bool = False,
) -> str:
    """Format complete ETA string including 12h completion clock or paused indicator."""
    base, suffix = format_eta_value(
        eta_s,
        paused=paused,
        show_clock=show_clock,
        now=now,
        tz=tz,
    )
    if base == "N/A":
        return "N/A (Paused)" if paused else "N/A"
    if paused:
        return f"{base} (Paused)"
    if not suffix:
        return base
    if short:
        clock = format_finish_clock(float(eta_s), now=now, tz=tz)
        return f"{base} → {clock}"
    return f"{base}{suffix}"
