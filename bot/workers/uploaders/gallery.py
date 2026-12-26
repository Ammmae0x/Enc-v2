from bot.utils.file_io import await_worker_completion, file_io
import asyncio
import os
import stat

try:
    from wzgram.types import InputMediaDocument, InputMediaPhoto
    from wzgram.types import ReplyParameters as _ReplyParameters
except ImportError:
    from pyrogram.types import InputMediaDocument, InputMediaPhoto
    try:
        from pyrogram.types import ReplyParameters as _ReplyParameters
    except ImportError:
        _ReplyParameters = None

from bot import LOGS, pyro, pyro_errors
from bot.utils.bot_utils import sync_to_async
from bot.utils.os_utils import get_hd_photo_mode, prepare_hd_photo
from bot.utils.screenshot_utils import cleanup_screenshots
from bot.utils.tg_gate import tg_gate
from bot.utils.ui_utils import clamp_telegram_caption, nsfw_delivery_caption


async def upload_screenshot_gallery(
    chat_id: int,
    screenshot_items: list[tuple[float, str]],
    reply_to_message_id: int | None = None,
    title: str | None = None,
    max_retries: int = 3,
    screenshot_dir: str | None = None,
    has_spoiler: bool = False,
    content_category: str | None = None,
) -> list | None:
    """
    Upload screenshots with coordinated FloodWait retries and failure isolation.

    Send a single surviving image as a message; use a media group for an album.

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

    try:
        # Construct media group
        photo_mode = get_hd_photo_mode()
        clean_title = (title or "Video Release").replace("`", "")
        first_caption = nsfw_delivery_caption(
            clamp_telegram_caption(f"📸 Screenshots — `{clean_title}`", 1024), content_category
        )
        media_group = []
        for _, img_path in sorted_items:
            if not img_path:
                continue
            try:
                info = await file_io(os.stat, img_path)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                continue
            # Caption only on the first valid item to present a single clean album caption
            caption = first_caption if not media_group else None
            if photo_mode == "document":
                media_group.append(InputMediaDocument(media=img_path, caption=caption))
                continue
            prepared_path = img_path
            try:
                norm = await await_worker_completion(
                    sync_to_async(prepare_hd_photo, img_path, img_path, mode=photo_mode)
                )
                if norm and await file_io(os.path.exists, norm):
                    prepared_path = norm
            except Exception:
                prepared_path = img_path
            if has_spoiler:
                try:
                    media_group.append(InputMediaPhoto(media=prepared_path, caption=caption, has_spoiler=True))
                except TypeError:
                    media_group.append(InputMediaPhoto(media=prepared_path, caption=caption))
            else:
                media_group.append(InputMediaPhoto(media=prepared_path, caption=caption))

        if not media_group:
            LOGS.warning("[gallery] Media group is empty after validation")
            return None

        reply_kw = {}
        if isinstance(reply_to_message_id, int) and 0 < reply_to_message_id < 2_147_483_647:
            if _ReplyParameters is not None:
                reply_kw["reply_parameters"] = _ReplyParameters(message_id=reply_to_message_id)
            else:
                reply_kw["reply_to_message_id"] = reply_to_message_id

        async def send_gallery(reply):
            if len(media_group) == 1:
                item = media_group[0]
                if photo_mode == "document":
                    method, file_arg = pyro.send_document, {"document": item.media}
                else:
                    method, file_arg = pyro.send_photo, {"photo": item.media}
                    if getattr(item, "has_spoiler", False):
                        file_arg["has_spoiler"] = True
                sent = await tg_gate.execute_media_group(
                    method, chat_id, caption=item.caption, max_retries=max_retries,
                    **file_arg, **reply,
                )
                return [sent] if sent else None
            return await tg_gate.execute_media_group(
                pyro.send_media_group, chat_id, media=media_group,
                max_retries=max_retries, **reply,
            )

        try:
            LOGS.info(f"[gallery] Uploading {len(media_group)} screenshot(s) to chat {chat_id}")
            try:
                album_messages = await send_gallery(reply_kw)
            except pyro_errors.BadRequest as br:
                br_up = str(br or "").upper()
                if reply_kw and ("MESSAGE_ID_INVALID" in br_up or "REPLY_MESSAGE_NOT_FOUND" in br_up):
                    LOGS.warning(f"[gallery] Reply parent invalid ({br}); retrying unquoted.")
                    album_messages = await send_gallery({})
                else:
                    raise
            if album_messages:
                LOGS.info(f"[gallery] Screenshot gallery successfully sent to {chat_id}")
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


async def copy_gallery_to_log(gallery_res, log_channel, source_chat_id=None) -> bool:
    """Copy a sent gallery album to log_channel using a single copy_media_group RPC when possible."""
    if not gallery_res or not log_channel:
        return False

    if len(gallery_res) > 1 and hasattr(pyro, "copy_media_group"):
        first_msg = gallery_res[0]
        first_id = getattr(first_msg, "id", None)
        from_cid = getattr(getattr(first_msg, "chat", None), "id", None) or source_chat_id
        if (
            isinstance(first_id, int)
            and not isinstance(first_id, bool)
            and isinstance(from_cid, int)
            and not isinstance(from_cid, bool)
        ):
            try:
                await tg_gate.execute(
                    pyro.copy_media_group,
                    log_channel,
                    from_chat_id=from_cid,
                    message_id=first_id,
                    priority=tg_gate.PRIORITY_NORMAL,
                    max_retries=2,
                )
                return True
            except Exception as exc:
                LOGS.debug(f"[gallery] copy_media_group fallback to single copies: {exc}")

    copied_any = False
    for g_msg in gallery_res:
        if hasattr(g_msg, "copy"):
            try:
                await tg_gate.execute(
                    g_msg.copy,
                    log_channel,
                    priority=tg_gate.PRIORITY_NORMAL,
                    max_retries=2,
                )
                copied_any = True
            except Exception:
                pass
    return copied_any
