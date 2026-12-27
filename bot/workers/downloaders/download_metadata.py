"""Implementation for download metadata."""

from . import download as facade


def _styled_ikb(text: str, data: str, style: str | None = None) -> facade.InlineKeyboardButton:
    btn = facade.ui_button(text, data=data, style=style)
    markup = facade.convert_buttons_to_pyrogram([[btn]])
    if markup and markup.inline_keyboard:
        return markup.inline_keyboard[0][0]
    return facade.InlineKeyboardButton(text=text, callback_data=data)


def _dl_info_to_html(raw: str | None) -> str:
    if not raw:
        return ""
    import re as _re

    out_lines: list[str] = []
    for line in str(raw).splitlines():
        m = _re.match(r"^\*\*([^*]+):\*\*\s*`([^`]*)`$", line.strip())
        if m:
            out_lines.append(
                f"<b>{facade.html_escape(m.group(1))}:</b> <code>{facade.html_escape(m.group(2))}</code>"
            )
            continue
        cleaned = line.strip()
        if cleaned.startswith("**") and cleaned.endswith("**") and len(cleaned) > 4:
            out_lines.append(f"<b>{facade.html_escape(cleaned[2:-2])}</b>")
        else:
            out_lines.append(facade.html_escape(line))
    return "\n".join(out_lines)


def validate_pyrogram_media(target: facade.Any) -> tuple[bool, str, str]:
    """
    Validates whether the target object is a valid argument for pyro.download_media().
    Returns: (is_valid: bool, media_type_str: str, error_reason: str)
    """
    if target is None:
        return False, "NoneType", "Target media object is None"

    if isinstance(target, str):
        if len(target.strip()) > 5:
            return True, "file_id_string", ""
        return False, "empty_str", "Target string is too short to be a valid file_id"

    # Pyrogram Message object check
    if hasattr(target, "media"):
        raw_media = getattr(target, "media", None)
        if not raw_media:
            return False, "message_no_media", "Telegram Message contains no media attachment (text or service message)"
        media_name = getattr(raw_media, "value", str(raw_media))
        media_attr = getattr(raw_media, "name", str(raw_media)).lower()
        media_obj = getattr(target, media_attr, None) or getattr(target, "video", None) or getattr(target, "document", None) or getattr(target, "audio", None)
        if media_obj is None and not any(getattr(target, x, None) for x in ("photo", "animation", "voice", "video_note")):
            return False, f"Message({media_name})", f"Message.media is {media_name} but media payload object is missing"
        return True, f"Message({media_name})", ""

    # Raw Pyrogram media object (Document, Video, Audio, Photo, etc.)
    if hasattr(target, "file_id"):
        file_id = getattr(target, "file_id", None)
        if file_id and isinstance(file_id, str):
            return True, type(target).__name__, ""
        return False, type(target).__name__, "Media object has empty or invalid file_id"

    return False, type(target).__name__, f"Unsupported target object type for Pyrogram download: {type(target).__name__}"


def telegram_media_size(target: facade.Any) -> int | None:
    """Read the exact declared Telegram media's size, or leave it unknown."""
    if target is None or isinstance(target, str):
        return None
    if hasattr(target, "media"):
        media_type = target.media
        if not media_type:
            return None
        attr = str(getattr(media_type, "name", str(media_type).rsplit(".", 1)[-1])).lower()
        if attr not in ("video", "document", "audio", "photo", "animation", "voice", "video_note", "sticker"):
            return None
        target = getattr(target, attr, None)
    elif not getattr(target, "file_id", None):
        return None
    raw = getattr(target, "file_size", None)
    if isinstance(raw, bool):
        return None
    try:
        size = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return size if size > 0 else None
