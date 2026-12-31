from bot.utils import transfer_watchdog
from bot.utils.file_io import file_io
import inspect
import json
import os
import uuid

import aiofiles
import aiofiles.os

from bot import LOGS, asyncio, errors, pyro, pyro_errors, tele, thumb, time  # noqa: F401
from bot.config import _bot, conf
from bot.utils.bot_utils import code, decode, hbs, time_formatter
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    convert_buttons_to_pyrogram,
    edit_message,
    edit_progress_message,
)
from bot.utils.os_utils import (
    file_exists,
    get_video_metadata,
    pop_last_thumbnail_timestamp,
    prepare_hd_video_cover,
    prepare_thumbnail,
    s_remove,
)
from bot.utils.tg_gate import FLOOD_WAIT_EXCEPTIONS, normalize_parse_mode, tg_gate
from bot.utils.time_utils import format_eta_value
from bot.utils.ui_utils import clamp_telegram_caption, render_transfer_card, ui_button
from bot.web.progress import TransferSlot, finish_transfer, transfer

try:
    from wzgram.types import ReplyParameters as _ReplyParameters
except ImportError:
    try:
        from pyrogram.types import ReplyParameters as _ReplyParameters
    except ImportError:
        _ReplyParameters = None


def _is_reply_id_invalid_error(exc: Exception) -> bool:
    s = str(exc or "").upper()
    return (
        "MESSAGE_ID_INVALID" in s
        or "REPLY_MESSAGE_NOT_FOUND" in s
        or "REPLY_TO_MESSAGE_ID_INVALID" in s
    )


def _is_video_cover_error(exc: Exception) -> bool:
    s = str(exc or "").upper()
    return any(
        tok in s
        for tok in (
            "VIDEO_COVER",
            "COVER",
            "PHOTO_INVALID",
            "PHOTO_EXT_INVALID",
            "PHOTO_CROP",
            "IMAGE_PROCESS_FAILED",
        )
    )


def _callable_accepts_keyword(fn, key) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    return key in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


async def _call_send_video(fn, *, video_cover_path=None, presentation=None, player=None, **kwargs):
    optional = {**(player or {})}
    if video_cover_path:
        optional["video_cover"] = video_cover_path
    optional = {key: value for key, value in optional.items() if _callable_accepts_keyword(fn, key)}
    enhanced = presentation or {}
    if "parse_mode" in enhanced and not _callable_accepts_keyword(fn, "parse_mode"):
        enhanced = {}
    while True:
        try:
            return await fn(**(kwargs | optional | enhanced))
        except TypeError as exc:
            if "unexpected keyword" not in str(exc):
                raise
            rejected = next((key for key in optional if f"'{key}'" in str(exc)), None)
            if rejected is not None:
                del optional[rejected]
            elif enhanced and "'parse_mode'" in str(exc) and "parse_mode" not in kwargs:
                enhanced = {}
            else:
                raise
        except pyro_errors.BadRequest as exc:
            code = str(exc).upper()
            if "video_cover" in optional and _is_video_cover_error(exc):
                del optional["video_cover"]
            elif "video_start_timestamp" in optional and any(
                token in code for token in ("VIDEO_TIMESTAMP", "START_TIMESTAMP")
            ):
                del optional["video_start_timestamp"]
            elif "show_caption_above_media" in optional and any(
                token in code for token in ("CAPTION_ABOVE_MEDIA", "INVERT_MEDIA")
            ):
                del optional["show_caption_above_media"]
            elif enhanced and any(
                token in code for token in ("ENTITY_", "ENTITIES_", "CAPTION_TOO_LONG", "BLOCKQUOTE")
            ):
                enhanced = {}
            elif (optional or enhanced) and "MEDIA_INVALID" in code:
                optional.clear()
                enhanced = {}
            else:
                raise


async def _resolve_upload_thumb(filepath: str, thum, temp_thumb: str, *, duration: float = 0):
    """Respect custom thumb.jpg or per-job thumb override; else try smart auto-thumbnail with fallback."""
    from bot.utils import intel_settings

    custom_thumb = None
    if thum and await file_io(file_exists, thum):
        try:
            is_distinct = os.path.abspath(str(thum)) != os.path.abspath(str(temp_thumb))
        except OSError:
            is_distinct = str(thum) != str(temp_thumb)
        if is_distinct:
            if os.path.basename(str(thum)) == "thumb.jpg":
                try:
                    from bot.utils.local_db_utils import is_local_thumb_deleted

                    if not await asyncio.to_thread(is_local_thumb_deleted):
                        custom_thumb = thum
                except Exception:
                    custom_thumb = thum
            else:
                custom_thumb = thum

    if bool(getattr(_bot, "smart_thumb", getattr(conf, "SMART_THUMB", False))):
        try:
            from bot.utils.local_db_utils import is_local_thumb_deleted

            if await file_io(file_exists, "thumb.jpg") and not await asyncio.to_thread(is_local_thumb_deleted):
                return "thumb.jpg"
        except Exception:
            pass

    if custom_thumb:
        return custom_thumb

    if bool(intel_settings.get_runtime_flag("smart_auto_thumb_enabled", True)):
        try:
            from bot.utils.frame_selection import select_smart_thumbnail

            picked = await select_smart_thumbnail(filepath, temp_thumb, duration=float(duration or 0.0))
            if picked:
                return picked
        except Exception as exc:  # noqa: BLE001
            LOGS.debug("[smart_auto_thumb] Falling back to legacy thumbnailer: %s", exc)

    final_thumb = (
        await prepare_thumbnail(filepath, duration=duration, output=temp_thumb)
        if duration and float(duration) > 0
        else await prepare_thumbnail(filepath, output=temp_thumb)
    )
    if not final_thumb and thum and await file_io(file_exists, thum):
        return thum
    return final_thumb


def _extract_reply_params(reply_obj):
    reply_mid = (
        getattr(reply_obj, "id", None)
        if (reply_obj is not None and not hasattr(reply_obj, "query_id") and hasattr(reply_obj, "chat"))
        else None
    )
    if isinstance(reply_mid, int) and 0 < reply_mid < 2_147_483_647:
        if _ReplyParameters is not None:
            return {"reply_parameters": _ReplyParameters(message_id=reply_mid)}
        return {"reply_to_message_id": reply_mid}
    return {}


class Uploader:
    def __init__(self, sender=123456, _id=None):
        self.sender = int(sender)
        self.callback_data = "cancel_upload"
        self.is_cancelled = False
        self.id = _id
        self.canceller = None
        self.force_up_as_files = False
        self.time = None
        self._last_progress_edit = 0.0
        self._progress_editing = False
        self.upload_error = None
        self.upload_retryable = True
        self.receipt_unconfirmed = False
        self.unfin_str = conf.UN_FINISHED_PROGRESS_STR
        self.part_label = None
        self.content_category: str | None = None
        self.dashboard_progress = TransferSlot()

    def __str__(self):
        return "#wip"

    async def start(
        self,
        from_user_id,
        filepath,
        reply,
        thum,
        caption,
        message,
        attempt=1,
        force_video: bool = False,
        has_spoiler: bool | None = None,
        part_label: str | None = None,
        parse_mode=None,
        video_cover_override: str | None = None,
        video_settings: dict | None = None,
    ):
        if self.dashboard_progress.closed:
            self.dashboard_progress = TransferSlot()
        dashboard_slot = self.dashboard_progress
        try:
            self.upload_error = None
            self.upload_retryable = True
            self.receipt_unconfirmed = False
            eff_part_label = part_label or self.part_label
            caption = clamp_telegram_caption(caption, 1024, parse_mode=parse_mode)
            parse_kw = (
                {"parse_mode": normalize_parse_mode(parse_mode, is_pyrogram=True)}
                if parse_mode is not None
                else {}
            )
            if not thum or not (thum and await file_io(file_exists, thum)):
                if not await file_io(file_exists, thumb):
                    thum = None
                else:
                    thum = thumb
            code(self, index=self.id)
            fm = [
                f"From folder: {os.path.split(filepath)[0]}",
                f"File: {os.path.split(filepath)[1]}",
            ]
            spoiler_flag = (
                bool(has_spoiler)
                if has_spoiler is not None
                else bool(getattr(_bot, "spoiler_mode", getattr(conf, "UVS", False)))
            )
            if (conf.UAV or force_video or spoiler_flag) and not self.force_up_as_files:
                s = await self.upload_video(
                    caption,
                    filepath,
                    fm,
                    from_user_id,
                    message,
                    reply,
                    thum,
                    attempt=attempt,
                    has_spoiler=spoiler_flag,
                    part_label=eff_part_label,
                    parse_mode=parse_mode,
                    video_cover_override=video_cover_override,
                    **({"video_settings": video_settings} if video_settings else {}),
                )
                return s

            max_retries = getattr(self, "max_retries", 3) or 3
            curr_attempt = attempt
            temp_thumb = f"thumb_{uuid.uuid4().hex[:8]}.jpg"
            from bot.utils.queue_utils import protect_temp_path
            release_temp = protect_temp_path(temp_thumb)
            upload_header = f"🔺 Uploading {eff_part_label}…" if eff_part_label else "🔺Uploading🔺"
            ud_title = (
                f"**{conf.CAP_DECO} Uploading {eff_part_label}…**"
                if eff_part_label
                else f"**{conf.CAP_DECO} Uploading…**"
            )
            unquoted = False
            reply_kw = _extract_reply_params(reply)
            try:
                final_thumb = await _resolve_upload_thumb(filepath, thum, temp_thumb)
                while curr_attempt <= max_retries:
                    try:
                        if reply:
                            try:
                                await edit_message(
                                    reply,
                                    upload_header,
                                    priority=tg_gate.PRIORITY_LOW,
                                    max_wait=0.0,
                                    raise_on_flood=False,
                                )
                            except Exception:
                                pass
                        self.time = u_start = time.time()
                        async with tg_gate.media_upload_slot(), transfer_watchdog.watch(uploading=True):
                            if not unquoted and message is not None and hasattr(message, "reply_document"):
                                s = await message.reply_document(
                                    document=filepath,
                                    thumb=final_thumb,
                                    caption=caption,
                                    progress=self.progress_for_pyrogram,
                                    progress_args=(
                                        pyro,
                                        ud_title,
                                        reply,
                                        u_start,
                                        fm,
                                        dashboard_slot,
                                    ),
                                    **parse_kw,
                                )
                            else:
                                s = await pyro.send_document(
                                    chat_id=from_user_id,
                                    document=filepath,
                                    thumb=final_thumb,
                                    caption=caption,
                                    progress=self.progress_for_pyrogram,
                                    progress_args=(
                                        pyro,
                                        ud_title,
                                        reply,
                                        u_start,
                                        fm,
                                        dashboard_slot,
                                    ),
                                    **reply_kw,
                                    **parse_kw,
                                )
                        decode(self.id, pop=True)
                        try:
                            _fsize = await file_io(os.path.getsize, filepath) if await file_io(os.path.isfile, filepath) else 0
                            tg_gate.media_gate.log_upload_complete(
                                os.path.basename(str(filepath)), _fsize, time.time() - u_start
                            )
                        except Exception:
                            pass
                        return s
                    except pyro_errors.BadRequest as exc:
                        if not unquoted and _is_reply_id_invalid_error(exc):
                            LOGS.warning("[uploader] Reply parent invalid. Sending document without a reply.")
                            unquoted = True
                            reply_kw = {}
                            continue
                        self.upload_retryable = not isinstance(exc, pyro_errors.BadRequest)
                        self.upload_error = (
                            f"Telegram BadRequest: {exc}"
                            if isinstance(exc, pyro_errors.BadRequest)
                            else (str(exc) or type(exc).__name__)
                        )
                        LOGS.error(f"[uploader] Telegram upload rejected with BadRequest: {exc}")
                        decode(self.id, pop=True)
                        return None

                    except transfer_watchdog.MissingReceipt:
                        self.receipt_unconfirmed = True
                        self.upload_error = "Telegram upload receipt unavailable"
                        self.upload_retryable = False
                        return None
                    except transfer_watchdog.TransferStalled:
                        if curr_attempt < max_retries and not self.is_cancelled:
                            curr_attempt += 1
                            continue
                        self.upload_error = "Telegram upload stalled"
                        self.upload_retryable = True
                        return None
                    except FLOOD_WAIT_EXCEPTIONS as e:
                        if self.is_cancelled:
                            self.upload_error = "Upload was cancelled"
                            self.upload_retryable = False
                            decode(self.id, pop=True)
                            return None
                        wait_val = getattr(e, "value", None)
                        if wait_val is None:
                            wait_val = getattr(e, "seconds", 0)
                        wait_val = float(wait_val)
                        await tg_gate.record_flood_wait(wait_val, method="reply_document")
                        if wait_val > 60.0:
                            self.upload_error = f"FloodWait exceeded threshold ({wait_val:.0f}s): {e}"
                            decode(self.id, pop=True)
                            return None
                        if curr_attempt < max_retries:
                            sleep_time = wait_val + 1
                            await asyncio.sleep(sleep_time)
                            if self.is_cancelled:
                                self.upload_error = "Upload was cancelled"
                                self.upload_retryable = False
                                decode(self.id, pop=True)
                                return None
                            curr_attempt += 1
                            continue
                        self.upload_error = f"FloodWait exceeded max retries: {e}"
                        decode(self.id, pop=True)
                        return None

                    except Exception as exc:
                        self.upload_error = str(exc) or type(exc).__name__
                        decode(self.id, pop=True)
                        await logger(exc)
                        return None
                return None
            finally:
                release_temp()
                await file_io(s_remove, temp_thumb)
        except asyncio.CancelledError:
            self.upload_error = "Upload was cancelled"
            self.is_cancelled = True
            self.upload_retryable = False
            raise
        except Exception as exc:
            self.upload_error = str(exc) or type(exc).__name__
            await logger(exc)
            return None
        finally:
            finish_transfer("upload", dashboard_slot,
                            keep_complete=not self.is_cancelled and not self.upload_error)
            decode(self.id, pop=True)

    async def upload_video(
        self,
        caption,
        filepath,
        fm,
        from_user_id,
        message,
        reply,
        thum,
        attempt=1,
        has_spoiler: bool | None = None,
        part_label: str | None = None,
        parse_mode=None,
        video_cover_override: str | None = None,
        video_settings: dict | None = None,
    ):
        if self.dashboard_progress.closed:
            self.dashboard_progress = TransferSlot()
        dashboard_slot = self.dashboard_progress
        self.receipt_unconfirmed = False
        unquoted = False
        reply_kw = _extract_reply_params(reply)
        eff_part_label = part_label or self.part_label
        caption = clamp_telegram_caption(caption, 1024, parse_mode=parse_mode)
        parse_kw = (
            {"parse_mode": normalize_parse_mode(parse_mode, is_pyrogram=True)}
            if parse_mode is not None
            else {}
        )
        spoiler_flag = (
            bool(has_spoiler)
            if has_spoiler is not None
            else bool(getattr(_bot, "spoiler_mode", getattr(conf, "UVS", False)))
        )
        max_retries = getattr(self, "max_retries", 3) or 3
        curr_attempt = attempt
        temp_thumb = f"thumb_{uuid.uuid4().hex[:8]}.jpg"
        from bot.utils.queue_utils import protect_temp_path
        temp_cover = f"cover_{uuid.uuid4().hex[:8]}.jpg"
        release_temp = protect_temp_path(temp_thumb, temp_cover)
        upload_header = f"🔺 Uploading {eff_part_label}…" if eff_part_label else "🔺Uploading🔺"
        ud_title = (
            f"**{conf.CAP_DECO} Uploading {eff_part_label}…**"
            if eff_part_label
            else f"**{conf.CAP_DECO} Uploading…**"
        )
        hd_cover = None
        try:
            from bot.utils.intel_settings import get_runtime_flag
            from bot.utils.telegram_video import build_video_presentation

            def video_setting(key):
                if video_settings is not None and key in video_settings:
                    return video_settings[key]
                return get_runtime_flag(key)

            dur, width, height = await get_video_metadata(filepath)
            final_thumb = await _resolve_upload_thumb(filepath, thum, temp_thumb, duration=dur)
            thumb_ts = pop_last_thumbnail_timestamp(temp_thumb)
            if video_setting("hd_video_cover"):
                try:
                    if video_cover_override and await file_io(file_exists, video_cover_override):
                        hd_cover = video_cover_override
                    elif video_setting("video_cover_mode") == "custom":
                        from bot.utils.local_db_utils import is_local_thumb_deleted
                        from bot.utils.video_covers import prepare_custom_video_cover

                        if await file_io(file_exists, thumb) and not await file_io(is_local_thumb_deleted):
                            hd_cover = await prepare_custom_video_cover(thumb, temp_cover)
                    if not hd_cover:
                        hd_cover = await prepare_hd_video_cover(
                            filepath,
                            thum=thumb if final_thumb == thumb else None,
                            output=temp_cover,
                            duration=dur,
                            timestamp=thumb_ts,
                        )
                except Exception:
                    LOGS.debug("[uploader] HD video cover preparation failed")
            features = {
                "chapters": video_setting("telegram_video_chapters"),
                "details": video_setting("telegram_expandable_details"),
                "start_at_chapter": video_setting("telegram_start_at_chapter"),
            }
            presentation, player = {}, {}
            if any(features.values()):
                try:
                    from bot.utils.media_profile import probe_media_profile

                    profile = await probe_media_profile(filepath)
                    presentation, player = build_video_presentation(
                        caption, parse_kw.get("parse_mode", getattr(pyro, "parse_mode", None)),
                        profile, float(dur), **features,
                    )
                except Exception:
                    LOGS.debug("[uploader] Video caption enhancements unavailable")
            if video_setting("telegram_caption_above_media"):
                player["show_caption_above_media"] = True
            while curr_attempt <= max_retries:
                try:
                    if reply:
                        try:
                            await edit_message(
                                reply,
                                upload_header,
                                priority=tg_gate.PRIORITY_LOW,
                                max_wait=0.0,
                                raise_on_flood=False,
                            )
                        except Exception:
                            pass
                    self.time = u_start = time.time()
                    async with tg_gate.media_upload_slot(), transfer_watchdog.watch(uploading=True):
                        if not unquoted and message is not None and hasattr(message, "reply_video"):
                            s = await _call_send_video(
                                message.reply_video,
                                video_cover_path=hd_cover,
                                presentation=presentation,
                                player=player,
                                video=filepath,
                                thumb=final_thumb,
                                caption=caption,
                                duration=dur,
                                width=width,
                                height=height,
                                has_spoiler=spoiler_flag,
                                supports_streaming=True,
                                progress=self.progress_for_pyrogram,
                                progress_args=(
                                    pyro,
                                    ud_title,
                                    reply,
                                    u_start,
                                    fm,
                                    dashboard_slot,
                                ),
                                **parse_kw,
                            )
                        else:
                            s = await _call_send_video(
                                pyro.send_video,
                                video_cover_path=hd_cover,
                                presentation=presentation,
                                player=player,
                                chat_id=from_user_id,
                                video=filepath,
                                thumb=final_thumb,
                                caption=caption,
                                duration=dur,
                                width=width,
                                height=height,
                                has_spoiler=spoiler_flag,
                                supports_streaming=True,
                                progress=self.progress_for_pyrogram,
                                progress_args=(
                                    pyro,
                                    ud_title,
                                    reply,
                                    u_start,
                                    fm,
                                    dashboard_slot,
                                ),
                                **reply_kw,
                                **parse_kw,
                            )
                    decode(self.id, pop=True)
                    try:
                        _fsize = await file_io(os.path.getsize, filepath) if await file_io(os.path.isfile, filepath) else 0
                        tg_gate.media_gate.log_upload_complete(
                            os.path.basename(str(filepath)), _fsize, time.time() - u_start
                        )
                    except Exception:
                        pass
                    return s
                except pyro_errors.BadRequest as exc:
                    if not unquoted and _is_reply_id_invalid_error(exc):
                        LOGS.warning("[uploader] Reply parent invalid. Sending video without a reply.")
                        unquoted = True
                        reply_kw = {}
                        continue
                    self.upload_retryable = not isinstance(exc, pyro_errors.BadRequest)
                    self.upload_error = (
                        f"Telegram BadRequest: {exc}"
                        if isinstance(exc, pyro_errors.BadRequest)
                        else (str(exc) or type(exc).__name__)
                    )
                    LOGS.error(f"[uploader] Telegram video upload rejected with BadRequest: {exc}")
                    decode(self.id, pop=True)
                    return None
                except transfer_watchdog.MissingReceipt:
                    self.receipt_unconfirmed = True
                    self.upload_error = "Telegram upload receipt unavailable"
                    self.upload_retryable = False
                    return None
                except transfer_watchdog.TransferStalled:
                    if curr_attempt < max_retries and not self.is_cancelled:
                        curr_attempt += 1
                        continue
                    self.upload_error = "Telegram upload stalled"
                    self.upload_retryable = True
                    return None
                except FLOOD_WAIT_EXCEPTIONS as e:
                    if self.is_cancelled:
                        self.upload_error = "Upload was cancelled"
                        self.upload_retryable = False
                        decode(self.id, pop=True)
                        return None
                    wait_val = getattr(e, "value", None)
                    if wait_val is None:
                        wait_val = getattr(e, "seconds", 0)
                    wait_val = float(wait_val)
                    await tg_gate.record_flood_wait(wait_val, method="reply_video")
                    if wait_val > 60.0:
                        self.upload_error = f"FloodWait exceeded threshold ({wait_val:.0f}s): {e}"
                        decode(self.id, pop=True)
                        return None
                    if curr_attempt < max_retries:
                        sleep_time = wait_val + 1
                        await asyncio.sleep(sleep_time)
                        if self.is_cancelled:
                            self.upload_error = "Upload was cancelled"
                            self.upload_retryable = False
                            decode(self.id, pop=True)
                            return None
                        curr_attempt += 1
                        continue
                    self.upload_error = f"FloodWait exceeded max retries: {e}"
                    decode(self.id, pop=True)
                    return None
                except asyncio.CancelledError:
                    self.upload_error = "Upload was cancelled"
                    self.is_cancelled = True
                    self.upload_retryable = False
                    raise
                except Exception as exc:
                    self.upload_error = str(exc) or type(exc).__name__
                    decode(self.id, pop=True)
                    await logger(exc)
                    return None
            return None
        finally:
            finish_transfer("upload", dashboard_slot,
                            keep_complete=not self.is_cancelled and not self.upload_error)
            release_temp()
            if (
                hd_cover
                and hd_cover != thumb
                and hd_cover != thum
                and hd_cover != video_cover_override
            ):
                await file_io(s_remove, hd_cover)
            elif await file_io(os.path.exists, temp_cover):
                await file_io(s_remove, temp_cover)
            await file_io(s_remove, temp_thumb)
            decode(self.id, pop=True)

    async def progress_for_pyrogram(
        self, current, total, app, ud_type, message, start, file_info, slot=None
    ):
        transfer_watchdog.advance(current, total)
        if slot is None:
            slot = self.dashboard_progress
            # Direct callers retain the cancellation contract even after the
            # slot is closed; actual transfer callbacks carry their own slot.
            if slot.closed and self.is_cancelled:
                app.stop_transmission()
                return
        if slot.closed:
            return
        filename = file_info[1] if isinstance(file_info, (list, tuple)) and len(file_info) > 1 else None
        transfer("upload", filename, current, total, start=start, slot=slot,
                 display_name=filename.removeprefix("File: ") if isinstance(filename, str) else None,
                 **({"category": "nsfw"} if self.content_category == "nsfw" else {}))
        if self.is_cancelled:
            app.stop_transmission()
            return
        if not message or tg_gate.is_flooded():
            return
        now = time.time()
        diff = now - start

        interval = float(getattr(conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
        if (now - self._last_progress_edit >= interval or current == total) and not self._progress_editing:
            self._progress_editing = True
            self._last_progress_edit = now
            try:
                percentage = current * 100 / total if total > 0 else 0
                status = "downloads/status.json"
                if await aiofiles.os.path.exists(status):
                    try:
                        async with aiofiles.open(status, "r") as f:
                            content = await f.read()
                            statusMsg = json.loads(content)
                            if not statusMsg.get("running", True):
                                app.stop_transmission()
                    except Exception:
                        pass
                elapsed_time = time_formatter(diff)
                speed = current / diff if diff > 0 else 0
                eta_sec = (
                    int((total - current) / speed)
                    if (speed > 0 and total > current)
                    else (0 if total > 0 and current >= total else None)
                )
                base_eta, eta_clock = format_eta_value(eta_sec)
                extra_lines = (
                    list(file_info)
                    if isinstance(file_info, (list, tuple))
                    else ([str(file_info)] if file_info else None)
                )
                fname = None
                if isinstance(file_info, (list, tuple)) and len(file_info) >= 2:
                    fname = str(file_info[1]).removeprefix("File: ").strip()
                card_text = render_transfer_card(
                    title=f"⬆️ {str(ud_type or 'Uploading…').strip('*`')}",
                    filename=fname,
                    source_line="🔞 NSFW" if self.content_category == "nsfw" else None,
                    pct=percentage if total > 0 else None,
                    current_str=hbs(current),
                    total_str=hbs(total),
                    speed_str=hbs(speed),
                    eta_base=base_eta,
                    eta_clock=eta_clock,
                    elapsed_str=elapsed_time if elapsed_time != "" else "0 s",
                    extra_lines=extra_lines,
                )
                try:
                    cancel_btn = ui_button("❌ Cancel", data=self.callback_data, style="danger")
                    reply_markup = convert_buttons_to_pyrogram([[cancel_btn]])
                    await edit_progress_message(
                        message,
                        card_text,
                        reply_markup=reply_markup,
                        max_wait=0.0 if current != total else 3.0,
                        priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                        parse_mode="html",
                        disable_preview=True,
                    )
                except FLOOD_WAIT_EXCEPTIONS as e:
                    wait_s = getattr(e, "value", None)
                    if wait_s is None:
                        wait_s = getattr(e, "seconds", 0)
                    await tg_gate.record_flood_wait(float(wait_s), method="edit")
                except Exception:
                    pass
            finally:
                self._progress_editing = False
