import asyncio
import os
import re
from datetime import datetime, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from tzlocal import get_localzone

from bot import LOGS
from bot.config import _bot, conf
from bot.utils.bot_utils import (
    acquire_pause_lease,
    atomic_write_text,
    has_active_pause_lease,
    release_pause_lease_now,
)
from bot.utils.time_utils import get_display_tz

WINDOW_FILE = ".window.txt"
WINDOW_PAUSE_STATUS = "window_pause"
_WINDOW_OPEN_JOB_ID = "encode_window_open"
_WINDOW_CLOSE_JOB_ID = "encode_window_close"
_WINDOW_RECONCILE_JOB_ID = "encode_window_reconcile"
_WINDOW_OFF_SENTINEL = "off"
_WINDOW_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")
_window_pause_token: str | None = None


def addjob(delay: int, function, id="0", name="RSS"):
    scheduler.add_job(
        function,
        trigger=IntervalTrigger(seconds=delay),
        id=id,
        name=name,
        misfire_grace_time=15,
        max_instances=1,
        next_run_time=datetime.now() + timedelta(seconds=20),
        replace_existing=True,
    )


scheduler = AsyncIOScheduler(timezone=str(get_localzone()))
window_scheduler = AsyncIOScheduler(timezone=get_display_tz())


def parse_window_spec(spec: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """Parse `HH:MM-HH:MM` (24h Cairo time) into `((sh, sm), (eh, em))`."""
    m = _WINDOW_RE.match(str(spec or "").strip())
    if not m:
        raise ValueError("Expected HH:MM-HH:MM (24-hour Cairo time, e.g. 01:00-09:00).")
    sh, sm, eh, em = (int(m.group(i)) for i in range(1, 5))
    if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
        raise ValueError("Hours must be 00-23 and minutes 00-59.")
    if (sh, sm) == (eh, em):
        raise ValueError("Window start and end times cannot be identical.")
    return (sh, sm), (eh, em)


def format_window_hm(hm: tuple[int, int]) -> str:
    return f"{int(hm[0]):02d}:{int(hm[1]):02d}"


def format_window_12h(hm: tuple[int, int]) -> str:
    return datetime(2026, 1, 1, int(hm[0]), int(hm[1])).strftime("%I:%M %p")


def is_within_window(
    now_dt: datetime,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
) -> bool:
    """Return True when `now_dt` (localized to display TZ) lies inside `[start, end)`."""
    tz = get_display_tz()
    local_dt = now_dt.replace(tzinfo=tz) if now_dt.tzinfo is None else now_dt.astimezone(tz)
    cur_m = local_dt.hour * 60 + local_dt.minute
    start_m = int(start_hm[0]) * 60 + int(start_hm[1])
    end_m = int(end_hm[0]) * 60 + int(end_hm[1])
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def _schedule_card_refresh(enc: Any) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    fn = getattr(enc, "refresh_progress_card", None)
    if callable(fn):
        coro = fn()
        if asyncio.iscoroutine(coro):
            from bot.utils.bot_utils import track_background_task

            track_background_task(coro,name="card_refresh")


def is_encode_window_closed(*, now: datetime | None = None) -> bool:
    """Return True when an encode window is configured and currently CLOSED."""
    cfg = getattr(_bot, "encode_window", None)
    if not isinstance(cfg, dict):
        return False
    spec = f"{cfg.get('start', '')}-{cfg.get('end', '')}"
    try:
        start_hm, end_hm = parse_window_spec(spec)
    except ValueError:
        return not bool(cfg.get("active", True))
    tz = get_display_tz()
    return not is_within_window(now or datetime.now(tz), start_hm, end_hm)


def apply_window_state(*, active: bool) -> dict[str, Any]:
    """Pause/resume queue & active encoders according to window openness."""
    global _window_pause_token
    from bot.workers.encoders.encode import get_all_active_encoders

    touched = 0
    if active:
        if _window_pause_token:
            release_pause_lease_now(_window_pause_token)
            _window_pause_token = None
        for enc in get_all_active_encoders():
            enc._window_override = False
            enc._window_resume_confirm_until = 0.0
            if getattr(enc, "_paused_by_window", False) is True and getattr(enc, "_paused_by_disk", False) is not True:
                if enc.resume():
                    enc._paused_by_window = False
                    touched += 1
                    _schedule_card_refresh(enc)
    else:
        if not _window_pause_token or not has_active_pause_lease(WINDOW_PAUSE_STATUS):
            _window_pause_token = acquire_pause_lease(WINDOW_PAUSE_STATUS)
        for enc in get_all_active_encoders():
            if getattr(enc, "_window_override", False) is True:
                continue
            if getattr(enc, "_is_paused", False):
                # Record window ownership if already paused by disk guard so disk-resume cannot escape closed window
                if getattr(enc, "_paused_by_disk", False) is True:
                    enc._paused_by_window = True
            elif enc.pause():
                enc._paused_by_window = True
                touched += 1
                _schedule_card_refresh(enc)

    if isinstance(getattr(_bot, "encode_window", None), dict):
        _bot.encode_window["active"] = bool(active)
        _bot.encode_window["pause_token"] = _window_pause_token

    LOGS.info(
        f"[EncodeWindow] state={'OPEN' if active else 'CLOSED'} | touched_encoders={touched}"
    )
    return {"active": bool(active), "touched": touched}


def reconcile_encode_window(*, now: datetime | None = None) -> dict[str, Any] | None:
    """Reconcile active/paused state against clock (recovers DST spring-forward skipped ticks)."""
    cfg = getattr(_bot, "encode_window", None)
    if not isinstance(cfg, dict):
        return None
    spec = f"{cfg.get('start', '')}-{cfg.get('end', '')}"
    try:
        start_hm, end_hm = parse_window_spec(spec)
    except ValueError:
        return None
    tz = get_display_tz()
    expected_open = is_within_window(now or datetime.now(tz), start_hm, end_hm)
    cur_active = bool(cfg.get("active"))
    has_unpaused_encoder = False
    if not expected_open:
        from bot.workers.encoders.encode import get_all_active_encoders

        has_unpaused_encoder = any(
            not getattr(enc, "_is_paused", False) and getattr(enc, "_window_override", False) is not True
            for enc in get_all_active_encoders()
        )
    if expected_open != cur_active or (
        not expected_open and (not has_active_pause_lease(WINDOW_PAUSE_STATUS) or has_unpaused_encoder)
    ):
        return apply_window_state(active=expected_open)
    return None


async def _on_window_open() -> None:
    apply_window_state(active=True)


async def _on_window_close() -> None:
    apply_window_state(active=False)


async def _on_window_reconcile() -> None:
    reconcile_encode_window()


def _ensure_window_scheduler_started() -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    if not window_scheduler.running:
        window_scheduler.start()


def configure_encode_window(
    spec: str,
    *,
    persist: bool = True,
    now: datetime | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Configure recurring Cairo-time encode window and apply current pause state immediately."""
    store_path = WINDOW_FILE if path is None else path
    start_hm, end_hm = parse_window_spec(spec)
    spec_val = f"{format_window_hm(start_hm)}-{format_window_hm(end_hm)}"
    if persist and store_path:
        if atomic_write_text(store_path, f"{spec_val}\n") is False:
            raise OSError("Could not save encode window")
    tz = get_display_tz()
    window_scheduler.configure(timezone=tz) if not window_scheduler.running else None

    window_scheduler.add_job(
        _on_window_open,
        trigger=CronTrigger(hour=start_hm[0], minute=start_hm[1], timezone=tz),
        id=_WINDOW_OPEN_JOB_ID,
        name="EncodeWindowOpen",
        misfire_grace_time=60,
        max_instances=1,
        replace_existing=True,
    )
    window_scheduler.add_job(
        _on_window_close,
        trigger=CronTrigger(hour=end_hm[0], minute=end_hm[1], timezone=tz),
        id=_WINDOW_CLOSE_JOB_ID,
        name="EncodeWindowClose",
        misfire_grace_time=60,
        max_instances=1,
        replace_existing=True,
    )
    window_scheduler.add_job(
        _on_window_reconcile,
        trigger=IntervalTrigger(seconds=60),
        id=_WINDOW_RECONCILE_JOB_ID,
        name="EncodeWindowReconcile",
        misfire_grace_time=30,
        max_instances=1,
        replace_existing=True,
    )
    _ensure_window_scheduler_started()

    ref_now = now or datetime.now(tz)
    is_open = is_within_window(ref_now, start_hm, end_hm)
    state_obj = {
        "start": format_window_hm(start_hm),
        "end": format_window_hm(end_hm),
        "start_12h": format_window_12h(start_hm),
        "end_12h": format_window_12h(end_hm),
        "timezone": str(tz),
        "active": is_open,
        "pause_token": None,
    }
    _bot.encode_window = state_obj
    apply_window_state(active=is_open)

    if persist and store_path and (path is None or store_path == WINDOW_FILE):
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(spec_val, "window")
        except Exception:
            pass

    return dict(_bot.encode_window)


def disable_encode_window(*, remove_file: bool = True, path: str | None = None) -> bool:
    """Disable scheduled encode window and release any window-owned pause immediately."""
    store_path = WINDOW_FILE if path is None else path
    had_window = bool(getattr(_bot, "encode_window", None) or _window_pause_token)
    if remove_file and store_path:
        env_default = str(getattr(conf, "ENCODE_WINDOW", "") or "").strip()
        if env_default:
            if atomic_write_text(store_path, f"{_WINDOW_OFF_SENTINEL}\n") is False:
                raise OSError("Could not save disabled encode window")
        else:
            try:
                os.remove(store_path)
            except FileNotFoundError:
                pass
    for jid in (_WINDOW_OPEN_JOB_ID, _WINDOW_CLOSE_JOB_ID, _WINDOW_RECONCILE_JOB_ID):
        try:
            window_scheduler.remove_job(jid)
        except Exception:
            pass
    apply_window_state(active=True)
    _bot.encode_window = None
    if remove_file and store_path and (path is None or store_path == WINDOW_FILE):
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(_WINDOW_OFF_SENTINEL, "window")
        except Exception:
            pass
    return had_window


def get_encode_window_status(*, now: datetime | None = None) -> dict[str, Any]:
    tz = get_display_tz()
    cur_dt = now or datetime.now(tz)
    local_dt = cur_dt.replace(tzinfo=tz) if cur_dt.tzinfo is None else cur_dt.astimezone(tz)
    cfg = getattr(_bot, "encode_window", None)
    return {
        "configured": isinstance(cfg, dict),
        "timezone": str(tz),
        "now_12h": local_dt.strftime("%I:%M %p"),
        "now_24h": local_dt.strftime("%H:%M"),
        "window": dict(cfg) if isinstance(cfg, dict) else None,
    }


def init_encode_window_on_startup(path: str | None = None) -> None:
    store_path = WINDOW_FILE if path is None else path
    spec = ""
    if store_path and os.path.isfile(store_path):
        try:
            with open(store_path, "r", encoding="utf-8") as fh:
                spec = fh.read().strip()
        except Exception:
            spec = ""
    if spec.casefold() == _WINDOW_OFF_SENTINEL:
        return
    if not spec:
        spec = str(getattr(conf, "ENCODE_WINDOW", "") or "").strip()
    if not spec or spec.casefold() == _WINDOW_OFF_SENTINEL:
        return
    try:
        configure_encode_window(spec, persist=False, path=store_path)
    except Exception as exc:
        LOGS.warning(f"[EncodeWindow] Failed to restore window '{spec}': {exc}")


# ======================================================================
# P30: Scheduled Cairo Daily Digest (`/digest HH:MM|off|now`)
# ======================================================================

_DIGEST_JOB_ID = "daily_cairo_digest"
_DIGEST_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_digest_time(spec: str) -> tuple[int, int]:
    """Parse `HH:MM` (24-hour Cairo time) into `(hour, minute)`."""
    m = _DIGEST_TIME_RE.match(str(spec or "").strip())
    if not m:
        raise ValueError("Expected HH:MM in 24-hour Cairo time (e.g. 09:00 or 22:30).")
    h, mn = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mn <= 59):
        raise ValueError("Hours must be 00-23 and minutes 00-59.")
    return h, mn


def build_daily_digest_html(*, now_ts: float | None = None) -> str:
    """Build 24h Cairo daily compression, queue ETA, and container health digest card."""
    import time as _time

    from bot.utils.bot_utils import get_readable_file_size, hbs
    from bot.utils.history_utils import (
        _coerce_nonneg_int, average_encode_speed, format_storage_change_html,
        parse_history_timestamp, retained_history_records_snapshot,
    )
    from bot.utils.telemetry import collect_health_snapshot
    from bot.utils.ui_utils import html_escape

    ref_now = _time.time() if now_ts is None else float(now_ts)
    cutoff = ref_now - 86400.0
    records = retained_history_records_snapshot()
    recent_24h = []
    tz = get_display_tz()
    in_24h = out_24h = measured_jobs = 0
    for record in records:
        if not isinstance(record, dict) or (
            record.get("status", "completed") not in ("completed", "success")
            or record.get("success") is False or record.get("quarantined")
        ):
            continue
        timestamp = parse_history_timestamp(record.get("timestamp"), tz=tz)
        if timestamp is None or not cutoff <= timestamp <= ref_now:
            continue
        recent_24h.append(record)
        # Match the dashboard's measured-volume semantics: an old partial
        # size record or boolean flag cannot establish saved storage.
        source, output = record.get("input_bytes"), record.get("output_bytes")
        source = 0 if isinstance(source, bool) else _coerce_nonneg_int(source)
        output = 0 if isinstance(output, bool) else _coerce_nonneg_int(output)
        if source > 0 and output > 0:
            in_24h += source
            out_24h += output
            measured_jobs += 1

    jobs_24h = len(recent_24h)
    speed_24h = average_encode_speed(recent_24h)
    avg_spd = f"{speed_24h:.2f}x" if speed_24h > 0.0 else "N/A"

    snap = collect_health_snapshot()
    mem = snap["memory"]
    disk = snap["disk"]
    q = snap["queue"]
    tp = (snap.get("media") or {}).get("throughput") or {}

    now_lbl = datetime.fromtimestamp(ref_now, tz=tz).strftime("%Y-%m-%d %I:%M %p")
    q_pref = "~" if q["approx"] else ""
    q_line = (
        f"{q['count']} job(s) · ETA {q_pref}{q['eta_str']} (~{q['finish_clock']})"
        if q["count"] > 0
        else "Empty (Idle)"
    )

    storage_lines = []
    if measured_jobs:
        volume_label = "Volume" if measured_jobs == jobs_24h else f"Measured volume ({measured_jobs}/{jobs_24h} jobs)"
        storage_lines = [
            f"• <b>{volume_label}:</b> <code>{html_escape(hbs(in_24h) or '0 B')} → {html_escape(hbs(out_24h) or '0 B')}</code>",
            format_storage_change_html(in_24h, out_24h, savings_label="Space Saved"),
        ]
    else:
        storage_lines = ["• <b>Storage change:</b> unknown (no recorded input/output size pairs)"]

    lines = [
        f"<b>🗞 Daily Cairo Encode Digest</b> (<code>{html_escape(now_lbl)}</code>)",
        "",
        "<b>📊 Last 24 Hours:</b>",
        f"• <b>Completed:</b> <code>{jobs_24h}</code> job(s) | <b>Avg Speed:</b> <code>{avg_spd}</code>",
        *storage_lines,
        "",
        "<b>🩺 Live Queue &amp; Container Health:</b>",
        f"• <b>Queue:</b> <code>{html_escape(q_line)}</code>",
        f"• <b>Failed Dead-Letter:</b> <code>{snap['failed_count']}</code> | <b>Warn/Err Ring:</b> <code>{snap['error_ring_count']}</code>",
        f"• <b>RAM:</b> <code>{mem['pct']:.1f}%</code> ({html_escape(get_readable_file_size(mem['used_bytes']))}/{html_escape(get_readable_file_size(mem['limit_bytes']))}) | "
        f"<b>Free Disk:</b> <code>{html_escape(get_readable_file_size(disk['free_bytes']))}</code>",
        f"• <b>Throughput:</b> ↓ <code>{float(tp.get('rolling_dl_mbps', 0.0)):.2f} MB/s</code> | ↑ <code>{float(tp.get('rolling_ul_mbps', 0.0)):.2f} MB/s</code>",
    ]
    if q["count"]:
        from bot.utils.telemetry import current_queue_runway

        runway = current_queue_runway(tp, now=ref_now)
        lines.append(
            f"• <b>Runway:</b> 24h {runway['typical_24h']}/{runway['pessimistic_24h']} · "
            f"48h {runway['typical_48h']}/{runway['pessimistic_48h']} (typical/pessimistic)"
        )
    return "\n".join(lines)


async def send_daily_digest() -> bool:
    """Deliver scheduled daily Cairo digest to LOG_CHANNEL or primary OWNER."""
    from bot import tele
    from bot.utils.tg_gate import tg_gate

    target_chat = int(getattr(conf, "LOG_CHANNEL", 0) or 0)
    if not target_chat:
        try:
            target_chat = int(str(conf.OWNER).split()[0])
        except Exception:
            return False
    from bot.utils.bot_utils import sync_to_async

    html = await sync_to_async(build_daily_digest_html)
    try:
        sent = await tg_gate.execute(
            tele.send_message,
            target_chat,
            html,
            parse_mode="html",
            max_retries=1,
            max_wait=5.0,
            raise_on_flood=False,
        )
        if not sent:
            LOGS.warning("[DailyDigest] Telegram did not acknowledge delivery")
            return False
        return True
    except Exception as exc:
        LOGS.warning(f"[DailyDigest] Delivery failed: {exc}")
        return False


class DigestScheduleSaveError(OSError):
    """The digest setting could not be persisted before scheduling."""


def _persist_daily_digest_time(value: str) -> None:
    from bot.workers.handlers.settings import update_runtime_setting

    previous = getattr(_bot, "digest_time", ""), getattr(_bot, "digest_disabled", False)
    try:
        update_runtime_setting("digest_time", value, persist=True, sync_runtime=False)
    except (OSError, RuntimeError) as exc:
        _bot.digest_time, _bot.digest_disabled = previous
        raise DigestScheduleSaveError("Could not save the daily digest") from exc


def configure_daily_digest(spec: str, *, persist: bool = True) -> dict[str, Any]:
    """Schedule daily Cairo digest at `HH:MM` on `window_scheduler`."""
    h, m = parse_digest_time(spec)
    hhmm = f"{h:02d}:{m:02d}"
    if persist:
        _persist_daily_digest_time(hhmm)
    tz = get_display_tz()
    if not window_scheduler.running:
        window_scheduler.configure(timezone=tz)
    window_scheduler.add_job(
        send_daily_digest,
        trigger=CronTrigger(hour=h, minute=m, timezone=tz),
        id=_DIGEST_JOB_ID,
        name="DailyCairoDigest",
        misfire_grace_time=120,
        max_instances=1,
        replace_existing=True,
    )
    _ensure_window_scheduler_started()
    _bot.digest_time = hhmm
    _bot.digest_disabled = False
    return {"enabled": True, "time_24h": hhmm, "time_12h": format_window_12h((h, m)), "timezone": str(tz)}


def disable_daily_digest(*, persist: bool = True) -> bool:
    had = bool(getattr(_bot, "digest_time", ""))
    if persist:
        _persist_daily_digest_time("off")
    try:
        window_scheduler.remove_job(_DIGEST_JOB_ID)
        had = True
    except Exception:
        pass
    _bot.digest_time = ""
    return had


def get_daily_digest_status() -> dict[str, Any]:
    tz = get_display_tz()
    spec = str(getattr(_bot, "digest_time", "") or "").strip()
    if spec:
        try:
            h, m = parse_digest_time(spec)
            return {"enabled": True, "time_24h": f"{h:02d}:{m:02d}", "time_12h": format_window_12h((h, m)), "timezone": str(tz)}
        except ValueError:
            pass
    return {"enabled": False, "time_24h": "", "time_12h": "", "timezone": str(tz)}


def init_daily_digest_on_startup() -> None:
    raw_bot = str(getattr(_bot, "digest_time", "") or "").strip()
    if raw_bot.lower() in ("off", "none"):
        return
    if not raw_bot and getattr(_bot, "digest_disabled", False):
        return
    spec = raw_bot or str(getattr(conf, "DAILY_DIGEST_TIME", "") or "").strip()
    if not spec or spec.lower() in ("off", "none"):
        return
    try:
        configure_daily_digest(spec, persist=False)
        LOGS.info(f"[DailyDigest] Scheduled daily Cairo digest at {spec}")
    except Exception as exc:
        LOGS.warning(f"[DailyDigest] Failed to restore schedule '{spec}': {exc}")
