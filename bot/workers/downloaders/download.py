from bot.utils.file_io import file_io
import asyncio
import json
import os
import shutil
import time
from typing import Any

import aiofiles
from pyrogram import errors as pyro_errors
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import LOGS, errors, pyro
from bot.config import _bot, conf
from bot.fun.emojis import enmoji2
from bot.utils.bot_utils import (
    code,
    decode,
    get_aria2,
    hbs,
    replace_proxy,
    sync_to_async,
    time_formatter,
    value_check,
)
from bot.utils.log_utils import log, logger
from bot.utils.msg_utils import (
    convert_buttons_to_pyrogram,
    edit_message,
    edit_progress_message,
    extract_chat_id,
    extract_message_id,
)
from bot.utils.os_utils import (
    file_exists,
    parse_dl,
    s_remove,
    safe_join_under,
    safe_resolve_under,
)
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.time_utils import format_eta_value
from bot.utils.ui_utils import html_escape, render_transfer_card, ui_button
from bot.web.progress import TransferSlot, finish_transfer, transfer

from .dl_helpers import (
    get_files_from_torrent,
    get_qbclient,
    rm_leech_file,
    rm_torrent_file,
    rm_torrent_tag,
)


def _styled_ikb(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
    btn = ui_button(text, data=data, style=style)
    markup = convert_buttons_to_pyrogram([[btn]])
    if markup and markup.inline_keyboard:
        return markup.inline_keyboard[0][0]
    return InlineKeyboardButton(text=text, callback_data=data)


def _dl_info_to_html(raw: str | None) -> str:
    if not raw:
        return ""
    import re as _re

    out_lines: list[str] = []
    for line in str(raw).splitlines():
        m = _re.match(r"^\*\*([^*]+):\*\*\s*`([^`]*)`$", line.strip())
        if m:
            out_lines.append(
                f"<b>{html_escape(m.group(1))}:</b> <code>{html_escape(m.group(2))}</code>"
            )
            continue
        cleaned = line.strip()
        if cleaned.startswith("**") and cleaned.endswith("**") and len(cleaned) > 4:
            out_lines.append(f"<b>{html_escape(cleaned[2:-2])}</b>")
        else:
            out_lines.append(html_escape(line))
    return "\n".join(out_lines)


def validate_pyrogram_media(target: Any) -> tuple[bool, str, str]:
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


def telegram_media_size(target: Any) -> int | None:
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


class Downloader:
    def __init__(
        self,
        sender=123456,
        lc=None,
        _id=None,
        uri=False,
        dl_info=False,
        folder="downloads/",
        qbit=None,
    ):
        self.sender = int(sender)
        self.callback_data = "cancel_download"
        self.is_cancelled = False
        self.canceller = None
        self.dl_info = dl_info
        self.download_error = None
        self.file_name = None
        self.resolved_meta: dict[str, Any] = {}
        self.content_disposition: str | None = None
        self.dashboard_progress = TransferSlot()
        self.message = None
        self.dl_folder = folder
        self.id = _id
        self.yt_height = None
        self.uri = replace_proxy(uri)
        self.uri_gid = None
        self.lc = lc
        self.lm = None
        self.log_id = None
        self._sender = None
        self.time = None
        self._last_progress_edit = 0.0
        self._progress_editing = False
        self.aria2 = get_aria2()
        self.path = None
        self.qb = None
        self.qbit = qbit
        self.unfin_str = conf.UN_FINISHED_PROGRESS_STR
        self.display_dl_info = _bot.display_additional_dl_info
        self._cached_dl_info = None
        self._cached_dl_filename = None
        if conf.PAUSE_ON_DL_INFO:
            self.pause_on_dl_info = True
        else:
            self.pause_on_dl_info = False
        if self.dl_info:
            self.callback_data_i = "dl_info"
            self.callback_data_b = "back"

    async def get_dl_info(self) -> str:
        if not self.file_name:
            return ""
        if (
            self._cached_dl_info is None
            or getattr(self, "_cached_dl_filename", None) != self.file_name
        ):
            try:
                self._cached_dl_info = await parse_dl(self.file_name)
                self._cached_dl_filename = self.file_name
            except Exception:
                self._cached_dl_info = None
                self._cached_dl_filename = self.file_name
        return self._cached_dl_info or ""

    def __str__(self):
        return "#wip"

    def gen_buttons(self):
        # Create a styled "Cancel" button
        cancel_button = _styled_ikb("❌ Cancel Download", self.callback_data, "danger")
        if self.dl_info:
            # Create an "info" button
            info_button = _styled_ikb("ℹ️ Info", self.callback_data_i, "primary")
            # Create a "more" button
            more_button = _styled_ikb("More…", "more 0")
            # create "back" button
            back_button = _styled_ikb("↩️ Back", self.callback_data_b)
        else:
            info_button, more_button, back_button = None, None, None
        return info_button, more_button, back_button, cancel_button

    async def log_download(self):
        if self.lc:
            try:
                cancel_button = _styled_ikb("❌ CANCEL DOWNLOAD", self.callback_data, "danger")
                more_button = _styled_ikb("ℹ️ Info", "more 1", "primary")
                reply_markup = InlineKeyboardMarkup([[more_button], [cancel_button]])
                dl_info = _dl_info_to_html(await self.get_dl_info())
                msg = "Currently downloading a video"
                if self.uri:
                    msg += " from a link"
                message = self.lm
                if message is None:
                    if getattr(self.lc, "_client", None) is pyro or (
                        hasattr(self.lc, "edit_text") and hasattr(self.lc, "edit")
                    ):
                        message = self.lc
                    else:
                        try:
                            lc_cid = extract_chat_id(self.lc)
                            lc_mid = extract_message_id(self.lc)
                            if lc_cid is not None and lc_mid is not None:
                                message = await asyncio.wait_for(
                                    pyro.get_messages(lc_cid, lc_mid),
                                    timeout=6,
                                )
                        except Exception:
                            pass
                if not self._sender:
                    try:
                        self._sender = await tg_gate.get_cached_user(pyro, self.sender)
                    except Exception:
                        pass
                sender_mention = (
                    self._sender.mention(style="html")
                    if self._sender and hasattr(self._sender, "mention")
                    else f"User <code>{html_escape(self.sender)}</code>"
                )
                if message:
                    await tg_gate.execute(
                        message.edit,
                        f"<b>⬇️ {html_escape(msg)}</b> sent by {sender_mention}\n" + dl_info,
                        reply_markup=reply_markup,
                        parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                        max_retries=1,
                        max_wait=5.0,
                        raise_on_flood=False,
                    )
                    self.lm = message
            except Exception as _exc:
                await logger(_exc)

    async def start(self, dl, file, message="", e="", select=None, attempt=1):
        self.file_name = dl
        self.workspace_root=os.path.abspath(self.dl_folder or "downloads")
        self.register()
        # Telegram's precise media metadata is available before the first
        # progress callback. Never use stale Queue estimates or URL/torrent
        # sizes from another transfer to populate this slot.
        self.dashboard_progress.expected_bytes = (
            telegram_media_size(message if message else file) if not (self.qbit or self.uri) else None
        )
        if self.file_name and not (self.qbit or self.uri):
            await self.get_dl_info()
        if self.qbit:
            return await self.start3(dl, file, message, e, select)
        elif self.uri:
            return await self.start2(dl, file, message, e)

        # Telegram media download path with iterative retries and robust input validation
        max_attempts = getattr(self, "max_retries", 3) or 3
        curr_attempt = 1
        orig_dl = dl

        while curr_attempt <= max_attempts:
            try:
                if curr_attempt == 1:
                    await self.log_download()
                base_folder = self.dl_folder or "."
                if orig_dl is not None:
                    try:
                        self.path = dl = safe_join_under(base_folder, orig_dl)
                    except ValueError as path_err:
                        self.download_error = f"Unsafe download path rejected: {path_err}"
                        LOGS.warning(f"[download] {self.download_error}")
                        await self.clean_download()
                        self.un_register()
                        return None
                elif not hasattr(self, "path") or not self.path:
                    self.path = dl

                # Determine the target object: message or file
                target = message if message else file
                is_valid, media_type, error_reason = validate_pyrogram_media(target)
                if not is_valid:
                    chat_info = f"chat={getattr(e, 'chat_id', 'unknown')}" if e else ""
                    msg_info = f"msg={getattr(target, 'id', 'unknown')}" if hasattr(target, "id") else ""
                    LOGS.error(
                        f"[download] Invalid Telegram media target | "
                        f"job={self.id} | {chat_info} | {msg_info} | "
                        f"type={media_type} | reason={error_reason}"
                    )
                    self.download_error = f"Invalid Telegram media: {error_reason}"
                    if e:
                        try:
                            await tg_gate.execute(
                                e.edit,
                                f"`Download failed: {error_reason}`",
                                max_retries=1,
                                max_wait=3.0,
                                raise_on_flood=False,
                            )
                        except Exception:
                            pass
                    await self.clean_download()
                    self.un_register()
                    return None

                dl_snap = tg_gate.media_gate.snapshot_aimd_counters()
                dl_t0 = time.monotonic()
                self.time = ttt = time.time()
                dashboard_slot = self.dashboard_progress
                if message and hasattr(message, "media") and message.media:
                    media_type_str = str(message.media)
                    if "DOCUMENT" in media_type_str:
                        media_mssg = "Downloading a file…"
                    else:
                        media_mssg = "Downloading a video…"
                    if e:
                        try:
                            await edit_message(
                                e,
                                f"<b>⬇️ {html_escape(media_mssg)}</b>",
                                force=True,
                                min_interval=0.0,
                                parse_mode="html",
                            )
                        except Exception:
                            pass
                    LOGS.info(f"[download] Starting Telegram media download | file={os.path.basename(dl)} | type={media_type}")
                    async with tg_gate.media_download_slot():
                        dl_t0 = time.monotonic()
                        dl_snap = tg_gate.media_gate.snapshot_aimd_counters()
                        download_task = await pyro.download_media(
                            message=target,
                            file_name=dl,
                            progress=self.progress_for_pyrogram,
                            progress_args=(pyro, media_mssg, e, ttt, dashboard_slot),
                        )
                else:
                    LOGS.info(f"[download] Starting Telegram media download from file object | file={os.path.basename(dl)} | type={media_type}")
                    async with tg_gate.media_download_slot():
                        dl_t0 = time.monotonic()
                        dl_snap = tg_gate.media_gate.snapshot_aimd_counters()
                        download_task = await pyro.download_media(
                            message=target,
                            file_name=dl,
                            progress=self.progress_for_pyrogram,
                            progress_args=(pyro, "Downloading a file…", e, ttt, dashboard_slot),
                        )
                dl_elapsed = time.monotonic() - dl_t0
                if self.is_cancelled:
                    LOGS.info(f"[download] Download cancelled by user | file={os.path.basename(dl)}")
                    await self.clean_download()
                    self.un_register()
                    return None
                if not download_task or not await file_io(file_exists, download_task) or await file_io(os.path.getsize, download_task) == 0:
                    if not self.is_cancelled:
                        self.download_error = self.download_error or "Telegram download failed or timed out."
                    LOGS.warning(f"[download] Download incomplete or empty | file={os.path.basename(dl)} | error={self.download_error}")
                    await self.clean_download()
                    self.un_register()
                    return None
                dl_size = await file_io(os.path.getsize, download_task)
                tg_gate.media_gate.log_download_complete(
                    os.path.basename(download_task), dl_size, dl_elapsed, dl_snap
                )
                LOGS.info(f"[download] Telegram media download complete | file={os.path.basename(dl)} | size={hbs(dl_size)}")
                await self.wait()
                if self.is_cancelled:
                    await self.clean_download()
                self.un_register()
                return download_task

            except pyro_errors.BadRequest as err:
                self.download_error = f"Telegram BadRequest: {err}"
                LOGS.warning(f"[download] BadRequest from Telegram API: {err}")
                await self.clean_download()
                self.un_register()
                await logger(err)
                return None

            except pyro_errors.FloodWait as err:
                wait_sec = float(err.value)
                await tg_gate.record_flood_wait(wait_sec, method="download_media")
                LOGS.warning(f"[download] FloodWait during download: wait={wait_sec}s attempt={curr_attempt}/{max_attempts}")
                if wait_sec > 30.0 or curr_attempt >= max_attempts:
                    self.download_error = f"Telegram FloodWait of {wait_sec:.0f}s exceeded threshold"
                    await self.clean_download()
                    self.un_register()
                    return None
                if e:
                    try:
                        await tg_gate.execute(
                            e.edit,
                            f"`Failed: FloodWait error {enmoji2()}\nRetrying in {wait_sec + 1:.0f}s…`",
                            max_retries=1,
                            max_wait=3.0,
                            raise_on_flood=False,
                        )
                    except Exception:
                        pass
                try:
                    await asyncio.sleep(wait_sec + 1)
                except asyncio.CancelledError:
                    await self.clean_download()
                    self.un_register(force=True)
                    raise
                curr_attempt += 1
                continue

            except asyncio.CancelledError:
                LOGS.info(f"[download] Download task cancelled | file={os.path.basename(str(dl or self.path or ''))}")
                await self.clean_download()
                self.un_register(force=True)
                raise

            except (TimeoutError, ConnectionError, OSError) as err:
                if self.is_cancelled:
                    LOGS.info(
                        f"[download] Download cancelled during transient {type(err).__name__} | "
                        f"file={os.path.basename(str(dl or self.path or ''))}"
                    )
                    await self.clean_download()
                    self.un_register(force=True)
                    return None
                if curr_attempt < max_attempts:
                    backoff = min(2.0 * curr_attempt, 6.0)
                    LOGS.warning(
                        f"[download] Transient {type(err).__name__} during download: {err} "
                        f"| attempt={curr_attempt}/{max_attempts} | retrying in {backoff:.1f}s"
                    )
                    await self.clean_download()
                    try:
                        await asyncio.sleep(backoff)
                    except asyncio.CancelledError:
                        await self.clean_download()
                        self.un_register(force=True)
                        raise
                    if self.is_cancelled:
                        await self.clean_download()
                        self.un_register(force=True)
                        return None
                    curr_attempt += 1
                    continue
                self.download_error = self.download_error or f"{type(err).__name__}: {err}"
                LOGS.error(
                    f"[download] Transient download error exhausted after "
                    f"{curr_attempt}/{max_attempts} attempts: {type(err).__name__}: {err}"
                )
                await self.clean_download()
                self.un_register()
                await logger(err)
                return None

            except Exception as err:
                self.download_error = self.download_error or str(err) or "Download error"
                LOGS.error(f"[download] Unexpected download error: {type(err).__name__}: {err}")
                await self.clean_download()
                self.un_register()
                await logger(err)
                return None

        await self.clean_download()
        self.un_register()
        return None

    async def _download_http_direct(self, dl, e):
        """SSRF-safe high-speed streaming/ranged HTTP(S) downloader (with keep-alive pool)."""
        from types import SimpleNamespace
        from urllib.parse import urljoin, urlsplit

        import aiohttp

        from bot.utils import media_registry
        from bot.utils.http_pool import get_http_session
        from bot.utils.ytdlp_utils import effective_range_connections
        from bot.web.intake import resolve_and_validate_public_http_url

        if not self.uri or not str(self.uri).lower().startswith(("http://", "https://")):
            self.download_error = "E404: Aria2 is currently not available."
            raise Exception(self.download_error)

        base_folder = self.dl_folder or "downloads/"
        target_path = safe_join_under(base_folder, dl)
        await file_io(os.makedirs, os.path.dirname(target_path) or ".", exist_ok=True)
        tmp_path = f"{target_path}.part"
        self.path = target_path
        session = await get_http_session()
        policy = media_registry.get_host_policy(str(self.uri))
        stall_s = max(45.0, min(60.0, float(policy.stall_timeout_s)))
        timeout = aiohttp.ClientTimeout(total=3600, connect=15, sock_read=stall_s)
        current_url = str(self.uri)
        reserve = int(float(conf.DISK_MIN_FREE_GB or 0) * (1 << 30))
        t0 = time.monotonic()

        def available_bytes():
            return shutil.disk_usage(base_folder).free - reserve

        req_headers = {"User-Agent": media_registry.DEFAULT_BROWSER_UA}
        if policy.referer:
            req_headers["Referer"] = policy.referer
        if policy.origin:
            req_headers["Origin"] = policy.origin

        def _reject_non_video_ctype(ctype_val: str) -> None:
            ct = str(ctype_val or "").lower().split(";", 1)[0].strip()
            if ct.startswith(("text/html", "application/xhtml+xml")):
                raise RuntimeError(
                    "Server returned an HTML/challenge page instead of a playable video"
                )
            if ct.startswith("image/"):
                raise RuntimeError(
                    "Server returned an image or non-video payload instead of a playable video"
                )

        def _reject_non_video_magic(head: bytes) -> None:
            if media_registry.looks_like_html_or_error_page(head):
                raise RuntimeError(
                    "Server returned an HTML/challenge page instead of a playable video"
                )
            if media_registry.looks_like_image_magic(head):
                raise RuntimeError(
                    "Server returned an image or non-video payload instead of a playable video"
                )

        async def _try_ranged_direct(
            final_url: str,
            total: int,
            max_conns: int,
            initial_remaining: int | None = None,
        ) -> tuple[bool, bool, float | None]:
            if total < (8 << 20) or max_conns <= 1:
                return False, False, None
            num_workers = min(max_conns, max(2, (total + (4 << 20) - 1) // (4 << 20)))
            slice_size = max(4 << 20, (total + num_workers - 1) // num_workers)
            slices: list[tuple[int, int]] = []
            off = 0
            while off < total:
                end = min(total - 1, off + slice_size - 1)
                slices.append((off, end))
                off = end + 1

            fd = await file_io(os.open, tmp_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
            bytes_done = [0]
            first_bytes = [b""]
            throttled = [False]
            retry_after: list[float | None] = [None]
            abort = asyncio.Event()
            rem_bytes = [
                await file_io(available_bytes) if initial_remaining is None else initial_remaining
            ]
            since_disk_check = [0]
            disk_check_interval = 4 << 20
            q: asyncio.Queue[tuple[int, int]] = asyncio.Queue()
            for sl in slices:
                q.put_nowait(sl)

            def _pwrite_all(offset_pos: int, chunk: bytes) -> int:
                if abort.is_set():
                    return 0
                mv = memoryview(chunk)
                w_off = 0
                while w_off < len(mv):
                    if abort.is_set():
                        return w_off
                    n = os.pwrite(fd, mv[w_off:], offset_pos + w_off)
                    if n <= 0:
                        raise OSError("Short write to download file")
                    w_off += n
                return w_off

            async def _worker() -> bool:
                while not abort.is_set():
                    try:
                        start_b, end_b = q.get_nowait()
                    except asyncio.QueueEmpty:
                        return True
                    pos = start_b
                    for attempt in range(3):
                        if self.is_cancelled:
                            abort.set()
                            raise asyncio.CancelledError()
                        hdrs = {**req_headers, "Range": f"bytes={pos}-{end_b}"}
                        try:
                            async with session.get(
                                final_url, headers=hdrs, timeout=timeout, allow_redirects=False
                            ) as r_resp:
                                if r_resp.status in (429, 503):
                                    throttled[0] = True
                                    r_hdrs_t = getattr(r_resp, "headers", None) or {}
                                    ra_raw = str(r_hdrs_t.get("Retry-After") or "").strip()
                                    if ra_raw:
                                        try:
                                            ra_val = float(ra_raw)
                                            retry_after[0] = (
                                                ra_val
                                                if retry_after[0] is None
                                                else max(retry_after[0], ra_val)
                                            )
                                        except ValueError:
                                            pass
                                    abort.set()
                                    return False
                                if r_resp.status != 206:
                                    abort.set()
                                    return False
                                r_hdrs = getattr(r_resp, "headers", None) or {}
                                _reject_non_video_ctype(str(r_hdrs.get("Content-Type") or ""))
                                while pos <= end_b and not abort.is_set():
                                    async for chunk in r_resp.content.iter_chunked(262_144):
                                        if self.is_cancelled:
                                            abort.set()
                                            raise asyncio.CancelledError()
                                        if abort.is_set():
                                            return False
                                        if pos == 0 and not first_bytes[0]:
                                            first_bytes[0] = chunk[:512]
                                            _reject_non_video_magic(first_bytes[0])
                                        take = chunk[: end_b - pos + 1]
                                        if not take:
                                            continue
                                        if since_disk_check[0] >= disk_check_interval or len(take) > rem_bytes[0]:
                                            rem_bytes[0] = await file_io(available_bytes)
                                            since_disk_check[0] = 0
                                            if abort.is_set():
                                                return False
                                        if len(take) > rem_bytes[0]:
                                            abort.set()
                                            raise RuntimeError("Insufficient disk space during HTTP download")
                                        rem_bytes[0] -= len(take)
                                        since_disk_check[0] += len(take)
                                        if abort.is_set():
                                            return False
                                        written = await file_io(_pwrite_all, pos, take)
                                        if abort.is_set() and written < len(take):
                                            return False
                                        pos += written
                                        bytes_done[0] += written
                                        if pos > end_b:
                                            break
                                    break
                                if pos > end_b:
                                    break
                        except asyncio.CancelledError:
                            raise
                        except RuntimeError:
                            abort.set()
                            raise
                        except (aiohttp.ClientError, TimeoutError, OSError):
                            if attempt >= 2:
                                abort.set()
                                return False
                            await asyncio.sleep(float(1 << attempt))
                return not abort.is_set()

            tasks = [
                asyncio.create_task(_worker(), name=f"http-range-{idx}")
                for idx in range(num_workers)
            ]
            try:
                results = await asyncio.gather(*tasks)
                if all(results) and bytes_done[0] == total:
                    return True, False, None
                return False, throttled[0], retry_after[0]
            except BaseException:
                abort.set()
                raise
            finally:
                abort.set()
                pending = [t for t in tasks if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    # Wait for every sibling task (including in-flight file_io pwrites)
                    # to finish before closing the shared fd, even under repeated cancel.
                    drain = asyncio.gather(*pending, return_exceptions=True)
                    while not drain.done():
                        try:
                            await asyncio.shield(drain)
                        except asyncio.CancelledError:
                            continue
                await file_io(os.close, fd)

        async def _stream_response_to_tmp(stream_resp, initial_remaining: int) -> int:
            stream_done = since_check = 0
            rem = initial_remaining
            async with aiofiles.open(tmp_path, "wb") as out_fh:
                async for chunk in stream_resp.content.iter_chunked(262_144):
                    if self.is_cancelled:
                        raise asyncio.CancelledError()
                    if stream_done == 0:
                        _reject_non_video_magic(chunk[:512])
                    if since_check >= 8 << 20:
                        rem = await file_io(available_bytes)
                        since_check = 0
                    if len(chunk) > rem:
                        raise RuntimeError("Insufficient disk space during HTTP download")
                    rem -= len(chunk)
                    since_check += len(chunk)
                    stream_done += len(chunk)
                    await out_fh.write(chunk)
            return stream_done

        try:
            for hop in range(6):
                redirected = False
                for disc_attempt in range(2):
                    if self.is_cancelled:
                        raise asyncio.CancelledError()
                    current_url = await resolve_and_validate_public_http_url(
                        current_url, fail_closed_on_dns_error=True
                    )
                    try:
                        async with session.get(
                            current_url, headers=req_headers, timeout=timeout, allow_redirects=False
                        ) as resp:
                            if resp.status in (301, 302, 303, 307, 308):
                                loc = resp.headers.get("Location")
                                if not loc or hop >= 5:
                                    raise RuntimeError("Too many or invalid redirects")
                                current_url = urljoin(current_url, loc)
                                redirected = True
                                break
                            resp.raise_for_status()
                            if resp.status != 200:
                                raise RuntimeError(f"HTTP download returned status {resp.status}")
                            headers = getattr(resp, "headers", None) or {}
                            _reject_non_video_ctype(str(headers.get("Content-Type") or ""))
                            cd_val = str(headers.get("Content-Disposition") or "").strip()
                            if cd_val:
                                self.content_disposition = cd_val
                                self.resolved_meta["content_disposition"] = cd_val
                            total = int(resp.content_length or 0)
                            remaining = await file_io(available_bytes)
                            if total > remaining:
                                raise RuntimeError("Insufficient disk space for HTTP download")

                            accept_ranges = str(headers.get("Accept-Ranges") or "").lower()
                            dl_mode = "direct-stream"
                            used_ranged = False
                            eff_range_conns = effective_range_connections(
                                policy.range_connections, url=current_url
                            )
                            if "bytes" in accept_ranges and total >= (8 << 20) and eff_range_conns > 1:
                                resp.close()
                                step_conns = [eff_range_conns]
                                cur_c = eff_range_conns
                                while cur_c > 2:
                                    nxt_c = max(2, cur_c // 2)
                                    if nxt_c not in step_conns:
                                        step_conns.append(nxt_c)
                                    cur_c = nxt_c
                                last_throttled = False
                                for conns in step_conns:
                                    ok, was_throttled, ra_s = await _try_ranged_direct(
                                        current_url, total, conns, initial_remaining=remaining
                                    )
                                    if ok:
                                        used_ranged = True
                                        dl_mode = f"direct-ranged-{conns}"
                                        done = total
                                        break
                                    last_throttled = was_throttled
                                    if not was_throttled:
                                        break
                                    wait_s = max(
                                        0.1,
                                        min(
                                            5.0,
                                            float(
                                                ra_s
                                                if ra_s is not None
                                                else (policy.throttle_backoff_s or 1.5)
                                            ),
                                        ),
                                    )
                                    if self.is_cancelled:
                                        raise asyncio.CancelledError()
                                    LOGS.warning(
                                        "[http] ranged throttle host=%s conns=%d; backing off %.1fs",
                                        (urlsplit(current_url).hostname or "").lower(),
                                        conns,
                                        wait_s,
                                    )
                                    await asyncio.sleep(wait_s)
                                if not used_ranged:
                                    dl_mode = "direct-single-throttled" if last_throttled else "direct-fallback"
                                    # Fall back cleanly to single-stream download on this URL.
                                    for fb_attempt in range(2):
                                        if self.is_cancelled:
                                            raise asyncio.CancelledError()
                                        if await file_io(os.path.exists, tmp_path):
                                            await file_io(os.remove, tmp_path)
                                        current_url = await resolve_and_validate_public_http_url(
                                            current_url, fail_closed_on_dns_error=True
                                        )
                                        try:
                                            async with session.get(
                                                current_url,
                                                headers=req_headers,
                                                timeout=timeout,
                                                allow_redirects=False,
                                            ) as retry_resp:
                                                retry_resp.raise_for_status()
                                                fb_hdrs = getattr(retry_resp, "headers", None) or {}
                                                _reject_non_video_ctype(str(fb_hdrs.get("Content-Type") or ""))
                                                fb_cd = str(fb_hdrs.get("Content-Disposition") or "").strip()
                                                if fb_cd and not self.content_disposition:
                                                    self.content_disposition = fb_cd
                                                    self.resolved_meta["content_disposition"] = fb_cd
                                                fb_remaining = await file_io(available_bytes)
                                                done = await _stream_response_to_tmp(retry_resp, fb_remaining)
                                                break
                                        except aiohttp.ServerDisconnectedError:
                                            if fb_attempt >= 1 or self.is_cancelled:
                                                raise
                                            LOGS.warning(
                                                "[http] fallback server disconnected host=%s; retrying once",
                                                (urlsplit(current_url).hostname or "").lower(),
                                            )
                            else:
                                done = await _stream_response_to_tmp(resp, remaining)
                            break
                    except aiohttp.ServerDisconnectedError:
                        if disc_attempt >= 1 or self.is_cancelled:
                            raise
                        if await file_io(os.path.exists, tmp_path):
                            await file_io(os.remove, tmp_path)
                        LOGS.warning(
                            "[http] server disconnected host=%s; retrying once",
                            (urlsplit(current_url).hostname or "").lower(),
                        )
                if redirected:
                    continue
                if done <= 0:
                    raise RuntimeError("HTTP download returned empty body")
                await file_io(os.replace, tmp_path, target_path)
                self.path = target_path
                elapsed = max(0.001, time.monotonic() - t0)
                size_mb = done / (1024 * 1024)
                speed_mbs = size_mb / elapsed
                dl_host = (urlsplit(current_url).hostname or "").lower()
                from bot.utils.host_telemetry import record_download_event

                record_download_event(
                    dl_host,
                    ok=True,
                    speed_mbs=speed_mbs,
                    size_mb=size_mb,
                    mode=dl_mode,
                )
                LOGS.info(
                    "[http] download ok host=%s mode=%s size_mb=%.2f speed_mbs=%.2f duration_s=%.2f",
                    dl_host,
                    dl_mode,
                    size_mb,
                    speed_mbs,
                    elapsed,
                )
                return SimpleNamespace(
                    is_complete=True,
                    name=os.path.basename(target_path),
                    total_length=total or done,
                    files=[SimpleNamespace(path=target_path)],
                    gid=None,
                )
            raise RuntimeError("Too many redirects")
        except BaseException as exc:
            if not isinstance(exc, asyncio.CancelledError) and isinstance(exc, Exception):
                try:
                    from bot.utils.host_telemetry import record_download_event

                    err_info = media_registry.classify_media_error(str(exc))
                    record_download_event(
                        (urlsplit(current_url).hostname or "").lower(),
                        ok=False,
                        mode="direct-http",
                        error_category=err_info.get("category", "failed"),
                    )
                except Exception:
                    pass
            if await file_io(os.path.exists, tmp_path):
                try:
                    await file_io(os.remove, tmp_path)
                except OSError:
                    pass
            raise

    async def start2(self, dl, file, message, e):
        try:
            await self.log_download()
            self.time = ttt = time.time()
            if self.yt_height is not None:
                from bot.utils.ytdlp_utils import download
                target = await asyncio.to_thread(safe_join_under, self.dl_folder or "downloads", dl)
                display_name = (
                    getattr(self.dashboard_progress, "display_name", None)
                    or self.file_name
                    or os.path.basename(target)
                )
                self.dashboard_progress.display_name = display_name

                async def _on_yt_progress(ev):
                    await self.progress_for_ytdlp(ev, ttt, e, display_name=display_name)

                def _on_yt_meta(meta_info):
                    if isinstance(meta_info, dict):
                        self.resolved_meta.update(meta_info)

                self.path = await download(
                    self.uri,
                    target,
                    self.yt_height,
                    cancelled=lambda: self.is_cancelled,
                    on_progress=_on_yt_progress,
                    on_meta=_on_yt_meta,
                )
                self.un_register()
                return self.path
            await asyncio.sleep(3)
            is_http_uri = str(self.uri or "").lower().startswith(("http://", "https://"))
            qmeta = (_bot.queue_meta or {}).get(self.id) if hasattr(_bot, "queue_meta") else None
            force_direct_public = bool(
                is_http_uri
                and isinstance(qmeta, dict)
                and qmeta.get("source") == "web"
            )
            if not self.aria2 or force_direct_public:
                if is_http_uri:
                    dl_res = await self._download_http_direct(dl, e)
                    await self.wait()
                    self.un_register()
                    return dl_res
                self.download_error = "E404: Aria2 is currently not available."
                raise Exception(self.download_error)
            dl_base = str(safe_resolve_under(".", self.dl_folder or "downloads/"))
            downloads = await sync_to_async(
                self.aria2.add, self.uri, {"dir": dl_base}
            )
            self.uri_gid = downloads[0].gid
            download = await sync_to_async(self.aria2.get_download, self.uri_gid)
            while True:
                if message:
                    download = await self.progress_for_aria2(download, ttt, e)
                else:
                    download = await self.progress_for_aria2(
                        download, ttt, e, silent=True
                    )
                if not download:
                    break
                if download.is_complete:
                    break
            await self.wait()
            self.un_register()
            return download

        except asyncio.CancelledError:
            self.download_error = "Download was cancelled"
            self.is_cancelled = True
            await self.clean_download()
            self.un_register(force=True)
            if self.yt_height is not None and not asyncio.current_task().cancelling():
                return None
            raise

        except Exception as err:
            self.download_error = self.download_error or str(err) or "Download error"
            await self.clean_download()
            self.un_register()
            await logger(err)
            return None

    async def start3(self, dl, file, message, e, s):
        try:
            await self.log_download()
            await asyncio.sleep(3)
            self.qb = await sync_to_async(get_qbclient)
            self.message = e
            dl_base = str(safe_resolve_under(".", self.dl_folder or "downloads/"))
            result = await sync_to_async(
                self.qb.torrents_add,
                self.uri,
                save_path=dl_base,
                seeding_time_limit=0,
                is_paused=False,
                tags=self.id,
            )
            self.time = ttt = time.time()
            if result.lower() == "ok.":
                tor_info = await sync_to_async(self.qb.torrents_info, tag=self.id)
                if len(tor_info) == 0:
                    while True:
                        tor_info = await sync_to_async(
                            self.qb.torrents_info, tag=self.id
                        )
                        if len(tor_info) > 0:
                            break
                        elif time.time() - ttt >= 120:
                            self.download_error = "Failed to add torrent…"
                            raise Exception(self.download_error)
                        await asyncio.sleep(1)
            else:
                self.download_error = (
                    "This Torrent already added or unsupported/invalid link/file"
                )
                raise Exception(self.download_error)
            if tor_info[0].state == "metaDL":
                st = time.time()
                if e:
                    try:
                        edit_fn = getattr(e, "edit_text", getattr(e, "edit", None))
                        if edit_fn:
                            await tg_gate.execute(
                                edit_fn,
                                "`Getting torrent's metadata. Please wait…`",
                                max_retries=1,
                                max_wait=2.0,
                                raise_on_flood=False,
                            )
                    except Exception:
                        pass
                while True:
                    tor_info = await sync_to_async(self.qb.torrents.info, tag=self.id)
                    if not tor_info:
                        self.download_error = "Torrent disappeared while getting metadata…"
                        raise Exception(self.download_error)
                    if tor_info[0].state != "metaDL":
                        break
                    elif time.time() - st >= 360:
                        self.download_error = "Failed to get metadata…"
                        raise Exception(self.download_error)
                    await asyncio.sleep(1)
            if tor_info[0].state == "error":
                self.download_error = "An unknown error occurred."
                raise Exception(self.download_error)
            self.uri_gid = tor_info[0].hash
            await sync_to_async(self.qb.torrents_pause, torrent_hashes=self.uri_gid)
            file_list = await get_files_from_torrent(self.uri_gid, self.id)
            name = file_list[0] if len(file_list) == 1 else None
            self.file_name = (
                file_list[s] if s is not None else (name or tor_info[0].name)
            )
            self.path = safe_join_under(self.dl_folder or "downloads/", self.file_name)
            await self.get_dl_info()

            length = len(file_list)
            x = ""
            if s is not None:
                if s > (length - 1):
                    self.download_error = "qbittorrent: file_id not found."
                    raise Exception(self.download_error)
                for i in range(length):
                    if i != s:
                        x += str(i) + "|"
                x = x.strip("|")
            (
                await sync_to_async(
                    self.qb.torrents_file_priority,
                    torrent_hash=self.uri_gid,
                    file_ids=x,
                    priority=0,
                )
                if x
                else None
            )
            await sync_to_async(self.qb.torrents_resume, torrent_hashes=self.uri_gid)
            while True:
                download = await self.progress_for_qbit()
                if not download:
                    break
                if download.state in ("pausedUP", "stoppedUP"):
                    break
            await self.wait()
            self.un_register()
            return download

        except asyncio.CancelledError:
            self.download_error = "Download was cancelled"
            self.is_cancelled = True
            await self.clean_download()
            self.un_register(force=True)
            raise

        except Exception as err:
            self.download_error = self.download_error or str(err) or "Download error"
            await self.clean_download()
            self.un_register()
            await logger(err)
            return None

    async def progress_for_pyrogram(self, current, total, app, ud_type, message, start, slot=None):
        slot = slot if slot is not None else self.dashboard_progress
        if slot.closed:
            return
        transfer("download", self.file_name, current, total, start=start, slot=slot,
                 display_name=self.file_name)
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
                status = "downloads" + "/status.json"
                if await file_io(os.path.exists, status):
                    try:
                        async with aiofiles.open(status, mode="r") as f:
                            statusMsg = json.loads(await f.read())
                        if not statusMsg["running"]:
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
                clean_title = str(ud_type or "Downloading…").strip("`*")
                card_text = render_transfer_card(
                    title=f"⬇️ {clean_title}",
                    filename=os.path.basename(self.file_name) if self.file_name else None,
                    pct=percentage if total > 0 else None,
                    current_str=hbs(current),
                    total_str=hbs(total),
                    speed_str=hbs(speed),
                    eta_base=base_eta,
                    eta_clock=eta_clock,
                    elapsed_str=elapsed_time if elapsed_time != "" else "0 s",
                )
                try:
                    # Attach the button to the message with an inline keyboard
                    reply_markup = []
                    dl_info = _dl_info_to_html(await self.get_dl_info())
                    (
                        info_button,
                        more_button,
                        back_button,
                        cancel_button,
                    ) = self.gen_buttons()
                    if not self.dl_info:
                        reply_markup.append([cancel_button])
                        dsp = card_text
                    elif not self.display_dl_info:
                        reply_markup.extend(([info_button], [cancel_button]))
                        dsp = card_text
                    else:
                        reply_markup.extend(([more_button], [back_button], [cancel_button]))
                        dsp = dl_info
                    reply_markup = InlineKeyboardMarkup(reply_markup)
                    res = await edit_progress_message(
                        message,
                        dsp,
                        reply_markup=reply_markup,
                        max_wait=0.0 if current != total else 3.0,
                        priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                        parse_mode="html",
                        disable_preview=True,
                    )
                    if res:
                        self.message = res
                except (pyro_errors.FloodWait, getattr(pyro_errors, "FloodPremiumWait", pyro_errors.FloodWait), errors.FloodWaitError) as e:
                    wait_s = getattr(e, "value", None)
                    if wait_s is None:
                        wait_s = getattr(e, "seconds", 0)
                    await tg_gate.record_flood_wait(
                        float(wait_s),
                        method="edit",
                        chat_id=extract_chat_id(message),
                        msg_id=extract_message_id(message),
                    )
                except Exception:
                    pass
            finally:
                self._progress_editing = False

    async def progress_for_ytdlp(self, event, start, message, *, display_name=None):
        slot = self.dashboard_progress
        if slot.closed or self.is_cancelled:
            return
        downloaded = int(event.get("downloaded_bytes") or 0)
        total = int(event.get("total_bytes") or 0)
        speed = event.get("speed")
        eta_sec = event.get("eta")
        frag_idx = event.get("fragment_index")
        frag_cnt = event.get("fragment_count")
        status = str(event.get("status") or "downloading")
        shown_name = display_name or self.file_name
        transfer(
            "download",
            self.file_name or shown_name,
            downloaded,
            total,
            start=start,
            speed=speed,
            slot=slot,
            display_name=shown_name,
            fragment_index=frag_idx,
            fragment_count=frag_cnt,
        )
        if not message or tg_gate.is_flooded():
            return
        now = time.time()
        interval = float(getattr(conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
        is_final = status == "finished" or (total > 0 and downloaded >= total)
        if (now - self._last_progress_edit < interval and not is_final) or self._progress_editing:
            return
        self._progress_editing = True
        self._last_progress_edit = now
        try:
            diff = max(0.0, now - start)
            pct = (downloaded * 100.0 / total) if total > 0 else None
            if speed is None and diff > 0:
                speed = downloaded / diff
            if eta_sec is None and speed and total > downloaded:
                eta_sec = int((total - downloaded) / speed)
            base_eta, eta_clock = format_eta_value(eta_sec)
            src_line = f"via yt-dlp · Frag {int(frag_idx)}/{int(frag_cnt)}" if (frag_idx is not None and frag_cnt) else "via yt-dlp"
            card_text = render_transfer_card(
                title="⬇️ Downloading",
                filename=os.path.basename(shown_name) if shown_name else None,
                source_line=src_line,
                pct=pct,
                current_str=hbs(downloaded),
                total_str=hbs(total) if total > 0 else "Unknown",
                speed_str=hbs(speed) if speed else "—",
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=time_formatter(diff) or "0 s",
            )
            _, _, _, cancel_button = self.gen_buttons()
            res = await edit_progress_message(
                message,
                card_text,
                reply_markup=InlineKeyboardMarkup([[cancel_button]]),
                max_wait=0.0 if not is_final else 3.0,
                priority=tg_gate.PRIORITY_P3_PROGRESS if not is_final else tg_gate.PRIORITY_P1_IMPORTANT,
                parse_mode="html",
                disable_preview=True,
            )
            if res:
                self.message = res
        except (pyro_errors.FloodWait, getattr(pyro_errors, "FloodPremiumWait", pyro_errors.FloodWait), errors.FloodWaitError) as exc:
            wait_s = getattr(exc, "value", None)
            if wait_s is None:
                wait_s = getattr(exc, "seconds", 0)
            await tg_gate.record_flood_wait(
                float(wait_s),
                method="edit",
                chat_id=extract_chat_id(message),
                msg_id=extract_message_id(message),
            )
        except Exception:
            pass
        finally:
            self._progress_editing = False

    async def progress_for_aria2(self, download, start, message, silent=False):
        try:
            download = await sync_to_async(lambda: download.live)
            if download.followed_by_ids:
                gid = download.followed_by_ids[0]
                try:
                    download = await sync_to_async(self.aria2.get_download, gid)
                except Exception as _exc:
                    log(_exc)
            if download.status == "error" or self.is_cancelled:
                if download.status == "error":
                    self.download_error = (
                        "E" + download.error_code + ": " + download.error_message
                    )
                download = None
                return await self.clean_download()

            ud_type = "`Download Pending…`"
            if not download.name.endswith(".torrent"):
                self.file_name = download.name
                self.path = safe_join_under(self.dl_folder or "downloads/", self.file_name)
                ud_type = f"**Downloading:**\n`{download.name}`"
                ud_type += "\n**via:** "
                if download.is_torrent:
                    ud_type += "Torrent."
                else:
                    ud_type += "Direct Link."
            remaining_size = download.total_length - download.completed_length
            total = download.total_length
            current = download.completed_length
            speed = download.download_speed
            transfer("download", self.file_name, current, total, speed=speed, slot=self.dashboard_progress,
                     display_name=self.file_name)
            now = time.time()
            diff = now - start

            if conf.ADL_TIMEOUT and (diff >= conf.ADL_TIMEOUT):
                download = None
                return await self.download_timeout()

            raw_eta = getattr(download, "eta", None)
            eta_sec = None
            if hasattr(raw_eta, "total_seconds"):
                try:
                    raw_s = float(raw_eta.total_seconds())
                    if raw_s >= 0 and (total <= 0 or raw_s < 8640000):
                        eta_sec = int(raw_s)
                except (TypeError, ValueError):
                    eta_sec = None
            elif isinstance(raw_eta, (int, float)) and 0 <= raw_eta < 8640000:
                eta_sec = int(raw_eta)
            elif download.completed_length and download.download_speed and total > current:
                eta_sec = int(
                    (download.total_length - download.completed_length)
                    / download.download_speed
                )
            base_eta, eta_clock = format_eta_value(eta_sec)

            src_desc = None
            disp_name = None
            if not download.name.endswith(".torrent"):
                disp_name = download.name
                src_desc = "via Torrent" if download.is_torrent else "via Direct Link"
            card_text = render_transfer_card(
                title="⬇️ Downloading" if disp_name else "⬇️ Download Pending…",
                filename=disp_name,
                source_line=src_desc,
                pct=download.progress if total > 0 else None,
                current_str=str(value_check(hbs(current))),
                total_str=str(value_check(hbs(total))),
                speed_str=str(value_check(hbs(speed))),
                remaining_str=str(value_check(hbs(remaining_size))),
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=time_formatter(diff),
            )
            if silent:
                await asyncio.sleep(10)
                return download
            dsp = card_text
            reply_markup = None
            try:
                reply_markup = []
                dl_info = _dl_info_to_html(await self.get_dl_info())
                (
                    info_button,
                    more_button,
                    back_button,
                    cancel_button,
                ) = self.gen_buttons()
                if not self.dl_info:
                    reply_markup.append([cancel_button])
                    dsp = card_text
                elif not self.display_dl_info:
                    reply_markup.extend(([info_button], [cancel_button]))
                    dsp = card_text
                else:
                    reply_markup.extend(([more_button], [back_button], [cancel_button]))
                    dsp = dl_info
                reply_markup = InlineKeyboardMarkup(reply_markup)
            except Exception as exc:
                reply_markup = None
                await logger(exc)
            if not message:
                await asyncio.sleep(10)
                return download
            res = await edit_progress_message(
                message,
                dsp,
                reply_markup=reply_markup,
                max_wait=1.0,
                parse_mode="html",
                disable_preview=True,
            )
            if res:
                self.message = res

            await asyncio.sleep(10)

        except pyro_errors.BadRequest:
            await asyncio.sleep(10)

        except (pyro_errors.FloodWait, getattr(pyro_errors, "FloodPremiumWait", pyro_errors.FloodWait)) as e:
            await tg_gate.record_flood_wait(
                e.value,
                method="edit",
                chat_id=extract_chat_id(message),
                msg_id=extract_message_id(message),
            )
            await asyncio.sleep(e.value + 1)

        except Exception as e:
            self.download_error = str(e)
            await logger(e)
            download = await self.clean_download()

        return download

    async def progress_for_qbit(self):
        download = None
        try:
            download = await sync_to_async(self.qb.torrents_info, tag=self.id)
            download = download[0]
            if self.is_cancelled:
                download = None
                return await self.clean_download()
            ud_type = "`..................`"
            if download.state in ("pausedUP", "stoppedUP"):
                return download
            elif download.state == "checkingResumeData":
                ud_type = "`Starting Download…`"
            elif download.state == "stalledDL":
                ud_type = "`Download stalled…`"
            elif download.state == "downloading":
                file_name = (os.path.split(self.file_name))[1]
                ud_type = f"**Downloading:**\n`{file_name}`"
                ud_type += "\n**via:** Torrent."
            else:
                await logger(e=download.state)
            total = download.size
            current = download.completed
            speed = download.dlspeed
            transfer("download", self.file_name, current, total, speed=speed, slot=self.dashboard_progress,
                     display_name=self.file_name)
            remaining = total - current
            now = time.time()
            start = self.time or now
            diff = now - start
            raw_eta = getattr(download, "eta", None)
            eta_sec = (
                int(raw_eta)
                if isinstance(raw_eta, (int, float)) and 0 <= raw_eta < 8640000
                else None
            )
            base_eta, eta_clock = format_eta_value(eta_sec)
            d_progress = (current / total) * 100 if total > 0 else 0

            if conf.QDL_TIMEOUT and (diff >= conf.QDL_TIMEOUT):
                download = None
                return await self.download_timeout()

            if download.state == "downloading" and self.file_name:
                q_title = "⬇️ Downloading"
                q_name = os.path.split(self.file_name)[1]
                q_src = "via Torrent"
            else:
                q_title = f"⬇️ {ud_type.strip('`')}"
                q_name = None
                q_src = None
            card_text = render_transfer_card(
                title=q_title,
                filename=q_name,
                source_line=q_src,
                pct=d_progress if total > 0 else None,
                current_str=str(value_check(hbs(current))),
                total_str=str(value_check(hbs(total))),
                speed_str=str(value_check(hbs(speed))),
                remaining_str=str(value_check(hbs(remaining))),
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=time_formatter(diff),
            )
            dsp = card_text
            reply_markup = None
            try:
                reply_markup = []
                dl_info = _dl_info_to_html(await self.get_dl_info())
                (
                    info_button,
                    more_button,
                    back_button,
                    cancel_button,
                ) = self.gen_buttons()
                if not self.dl_info:
                    reply_markup.append([cancel_button])
                    dsp = card_text
                elif not self.display_dl_info:
                    reply_markup.extend(([info_button], [cancel_button]))
                    dsp = card_text
                else:
                    reply_markup.extend(([more_button], [back_button], [cancel_button]))
                    dsp = dl_info
                reply_markup = InlineKeyboardMarkup(reply_markup)
            except Exception as exc:
                reply_markup = None
                await logger(exc)
            if not self.message:
                await asyncio.sleep(10)
                return download
            res = await edit_progress_message(
                self.message,
                dsp,
                reply_markup=reply_markup,
                max_wait=1.0,
                parse_mode="html",
                disable_preview=True,
            )
            if res:
                self.message = res

            await asyncio.sleep(10)

        except pyro_errors.BadRequest:
            await asyncio.sleep(10)

        except (pyro_errors.FloodWait, getattr(pyro_errors, "FloodPremiumWait", pyro_errors.FloodWait)) as e:
            await tg_gate.record_flood_wait(
                e.value,
                method="edit",
                chat_id=extract_chat_id(self.message),
                msg_id=extract_message_id(self.message),
            )
            await asyncio.sleep(e.value + 1)

        except Exception as e:
            self.download_error = str(e)
            await logger(e)
            download = await self.clean_download()

        return download

    def register(self):
        if self.dashboard_progress.closed:
            self.dashboard_progress = TransferSlot()
        try:
            code(self, index=self.id)
            if self.lc:
                lc_cid = extract_chat_id(self.lc)
                lc_mid = extract_message_id(self.lc)
                if lc_cid and lc_mid:
                    self.log_id = f"{lc_cid}:{lc_mid}"
                    code(self, index=self.log_id)
        except Exception as _exc:
            log(_exc)

    def un_register(self, force=False):
        finish_transfer("download", getattr(self, "dashboard_progress", None),
                        keep_complete=not self.is_cancelled and not self.download_error)
        if (self.dl_info and conf.COMP_MODE) and not force:
            return
        try:
            decode(self.id, pop=True)
            if self.log_id:
                decode(self.log_id, pop=True)
        except Exception as _exc:
            log(_exc)

    async def clean_download(self):
        try:
            if self.qbit:
                await rm_torrent_file(self.uri_gid, qb=self.qb)
                await rm_torrent_tag(self.id, qb=self.qb)
            elif self.yt_height is not None:
                if self.path:
                    await asyncio.to_thread(s_remove, self.path)
            elif self.uri and self.uri_gid:
                await sync_to_async(rm_leech_file, self.uri_gid)
            else:
                if self.path:
                    await sync_to_async(s_remove, self.path, f"{self.path}.temp", f"{self.path}.part")
        except Exception as _exc:
            log(_exc)

    async def download_timeout(self):
        try:
            self.download_error = "E28: Download took longer than the specified time limit and has therefore been cancelled!"
            await self.clean_download()
        except Exception as _exc:
            log(_exc)

    async def wait(self):
        if (
            self.message
            and self.display_dl_info
            and self.pause_on_dl_info
            and self.dl_info
        ):
            msg = "been completed." if not self.is_cancelled else "been cancelled!"
            msg = "ran into errors!" if self.download_error else msg
            reply_markup = []
            (
                info_button,
                more_button,
                back_button,
                cancel_button,
            ) = self.gen_buttons()
            reply_markup.extend(([more_button], [back_button]))
            reply_markup = InlineKeyboardMarkup(reply_markup)
            base_text = ""
            raw_msg_text = getattr(self.message, "text", None)
            if raw_msg_text is not None:
                base_text = getattr(raw_msg_text, "markdown", None) or str(raw_msg_text)
            edit_ok = False
            try:
                res = await tg_gate.execute(
                    self.message.edit,
                    base_text + f"\n\n`Download has {msg}\n"
                    "To continue click back.`",
                    reply_markup=reply_markup,
                    max_retries=1,
                    max_wait=3.0,
                    raise_on_flood=False,
                )
                edit_ok = res is not None
            except Exception:
                edit_ok = False
            if not edit_ok:
                self.display_dl_info = False
                return
        deadline = time.monotonic() + 120.0
        while self.dl_info and self.display_dl_info and self.pause_on_dl_info:
            if time.monotonic() >= deadline:
                self.display_dl_info = False
                break
            await asyncio.sleep(5)
