import asyncio
import os
from typing import List, Optional, Tuple

try:
    from wzgram.types import InputMediaPhoto
except ImportError:
    from pyrogram.types import InputMediaPhoto

from bot import LOGS, pyro, pyro_errors
from bot.utils.screenshot_utils import cleanup_screenshots
from bot.utils.tg_gate import tg_gate


async def upload_screenshot_gallery(
    chat_id: int,
    screenshot_items: List[Tuple[float, str]],
    reply_to_message_id: Optional[int] = None,
    title: Optional[str] = None,
    max_retries: int = 3,
    screenshot_dir: Optional[str] = None,
    has_spoiler: bool = False,
) -> Optional[List]:
    """
    Upload 10 video screenshots as a single Telegram media group (album)
    using Pyrogram / wzgram, coordinated FloodWait retries via tg_gate, and failure isolation.

    Constraints satisfied:
    - Ordered strictly from earliest timestamp to latest timestamp.
    - Exactly one unified caption on the first item: \"📸 Screenshots — {title}\".
    - Uses existing tg_gate rate-limiting and FloodWait coordination.
    - Retries only the media group upload on FloodWait (never restarts video encode/upload).
    - Cleans up explicitly owned screenshot resources reliably in finally block without guessing directories.
    - Failure of album upload does not fail the parent video job.
    """
    if not screenshot_items:
        LOGS.warning("[gallery] No screenshot items provided for album upload")
        if screenshot_dir:
            cleanup_screenshots([], owned_dir=screenshot_dir)
        return None

    # Guarantee deterministic chronological ordering
    sorted_items = sorted(screenshot_items, key=lambda x: x[0])

    # Construct media group
    clean_title = (title or "Video Release").replace("`", "")
    media_group = []
    for idx, (ts, img_path) in enumerate(sorted_items):
        if not img_path or not os.path.exists(img_path) or os.path.getsize(img_path) == 0:
            continue
        # Caption only on the first photo to present a single clean album caption
        caption = f"📸 Screenshots — `{clean_title}`" if idx == 0 else None
        if has_spoiler:
            try:
                media_group.append(InputMediaPhoto(media=img_path, caption=caption, has_spoiler=True))
            except TypeError:
                media_group.append(InputMediaPhoto(media=img_path, caption=caption))
        else:
            media_group.append(InputMediaPhoto(media=img_path, caption=caption))

    if not media_group:
        LOGS.warning("[gallery] Media group is empty after validation")
        cleanup_screenshots(sorted_items, owned_dir=screenshot_dir)
        return None

    try:
        try:
            LOGS.info(
                f"[gallery] Uploading screenshot album ({len(media_group)} items) to chat {chat_id}"
            )
            album_messages = await tg_gate.execute_media_group(
                pyro.send_media_group,
                chat_id,
                media=media_group,
                reply_to_message_id=reply_to_message_id,
                max_retries=max_retries,
            )
            LOGS.info(f"[gallery] Screenshot album successfully sent to {chat_id}")
            return album_messages

        except asyncio.CancelledError:
            LOGS.info("[gallery] Screenshot album upload cancelled")
            raise

        except pyro_errors.BadRequest as e:
            LOGS.error(f"[gallery] Telegram BadRequest rejecting album: {e}")
            return None

        except Exception as exc:
            LOGS.error(f"[gallery] Exception during album upload: {exc}")
            return None

    finally:
        cleanup_screenshots(sorted_items, owned_dir=screenshot_dir)
