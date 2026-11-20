import asyncio
from datetime import datetime, timedelta
import os
import re
from typing import Any, Optional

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
_window_pause_token: Optional[str] = None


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
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    fn = getattr(enc, "refresh_progress_card", None)
    if callable(fn):
        coro = fn()
        if asyncio.iscoroutine(coro):
            loop.create_task(coro)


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
            if getattr(enc, "_paused_by_window", False) is True and getattr(enc, "_paused_by_disk", False) is not True:
                if enc.resume():
                    enc._paused_by_window = False
                    touched += 1
                    _schedule_card_refresh(enc)
    else:
        if not _window_pause_token or not has_active_pause_lease(WINDOW_PAUSE_STATUS):
            _window_pause_token = acquire_pause_lease(WINDOW_PAUSE_STATUS)
        for enc in get_all_active_encoders():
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


def reconcile_encode_window(*, now: Optional[datetime] = None) -> Optional[dict[str, Any]]:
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
            not getattr(enc, "_is_paused", False) for enc in get_all_active_encoders()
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
    now: Optional[datetime] = None,
    path: Optional[str] = None,
) -> dict[str, Any]:
    """Configure recurring Cairo-time encode window and apply current pause state immediately."""
    store_path = WINDOW_FILE if path is None else path
    start_hm, end_hm = parse_window_spec(spec)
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

    if persist and store_path:
        spec_val = f"{state_obj['start']}-{state_obj['end']}"
        atomic_write_text(store_path, f"{spec_val}\n")
        if path is None or store_path == WINDOW_FILE:
            try:
                from bot.utils.db_utils import schedule_mongo_mirror

                schedule_mongo_mirror(spec_val, "window")
            except Exception:
                pass

    return dict(_bot.encode_window)


def disable_encode_window(*, remove_file: bool = True, path: Optional[str] = None) -> bool:
    """Disable scheduled encode window and release any window-owned pause immediately."""
    store_path = WINDOW_FILE if path is None else path
    had_window = bool(getattr(_bot, "encode_window", None) or _window_pause_token)
    for jid in (_WINDOW_OPEN_JOB_ID, _WINDOW_CLOSE_JOB_ID, _WINDOW_RECONCILE_JOB_ID):
        try:
            window_scheduler.remove_job(jid)
        except Exception:
            pass
    apply_window_state(active=True)
    _bot.encode_window = None
    if remove_file and store_path:
        env_default = str(getattr(conf, "ENCODE_WINDOW", "") or "").strip()
        if env_default:
            atomic_write_text(store_path, f"{_WINDOW_OFF_SENTINEL}\n")
        elif os.path.isfile(store_path):
            try:
                os.remove(store_path)
            except OSError:
                pass
        if path is None or store_path == WINDOW_FILE:
            try:
                from bot.utils.db_utils import schedule_mongo_mirror

                schedule_mongo_mirror(_WINDOW_OFF_SENTINEL, "window")
            except Exception:
                pass
    return had_window


def get_encode_window_status(*, now: Optional[datetime] = None) -> dict[str, Any]:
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


def init_encode_window_on_startup(path: Optional[str] = None) -> None:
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
