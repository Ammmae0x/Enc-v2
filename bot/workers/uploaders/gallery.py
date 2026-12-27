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


_NON_RECOVERABLE_BAD_REQUEST_TOKENS = (
    "CHAT_WRITE_FORBIDDEN",
    "CHAT_SEND_PHOTOS_FORBIDDEN",
    "CHAT_SEND_MEDIA_FORBIDDEN",
    "CHANNEL_INVALID",
    "CHANNEL_PRIVATE",
    "PEER_ID_INVALID",
    "USER_IS_BLOCKED",
    "CHAT_RESTRICTED",
    "INPUT_USER_DEACTIVATED",
)


def _is_non_recoverable_bad_request(exc: BaseException) -> bool:
    upper = str(exc or "").upper()
    return any(tok in upper for tok in _NON_RECOVERABLE_BAD_REQUEST_TOKENS)


def _build_media_item(
    img_path: str,
    caption: str | None,
    *,
    photo_mode: str,
    has_spoiler: bool,
):
    if photo_mode == "document":
        return InputMediaDocument(media=img_path, caption=caption)
    if has_spoiler:
        try:
            return InputMediaPhoto(media=img_path, caption=caption, has_spoiler=True)
        except TypeError:
            return InputMediaPhoto(media=img_path, caption=caption)
    return InputMediaPhoto(media=img_path, caption=caption)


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
    If Telegram rejects a multi-photo album with a recoverable BadRequest,
    perform bounded re-normalization and batch splitting so one bad image never
    wipes out the entire gallery.

    Constraints satisfied:
    - Ordered strictly from earliest timestamp to latest timestamp.
    - Exactly one unified caption on the first item: "📸 Screenshots — {title}".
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
        photo_mode = get_hd_photo_mode()
        clean_title = (title or "Video Release").replace("`", "")
        first_caption = nsfw_delivery_caption(
            clamp_telegram_caption(f"📸 Screenshots — `{clean_title}`", 1024), content_category
        )
        valid_paths: list[str] = []
        for _, img_path in sorted_items:
            if not img_path:
                continue
            try:
                info = await file_io(os.stat, img_path)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                continue
            if photo_mode == "document":
                valid_paths.append(img_path)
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
            valid_paths.append(prepared_path)

        if not valid_paths:
            LOGS.warning("[gallery] Media group is empty after validation")
            return None

        active_reply: dict = {}
        if isinstance(reply_to_message_id, int) and 0 < reply_to_message_id < 2_147_483_647:
            if _ReplyParameters is not None:
                active_reply["reply_parameters"] = _ReplyParameters(message_id=reply_to_message_id)
            else:
                active_reply["reply_to_message_id"] = reply_to_message_id

        async def _send_batch(batch_paths: list[str], reply: dict, *, include_caption: bool) -> list | None:
            batch_media = [
                _build_media_item(
                    p,
                    first_caption if (include_caption and idx == 0) else None,
                    photo_mode=photo_mode,
                    has_spoiler=has_spoiler,
                )
                for idx, p in enumerate(batch_paths)
            ]
            if len(batch_media) == 1:
                item = batch_media[0]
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
                pyro.send_media_group, chat_id, media=batch_media,
                max_retries=max_retries, **reply,
            )

        async def _send_with_reply_fallback(batch_paths: list[str], *, include_caption: bool) -> list | None:
            nonlocal active_reply
            try:
                return await _send_batch(batch_paths, active_reply, include_caption=include_caption)
            except pyro_errors.BadRequest as br:
                br_up = str(br or "").upper()
                if active_reply and ("MESSAGE_ID_INVALID" in br_up or "REPLY_MESSAGE_NOT_FOUND" in br_up):
                    LOGS.warning(f"[gallery] Reply parent invalid ({br}); retrying unquoted.")
                    active_reply = {}
                    return await _send_batch(batch_paths, {}, include_caption=include_caption)
                raise

        async def _revalidate_conservative(paths: list[str]) -> tuple[list[str], int]:
            """Re-normalize images with conservative Telegram JPEG limits; preserve #711 drain guarantees."""
            ok_paths: list[str] = []
            dropped = 0
            for p in paths:
                try:
                    norm = await await_worker_completion(
                        sync_to_async(prepare_hd_photo, p, p, mode="off")
                    )
                    if norm and await file_io(os.path.exists, norm):
                        ok_paths.append(norm)
                    else:
                        dropped += 1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    dropped += 1
            return ok_paths, dropped

        sent_messages: list = []
        try:
            LOGS.info(f"[gallery] Uploading {len(valid_paths)} screenshot(s) to chat {chat_id}")
            try:
                album_messages = await _send_with_reply_fallback(valid_paths, include_caption=True)
                if album_messages:
                    LOGS.info(f"[gallery] Screenshot gallery successfully sent to {chat_id}")
                return album_messages
            except pyro_errors.BadRequest as initial_br:
                if _is_non_recoverable_bad_request(initial_br):
                    LOGS.error(f"[gallery] Telegram BadRequest rejecting album (non-recoverable): {initial_br}")
                    return None

                if len(valid_paths) == 1:
                    if photo_mode == "hd":
                        ok_single, _ = await _revalidate_conservative(valid_paths)
                        if ok_single:
                            LOGS.warning(
                                "[gallery] Single photo BadRequest (%s); retrying with conservative JPEG normalization",
                                initial_br,
                            )
                            try:
                                recovered = await _send_with_reply_fallback(ok_single, include_caption=True)
                                if recovered:
                                    LOGS.info(f"[gallery] Recovered single screenshot delivery to {chat_id}")
                                return recovered
                            except pyro_errors.BadRequest as retry_br:
                                LOGS.error(f"[gallery] Telegram BadRequest rejecting single photo after retry: {retry_br}")
                                return None
                    LOGS.error(f"[gallery] Telegram BadRequest rejecting album: {initial_br}")
                    return None

                # Multi-item BadRequest recovery:
                # 1) Try conservative JPEG re-validation/normalization first (drops corrupted images cleanly).
                working_paths = list(valid_paths)
                if photo_mode != "document":
                    revalidated_ok, dropped_cnt = await _revalidate_conservative(valid_paths)
                    if revalidated_ok and (dropped_cnt > 0 or photo_mode == "hd"):
                        LOGS.warning(
                            "[gallery] BadRequest on %d-photo album (%s); retrying %d re-normalized photo(s) (dropped %d invalid)",
                            len(valid_paths),
                            initial_br,
                            len(revalidated_ok),
                            dropped_cnt,
                        )
                        try:
                            recovered = await _send_with_reply_fallback(revalidated_ok, include_caption=True)
                            if recovered:
                                LOGS.info(
                                    "[gallery] Recovered %d/%d screenshot(s) to %s after re-normalization",
                                    len(recovered),
                                    len(valid_paths),
                                    chat_id,
                                )
                            return recovered
                        except pyro_errors.BadRequest as norm_br:
                            if _is_non_recoverable_bad_request(norm_br):
                                LOGS.error(f"[gallery] Non-recoverable BadRequest after re-normalization: {norm_br}")
                                return None
                            working_paths = revalidated_ok

                # 2) Bounded binary-split batch isolation so one offending image never wipes out the gallery.
                if len(working_paths) <= 1:
                    LOGS.error(f"[gallery] Telegram BadRequest rejecting album: {initial_br}")
                    return None

                LOGS.warning(
                    "[gallery] Splitting %d-photo album after BadRequest (%s) to isolate offending photo(s)",
                    len(working_paths),
                    initial_br,
                )
                caption_sent = False
                recovery_calls = 0
                recovery_failures = 0
                max_recovery_calls = 10
                max_recovery_failures = 6
                skipped_count = 0

                async def _deliver_isolated(batch: list[str]) -> None:
                    nonlocal caption_sent, recovery_calls, recovery_failures, skipped_count
                    if not batch or recovery_calls >= max_recovery_calls or recovery_failures >= max_recovery_failures:
                        return
                    recovery_calls += 1
                    try:
                        res = await _send_with_reply_fallback(batch, include_caption=not caption_sent)
                        if res:
                            sent_messages.extend(res)
                            caption_sent = True
                        return
                    except asyncio.CancelledError:
                        raise
                    except pyro_errors.BadRequest as sub_br:
                        if _is_non_recoverable_bad_request(sub_br):
                            recovery_failures = max_recovery_failures
                            return
                        recovery_failures += 1
                        if len(batch) == 1:
                            skipped_count += 1
                            LOGS.warning("[gallery] Skipping offending screenshot after BadRequest: %s", sub_br)
                            return
                        mid = len(batch) // 2
                        await _deliver_isolated(batch[:mid])
                        await _deliver_isolated(batch[mid:])

                mid = len(working_paths) // 2
                await _deliver_isolated(working_paths[:mid])
                await _deliver_isolated(working_paths[mid:])

                if sent_messages:
                    LOGS.info(
                        "[gallery] Partial gallery recovery delivered %d/%d screenshot(s) to %s (skipped=%d)",
                        len(sent_messages),
                        len(valid_paths),
                        chat_id,
                        skipped_count,
                    )
                    return sent_messages

                LOGS.error(f"[gallery] Telegram BadRequest rejecting album after bounded recovery: {initial_br}")
                return None

        except asyncio.CancelledError:
            LOGS.info("[gallery] Screenshot album upload cancelled")
            raise

        except Exception as exc:
            LOGS.error(f"[gallery] Exception during album upload: {exc}")
            return sent_messages or None

    finally:
        cleanup_screenshots(sorted_items, owned_dir=screenshot_dir)


async def copy_gallery_to_log(gallery_res, log_channel, source_chat_id=None) -> bool:
    """Copy a sent gallery album (or recovered chunks) to log_channel using copy_media_group when possible."""
    if not gallery_res or not log_channel:
        return False

    if len(gallery_res) > 1 and hasattr(pyro, "copy_media_group"):
        # Partition into distinct media groups when split recovery delivered multiple chunks;
        # preserve single copy_media_group call when all items share one group (or mock default).
        groups: list[list] = []
        seen_gid: dict[object, list] = {}
        has_explicit_gids = any(
            isinstance(getattr(m, "media_group_id", None), (str, int)) for m in gallery_res
        )
        if has_explicit_gids:
            for msg in gallery_res:
                gid = getattr(msg, "media_group_id", None)
                if isinstance(gid, (str, int)):
                    bucket = seen_gid.get(gid)
                    if bucket is None:
                        bucket = []
                        seen_gid[gid] = bucket
                        groups.append(bucket)
                    bucket.append(msg)
                else:
                    groups.append([msg])
        else:
            groups = [list(gallery_res)]

        copied_any = False
        all_groups_ok = True
        for group in groups:
            if len(group) > 1:
                first_msg = group[0]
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
                        copied_any = True
                        continue
                    except Exception as exc:
                        LOGS.debug(f"[gallery] copy_media_group fallback to single copies: {exc}")
                all_groups_ok = False
            else:
                g_msg = group[0]
                if hasattr(g_msg, "copy"):
                    try:
                        await tg_gate.execute(
                            g_msg.copy,
                            log_channel,
                            priority=tg_gate.PRIORITY_NORMAL,
                            max_retries=2,
                        )
                        copied_any = True
                        continue
                    except Exception:
                        pass
                all_groups_ok = False
        if copied_any and all_groups_ok:
            return True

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
