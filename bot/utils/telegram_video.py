"""Caption and player presentation for native Telegram video uploads."""

from html import escape
import math
import re

from bot.utils.frame_selection import format_chapters_token, get_excluded_chapter_ranges
from bot.utils.tg_gate import normalize_parse_mode
from bot.utils.ui_utils import utf16_len

_CAPTION_LIMIT = 1024
_MAX_CHAPTERS = 8
_MARKDOWN_DELIMITERS = re.compile(r"[*_`~|\[\]]")


def _chapters(profile, duration):
    chapters = {}
    for item in profile.get("chapters") or ():
        start = item.get("start")
        if type(start) not in (int, float) or not math.isfinite(start) or not 0 <= start < duration:
            continue
        title = " ".join(str(item.get("title") or "").split())[:56]
        chapters.setdefault(int(start), title or f"Chapter {len(chapters) + 1}")
    return sorted(chapters.items())


def _details(profile):
    width, height = profile.get("width"), profile.get("height")
    if not width or not height:
        return []
    codec = str(profile.get("vcodec") or "Video").upper()
    video = [codec, f"{width}×{height}"]
    if fps := profile.get("fps"):
        video.append(f"{fps:g} fps")
    if bits := profile.get("bit_depth"):
        video.append(f"{bits}-bit")
    lines = ["Encode details", " · ".join(video)]
    if profile.get("size_bytes"):
        lines.append(f"{profile['size_bytes'] / (1024**2):,.1f} MiB")
    if profile.get("bitrate_bps"):
        lines.append(f"{profile['bitrate_bps'] / 1_000_000:.2f} Mb/s")
    audio = profile.get("audio_tracks") or ()
    subtitles = profile.get("subtitle_tracks") or ()
    lines.append(f"Audio tracks · {len(audio)}")
    lines.append(f"Subtitle tracks · {len(subtitles)}")
    return lines


def build_video_presentation(
    caption, parse_mode, profile, duration, *, chapters=False, details=False, start_at_chapter=False,
):
    """Keep original caption formatting and add complete sections within Telegram's limit."""
    if not math.isfinite(duration) or duration <= 0:
        return {}, {}
    chapter_rows = _chapters(profile, duration) if chapters or start_at_chapter else []
    player = {}
    if start_at_chapter:
        excluded = get_excluded_chapter_ranges(profile.get("chapters") or (), duration)
        timestamp = next(
            (start for start, _ in chapter_rows
             if not any(begin <= start < end for begin, end in excluded)),
            None,
        )
        if timestamp:
            player["video_start_timestamp"] = timestamp

    mode = normalize_parse_mode(parse_mode, is_pyrogram=True)
    mode_name = getattr(mode, "name", "")
    markdown = mode_name == "MARKDOWN"
    plain = mode_name == "DISABLED"
    base = str(caption or "").rstrip()
    if plain:
        base = escape(base)
    result = base
    detail_lines = _details(profile) if details else []
    if markdown:
        detail_markup = "\n".join(
            ("**>" if index == 0 else ">") + line for index, line in enumerate(detail_lines)
        )
    elif detail_lines:
        detail_text = escape("\n".join(detail_lines))
        detail_markup = f"<blockquote expandable>{detail_text}</blockquote>"
    else:
        detail_markup = ""
    remaining = _CAPTION_LIMIT - utf16_len(base)
    if utf16_len(detail_markup) + 2 > remaining:
        detail_markup = ""

    if chapters:
        heading = "Chapters"
        if not chapter_rows and duration >= 60:
            heading = "Jump to"
            chapter_rows = [(int(duration * part / 4), f"{part * 25}%") for part in range(1, 4)]
        if len(chapter_rows) > _MAX_CHAPTERS:
            chapter_rows = [
                chapter_rows[round(index * (len(chapter_rows) - 1) / (_MAX_CHAPTERS - 1))]
                for index in range(_MAX_CHAPTERS)
            ]
        chapter_lines = [f"<b>{heading}</b>" if not markdown else f"**{heading}**"]
        for start, title in chapter_rows:
            if markdown or mode_name != "HTML" and not plain:
                title = _MARKDOWN_DELIMITERS.sub("", title)
            if not markdown:
                title = escape(title)
            line = format_chapters_token([{"start": start, "title": title}])
            if utf16_len("\n".join((*chapter_lines, line))) + 2 > remaining - utf16_len(detail_markup) - 2:
                break
            chapter_lines.append(line)
        if len(chapter_lines) > 1:
            result = "\n\n".join(filter(None, (result, "\n".join(chapter_lines))))
    if detail_markup:
        result = "\n\n".join(filter(None, (result, detail_markup)))

    enhanced = {}
    if result != base:
        enhanced["caption"] = result
        if plain:
            enhanced["parse_mode"] = normalize_parse_mode("html", is_pyrogram=True)
    return enhanced, player


def video_delivery_settings(policies):
    return {
        key: policies[key]
        for key in (
            "hd_video_cover", "video_cover_mode", "video_cover_companion_hd_photo",
            "telegram_caption_above_media", "telegram_video_chapters",
            "telegram_expandable_details", "telegram_start_at_chapter",
        )
        if key in policies
    }


async def send_grid_companion(client, chat_id, cover, spoiler, video_message):
    """The cover is already normalized to the HD photo bounds."""
    from bot.utils.tg_gate import tg_gate

    arguments = {"chat_id": chat_id, "photo": cover, "has_spoiler": spoiler}
    if message_id := getattr(video_message, "id", None):
        arguments["reply_to_message_id"] = message_id
    try:
        async with tg_gate.media_upload_slot():
            await tg_gate.execute(client.send_photo, **arguments, max_retries=1, max_wait=3)
    except Exception:
        # A confirmed video stays delivered if the companion fails.
        return
