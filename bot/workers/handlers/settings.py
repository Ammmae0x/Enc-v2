"""Interactive live `/settings` control panel (`cfg_*` callbacks) with JSON + MongoDB persistence."""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Optional

from bot import LOGS
from bot.config import _bot, conf
from bot.utils.bot_utils import atomic_write_text
from bot.utils.callback_protocol import extract_callback_identity, safe_callback_answer
from bot.utils.msg_utils import edit_message, reply_message, try_delete, user_is_owner
from bot.utils.ui_utils import html_escape, ui_button

SETTINGS_FILE = ".settings.json"
_settings_lock = threading.Lock()

VALID_TABS = ("pipeline", "media", "uploads", "guards")
_STALL_STEPS = (0, 180, 300, 600, 900)
_DISK_STEPS = (0.0, 1.0, 2.0, 5.0, 10.0)
_UPLOAD_TARGET_STEPS = (
    ["telegram"],
    ["turbo"],
    ["telegram", "turbo"],
)

_BOOL_KEYS: dict[str, tuple[str, str, str]] = {
    # key -> (runtime _bot attr, display label, default conf attr)
    "quiet": ("quiet_mode", "Quiet Mode", "QUIET_MODE"),
    "remux": ("smart_remux", "Smart Remux", "SMART_REMUX_IF_MATCH"),
    "hwfb": ("hw_sw_fallback", "HW→SW Fallback", "HW_SW_FALLBACK"),
    "sample": ("auto_sample", "Auto-Sample Highlights", "AUTO_SAMPLE"),
    "sheet": ("auto_sheet", "Auto Contact Sheet", "AUTO_SHEET"),
    "spoiler": ("spoiler_mode", "Spoiler Privacy Mode", "UVS"),
    "split2g": ("auto_split_2gb", "Auto-Split >1.95 GiB", "AUTO_SPLIT_2GB"),
    "bloat": ("bloat_guard", "Size-Bloat Guard", "BLOAT_GUARD"),
}


def snapshot_runtime_settings() -> dict[str, Any]:
    """Capture current mutable runtime settings into a JSON-serializable dict."""
    return {
        "quiet_mode": bool(getattr(_bot, "quiet_mode", getattr(conf, "QUIET_MODE", False))),
        "smart_remux": bool(getattr(_bot, "smart_remux", getattr(conf, "SMART_REMUX_IF_MATCH", False))),
        "hw_sw_fallback": bool(getattr(_bot, "hw_sw_fallback", getattr(conf, "HW_SW_FALLBACK", True))),
        "auto_sample": bool(getattr(_bot, "auto_sample", getattr(conf, "AUTO_SAMPLE", False))),
        "auto_sheet": bool(getattr(_bot, "auto_sheet", getattr(conf, "AUTO_SHEET", False))),
        "spoiler_mode": bool(getattr(_bot, "spoiler_mode", getattr(conf, "UVS", False))),
        "auto_split_2gb": bool(getattr(_bot, "auto_split_2gb", getattr(conf, "AUTO_SPLIT_2GB", True))),
        "bloat_guard": bool(getattr(_bot, "bloat_guard", getattr(conf, "BLOAT_GUARD", False))),
        "stall_timeout_sec": int(getattr(_bot, "stall_timeout_sec", getattr(conf, "STALL_TIMEOUT_SEC", 300))),
        "disk_min_free_gb": float(getattr(_bot, "disk_min_free_gb", getattr(conf, "DISK_MIN_FREE_GB", 2.0))),
        "upload_targets": list(getattr(conf, "UPLOAD_TARGETS", ["telegram"]) or ["telegram"]),
    }


def apply_settings_dict(raw: dict[str, Any]) -> None:
    """Apply persisted settings dictionary onto live `_bot` / `conf` state."""
    if not isinstance(raw, dict):
        return
    for attr in (
        "quiet_mode",
        "smart_remux",
        "hw_sw_fallback",
        "auto_sample",
        "auto_sheet",
        "spoiler_mode",
        "auto_split_2gb",
        "bloat_guard",
    ):
        if attr in raw:
            setattr(_bot, attr, bool(raw[attr]))
    if "spoiler_mode" in raw:
        conf.UVS = bool(raw["spoiler_mode"])
    if "stall_timeout_sec" in raw:
        try:
            _bot.stall_timeout_sec = max(0, int(raw["stall_timeout_sec"]))
        except (TypeError, ValueError):
            pass
    if "disk_min_free_gb" in raw:
        try:
            val = max(0.0, float(raw["disk_min_free_gb"]))
            _bot.disk_min_free_gb = val
            conf.DISK_MIN_FREE_GB = val
        except (TypeError, ValueError):
            pass
    if "upload_targets" in raw and isinstance(raw["upload_targets"], list):
        valid = [t for t in raw["upload_targets"] if t in ("telegram", "turbo")]
        if valid:
            conf.UPLOAD_TARGETS = valid
            conf.UPLOAD_MODE = "both" if set(valid) == {"telegram", "turbo"} else valid[0]


def save_settings_store(path: Optional[str] = None) -> dict[str, Any]:
    store = SETTINGS_FILE if path is None else path
    snap = snapshot_runtime_settings()
    serialized = json.dumps(snap, indent=2, sort_keys=True) + "\n"
    with _settings_lock:
        atomic_write_text(store, serialized)
    if path is None or store == SETTINGS_FILE:
        try:
            from bot.utils.db_utils import schedule_mongo_mirror

            schedule_mongo_mirror(serialized.rstrip("\n"), "settings")
        except Exception:
            pass
    return snap


def init_settings_on_startup(path: Optional[str] = None) -> dict[str, Any]:
    store = SETTINGS_FILE if path is None else path
    if not store or not os.path.isfile(store):
        return snapshot_runtime_settings()
    with _settings_lock:
        try:
            with open(store, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                apply_settings_dict(raw)
                LOGS.info(f"[settings] Loaded live runtime settings from {store}")
        except Exception as exc:
            LOGS.warning(f"[settings] Failed to load {store}: {exc}")
    return snapshot_runtime_settings()


def _badge(val: bool) -> str:
    return "🟢 ON" if val else "🔴 OFF"


def render_settings_panel(tab: str = "pipeline") -> tuple[str, list[list[Any]]]:
    """Render tabbed HTML settings dashboard and compact inline button keyboard."""
    active_tab = tab if tab in VALID_TABS else "pipeline"
    snap = snapshot_runtime_settings()

    tab_labels = [
        ("pipeline", "⚙️ Pipeline"),
        ("media", "🎬 Media"),
        ("uploads", "📤 Uploads"),
        ("guards", "🛡 Guards"),
    ]
    tab_row = [
        ui_button(
            f"• {lbl} •" if t == active_tab else lbl,
            data=f"cfg_tab_{t}",
            style="primary" if t == active_tab else "default",
        )
        for t, lbl in tab_labels
    ]
    # Split 4 tabs into 2x2 rows for clean mobile readability
    buttons: list[list[Any]] = [tab_row[:2], tab_row[2:]]

    if active_tab == "pipeline":
        from bot.utils.watermark_utils import load_watermark_config

        wm_cfg = load_watermark_config()
        wm_on = bool(wm_cfg.get("enabled", False))
        html = (
            "<b>⚙️ Live Control Panel — Pipeline</b>\n\n"
            f"• <b>Quiet Mode:</b> <code>{_badge(snap['quiet_mode'])}</code>\n"
            f"• <b>Smart Remux:</b> <code>{_badge(snap['smart_remux'])}</code>\n"
            f"• <b>HW→SW Fallback:</b> <code>{_badge(snap['hw_sw_fallback'])}</code>\n"
            f"• <b>Watermark (/wm):</b> <code>{_badge(wm_on)}</code>\n\n"
            "<i>Tap any control below to apply live — saved across restarts.</i>"
        )
        buttons.append([
            ui_button(f"Quiet: {'ON' if snap['quiet_mode'] else 'OFF'}", data="cfg_tog_quiet_pipeline", style="success" if snap["quiet_mode"] else "default"),
            ui_button(f"Remux: {'ON' if snap['smart_remux'] else 'OFF'}", data="cfg_tog_remux_pipeline", style="success" if snap["smart_remux"] else "default"),
        ])
        buttons.append([
            ui_button(f"HW Fallback: {'ON' if snap['hw_sw_fallback'] else 'OFF'}", data="cfg_tog_hwfb_pipeline", style="success" if snap["hw_sw_fallback"] else "default"),
            ui_button(f"Watermark: {'ON' if wm_on else 'OFF'}", data="cfg_tog_wm_pipeline", style="success" if wm_on else "default"),
        ])
    elif active_tab == "media":
        html = (
            "<b>🎬 Live Control Panel — Media &amp; Previews</b>\n\n"
            f"• <b>Auto-Sample Highlights:</b> <code>{_badge(snap['auto_sample'])}</code>\n"
            f"• <b>Auto Contact Sheet (4x4):</b> <code>{_badge(snap['auto_sheet'])}</code>\n"
            f"• <b>Spoiler Privacy Mode:</b> <code>{_badge(snap['spoiler_mode'])}</code>\n\n"
            "<i>Spoiler Mode blurs videos, screenshot galleries, sheets (photo), and samples.</i>"
        )
        buttons.append([
            ui_button(f"Auto-Sample: {'ON' if snap['auto_sample'] else 'OFF'}", data="cfg_tog_sample_media", style="success" if snap["auto_sample"] else "default"),
            ui_button(f"Auto-Sheet: {'ON' if snap['auto_sheet'] else 'OFF'}", data="cfg_tog_sheet_media", style="success" if snap["auto_sheet"] else "default"),
        ])
        buttons.append([
            ui_button(f"Spoiler Mode: {'ON' if snap['spoiler_mode'] else 'OFF'}", data="cfg_tog_spoiler_media", style="success" if snap["spoiler_mode"] else "default"),
        ])
    elif active_tab == "uploads":
        tgt_str = " + ".join(t.title() for t in snap["upload_targets"])
        html = (
            "<b>📤 Live Control Panel — Uploads</b>\n\n"
            f"• <b>Auto-Split &gt; 1.95 GiB:</b> <code>{_badge(snap['auto_split_2gb'])}</code>\n"
            f"• <b>Upload Targets:</b> <code>{html_escape(tgt_str)}</code>\n\n"
            "<i>Auto-Split losslessly segments &gt;1.95 GiB Telegram outputs while Turbo keeps the full file.</i>"
        )
        buttons.append([
            ui_button(f"Auto-Split 2GB: {'ON' if snap['auto_split_2gb'] else 'OFF'}", data="cfg_tog_split2g_uploads", style="success" if snap["auto_split_2gb"] else "default"),
            ui_button(f"Targets: {tgt_str}", data="cfg_stp_targets_uploads", style="primary"),
        ])
    else:
        stall_s = snap["stall_timeout_sec"]
        stall_lbl = "OFF" if stall_s <= 0 else f"{stall_s // 60}m"
        disk_gb = snap["disk_min_free_gb"]
        disk_lbl = "OFF" if disk_gb <= 0 else f"{disk_gb:g} GB"
        html = (
            "<b>🛡 Live Control Panel — Safety Guards</b>\n\n"
            f"• <b>Size-Bloat Guard:</b> <code>{_badge(snap['bloat_guard'])}</code>\n"
            f"• <b>Stall Watchdog Timeout:</b> <code>{stall_lbl}</code>\n"
            f"• <b>Disk Min Free Guard:</b> <code>{disk_lbl}</code>\n\n"
            "<i>Tap stepper pills to cycle thresholds immediately.</i>"
        )
        buttons.append([
            ui_button(f"Bloat Guard: {'ON' if snap['bloat_guard'] else 'OFF'}", data="cfg_tog_bloat_guards", style="success" if snap["bloat_guard"] else "default"),
        ])
        buttons.append([
            ui_button(f"Stall: {stall_lbl} ↻", data="cfg_stp_stall_guards", style="primary"),
            ui_button(f"Disk: {disk_lbl} ↻", data="cfg_stp_disk_guards", style="primary"),
        ])

    buttons.append([ui_button("✖️ Close", data="cfg_close", style="danger")])
    return html, buttons


async def settings_cmd(event, args, client=None):
    """Open interactive `/settings` live control panel (owner-only)."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    req_tab = str(args or "").strip().lower()
    tab = req_tab if req_tab in VALID_TABS else "pipeline"
    html, buttons = render_settings_panel(tab)
    return await reply_message(
        event,
        html,
        quote=True,
        buttons=buttons,
        parse_mode="html",
        disable_preview=True,
    )


def handle_settings_callback_action(data: str, *, settings_path: Optional[str] = None) -> tuple[str, Optional[str], Optional[list[list[Any]]]]:
    """Pure synchronous state transition for `cfg_*` callbacks.

    Returns `(toast_text, updated_html_or_None, updated_buttons_or_None)`.
    """
    raw = str(data or "").strip()
    if raw == "cfg_close":
        return "Closed settings panel.", "<b>⚙️ Settings Panel Closed.</b>", []

    if raw.startswith("cfg_tab_"):
        tab = raw[len("cfg_tab_"):]
        if tab not in VALID_TABS:
            tab = "pipeline"
        html, btns = render_settings_panel(tab)
        return f"Switched to {tab.title()}", html, btns

    if raw.startswith("cfg_tog_"):
        rest = raw[len("cfg_tog_"):]
        parts = rest.rsplit("_", 1)
        key = parts[0]
        tab = parts[1] if len(parts) == 2 and parts[1] in VALID_TABS else "pipeline"

        if key == "wm":
            from bot.utils.watermark_utils import (
                is_watermark_configured,
                load_watermark_config,
                save_watermark_config,
            )

            wm_cfg = load_watermark_config()
            want_on = not bool(wm_cfg.get("enabled", False))
            if want_on and not is_watermark_configured(wm_cfg):
                html, btns = render_settings_panel(tab)
                return "Configure /wm text or /wm set first!", html, btns
            wm_cfg["enabled"] = want_on
            save_watermark_config(wm_cfg)
            html, btns = render_settings_panel(tab)
            return f"Watermark {'ON' if wm_cfg['enabled'] else 'OFF'}", html, btns

        spec = _BOOL_KEYS.get(key)
        if not spec:
            return "Unknown setting.", None, None
        attr, label, conf_attr = spec
        new_val = not bool(getattr(_bot, attr, getattr(conf, conf_attr, False)))
        setattr(_bot, attr, new_val)
        if attr == "spoiler_mode":
            conf.UVS = new_val
        save_settings_store(path=settings_path)
        html, btns = render_settings_panel(tab)
        return f"{label}: {'ON' if new_val else 'OFF'}", html, btns

    if raw.startswith("cfg_stp_"):
        rest = raw[len("cfg_stp_"):]
        parts = rest.rsplit("_", 1)
        key = parts[0]
        tab = parts[1] if len(parts) == 2 and parts[1] in VALID_TABS else "guards"

        if key == "stall":
            cur = int(getattr(_bot, "stall_timeout_sec", 300))
            try:
                nxt = _STALL_STEPS[(_STALL_STEPS.index(cur) + 1) % len(_STALL_STEPS)]
            except ValueError:
                nxt = 300
            _bot.stall_timeout_sec = nxt
            save_settings_store(path=settings_path)
            html, btns = render_settings_panel(tab)
            lbl = "OFF" if nxt <= 0 else f"{nxt // 60}m"
            return f"Stall timeout: {lbl}", html, btns

        if key == "disk":
            cur = float(getattr(_bot, "disk_min_free_gb", getattr(conf, "DISK_MIN_FREE_GB", 2.0)))
            idx = 0
            for i, step in enumerate(_DISK_STEPS):
                if abs(step - cur) < 0.05:
                    idx = (i + 1) % len(_DISK_STEPS)
                    break
            else:
                idx = 2
            nxt = _DISK_STEPS[idx]
            _bot.disk_min_free_gb = nxt
            conf.DISK_MIN_FREE_GB = nxt
            save_settings_store(path=settings_path)
            html, btns = render_settings_panel(tab)
            lbl = "OFF" if nxt <= 0 else f"{nxt:g} GB"
            return f"Disk guard: {lbl}", html, btns

        if key == "targets":
            cur_t = list(getattr(conf, "UPLOAD_TARGETS", ["telegram"]) or ["telegram"])
            try:
                nxt_t = _UPLOAD_TARGET_STEPS[(_UPLOAD_TARGET_STEPS.index(cur_t) + 1) % len(_UPLOAD_TARGET_STEPS)]
            except ValueError:
                nxt_t = ["telegram"]
            conf.UPLOAD_TARGETS = list(nxt_t)
            conf.UPLOAD_MODE = "both" if set(nxt_t) == {"telegram", "turbo"} else nxt_t[0]
            save_settings_store(path=settings_path)
            html, btns = render_settings_panel(tab)
            return f"Targets: {', '.join(nxt_t)}", html, btns

    return "Unknown setting action.", None, None


async def handle_settings_callback(client, query):
    """Callback entrypoint for `cfg_*` inline buttons (owner-only)."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_owner(user_id):
        return await safe_callback_answer(query, "Owner only!", show_alert=True)

    toast, html, btns = handle_settings_callback_action(data)
    await safe_callback_answer(query, toast)
    if html is not None:
        await edit_message(
            query,
            html,
            buttons=btns if btns is not None else [],
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
