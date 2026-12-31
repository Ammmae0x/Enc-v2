"""Owner-only Telegram controls for the revision-checked pending-job editor."""

from html import escape
from itertools import islice

from aiohttp import web

from bot import queue_lock
from bot.config import _bot
from bot.utils.callback_protocol import safe_callback_answer
from bot.utils.msg_utils import edit_message, reply_message, try_delete, user_is_owner
from bot.utils.queue_utils import get_protected_qids
from bot.utils.ui_utils import ui_button

_FIELDS = {
    "preset": "Preset", "rename": "Output title", "priority": "Priority",
    "video_cover_mode": "Cover", "spoiler": "Spoiler", "delivery_chat_id": "Destination",
    "telegram_caption_above_media": "Caption placement", "caption_template": "Caption template",
}
_CHOICES = {
    "priority": {"0": "Low", "1": "Normal", "2": "High"},
    "video_cover_mode": {"smart_frame": "Smart frame", "source": "Source", "grid_4x4": "Grid", "custom": "Custom"},
    "spoiler": {"on": "On", "off": "Off"},
    "telegram_caption_above_media": {"on": "Above", "off": "Below"},
}
_KEYS = tuple(_FIELDS)


def _value(field, raw):
    if raw == "inherit":
        return "" if field in ("preset", "rename") else None
    if field == "priority":
        return int(raw)
    if field in ("spoiler", "telegram_caption_above_media"):
        if raw not in ("on", "off"):
            raise ValueError("Choose on, off, or inherit.")
        return raw == "on"
    if field == "caption_template" and raw == "standard":
        return ""
    return raw


async def _apply(job_id, revision, field, value):
    from bot.web.api import APIError, configure

    try:
        await configure({"id": job_id, "revision": revision, field: _value(field, value)})
    except web.HTTPConflict as exc:
        raise ValueError("The queue changed. Reopen /qedit.") from exc
    except web.HTTPException as exc:
        raise ValueError("The setting could not be saved.") from exc
    except APIError as exc:
        raise ValueError(exc.message) from exc


async def _list(page):
    from bot.web.api import identity

    async with queue_lock:
        protected = get_protected_qids(_bot.queue, include_slot_zero=not _bot.paused)
        offset = page * 8
        items = list(islice(((key, data) for key, data in _bot.queue.items() if key not in protected), offset, offset + 9))
        buttons = [[ui_button(str(data[0])[:54], data=f"cfg_qe_open_{identity(key)}")] for key, data in items[:8]]
    nav = []
    if page:
        nav.append(ui_button("Previous", data=f"cfg_qe_page_{page - 1}"))
    if len(items) > 8:
        nav.append(ui_button("Next", data=f"cfg_qe_page_{page + 1}"))
    if nav:
        buttons.append(nav)
    return "<b>Edit pending jobs</b>" if items else "No pending jobs on this page.", buttons


async def _job(job_id):
    from bot.web.api import pending_key

    async with queue_lock:
        revision = _bot.queue_version
        key = pending_key(job_id, revision)
        meta = dict(_bot.queue_meta.get(key) or {})
        entry = _bot.queue[key]
        name = str(entry[0])[:100]
        if len(entry[2]) > 3 and entry[2][3]:
            meta["rename"] = entry[2][3]
    text = [f"<b>{escape(name)}</b>"]
    buttons = []
    for index, field in enumerate(_KEYS):
        value = meta.get(field)
        default = "Standard caption" if field == "caption_template" and value == "" else "Inherit"
        rendered = default if value in (None, "") else str(value)[:84]
        text.append(f"{_FIELDS[field]} · <code>{escape(rendered)}</code>")
        buttons.append([ui_button(_FIELDS[field], data=f"cfg_qe_field_{job_id}_{revision}_{index}")])
    buttons.append([ui_button("Pending jobs", data="cfg_qe_page_0")])
    return "\n".join(text), buttons


async def queue_edit_cmd(event, args, client=None):
    """Open pending-job editing controls with /qedit."""
    if not user_is_owner(event.sender_id):
        return await try_delete(event)
    if not args:
        text, buttons = await _list(0)
        return await reply_message(event, text, buttons=buttons, parse_mode="html")
    parts = str(args).split(maxsplit=3)
    if len(parts) != 4 or not parts[1].isdecimal() or parts[2] not in _FIELDS:
        return await event.reply("Open /qedit and select a job to see its editing controls.")
    try:
        await _apply(parts[0], int(parts[1]), parts[2], parts[3])
        text, buttons = await _job(parts[0])
    except (ValueError, web.HTTPConflict) as exc:
        return await event.reply(str(exc))
    return await reply_message(event, text, buttons=buttons, parse_mode="html")


async def queue_edit_callback(query, data):
    try:
        action, _, payload = data.removeprefix("cfg_qe_").partition("_")
        if action == "page":
            text, buttons = await _list(int(payload))
        elif action == "open":
            text, buttons = await _job(payload)
        else:
            job_id, revision, index, *arguments = payload.split("_")
            field = _KEYS[int(index)]
            choices = _CHOICES.get(field, {})
            if action == "set":
                value = ("inherit", *choices)[int(arguments[0])]
                await _apply(job_id, int(revision), field, value)
                text, buttons = await _job(job_id)
            elif action == "field":
                buttons = [
                    [ui_button(title, data=f"cfg_qe_set_{job_id}_{revision}_{index}_{idx}")]
                    for idx, title in enumerate(("Inherit", *choices.values()))
                ]
                buttons.append([ui_button("Back", data=f"cfg_qe_open_{job_id}")])
                if choices:
                    text = f"<b>{_FIELDS[field]}</b>"
                else:
                    hint = {"preset": "PRESET_NAME", "rename": "NEW_TITLE", "delivery_chat_id": "CHAT_ID",
                            "caption_template": "TEMPLATE"}[field]
                    text = f"<b>{_FIELDS[field]}</b>\n<code>/qedit {job_id} {revision} {field} {hint}</code>"
            else:
                return await safe_callback_answer(query, "Unknown queue action.", show_alert=True)
    except (ValueError, web.HTTPConflict, IndexError) as exc:
        return await safe_callback_answer(query, str(exc) or "Reopen /qedit.", show_alert=True)
    await safe_callback_answer(query, "Pending job editor")
    await edit_message(query, text, buttons=buttons, force=True, min_interval=0.0, parse_mode="html")
