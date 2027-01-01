"""Implementation for download dispatch."""

from bot.utils import transfer_watchdog
from . import download as facade


class Dispatch:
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
        self.host_cooldown_deferred = False
        self.file_name = None
        self.resolved_meta: dict[str, facade.Any] = {}
        self.content_disposition: str | None = None
        self.dashboard_progress = facade.TransferSlot()
        self.message = None
        self.dl_folder = folder
        self.id = _id
        self.yt_height = None
        self.uri = facade.replace_proxy(uri)
        self.uri_gid = None
        self.lc = lc
        self.lm = None
        self.log_id = None
        self._sender = None
        self.time = None
        self._last_progress_edit = 0.0
        self._progress_editing = False
        self.aria2 = facade.get_aria2()
        self.path = None
        self.qb = None
        self.qbit = qbit
        self.unfin_str = facade.conf.UN_FINISHED_PROGRESS_STR
        self.display_dl_info = facade._bot.display_additional_dl_info
        self._cached_dl_info = None
        self._cached_dl_filename = None
        if facade.conf.PAUSE_ON_DL_INFO:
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
                self._cached_dl_info = await facade.parse_dl(self.file_name)
                self._cached_dl_filename = self.file_name
            except Exception:
                self._cached_dl_info = None
                self._cached_dl_filename = self.file_name
        return self._cached_dl_info or ""

    def __str__(self):
        return "#wip"

    def gen_buttons(self):
        # Create a styled "Cancel" button
        cancel_button = facade._styled_ikb("❌ Cancel Download", self.callback_data, "danger")
        if self.dl_info:
            # Create an "info" button
            info_button = facade._styled_ikb("ℹ️ Info", self.callback_data_i, "primary")
            # Create a "more" button
            more_button = facade._styled_ikb("More…", "more 0")
            # create "back" button
            back_button = facade._styled_ikb("↩️ Back", self.callback_data_b)
        else:
            info_button, more_button, back_button = None, None, None
        return info_button, more_button, back_button, cancel_button

    async def log_download(self):
        if self.lc:
            try:
                cancel_button = facade._styled_ikb("❌ CANCEL DOWNLOAD", self.callback_data, "danger")
                more_button = facade._styled_ikb("ℹ️ Info", "more 1", "primary")
                reply_markup = facade.InlineKeyboardMarkup([[more_button], [cancel_button]])
                dl_info = facade._dl_info_to_html(await self.get_dl_info())
                msg = "Currently downloading a video"
                if self.uri:
                    msg += " from a link"
                message = self.lm
                if message is None:
                    if getattr(self.lc, "_client", None) is facade.pyro or (
                        hasattr(self.lc, "edit_text") and hasattr(self.lc, "edit")
                    ):
                        message = self.lc
                    else:
                        try:
                            lc_cid = facade.extract_chat_id(self.lc)
                            lc_mid = facade.extract_message_id(self.lc)
                            if lc_cid is not None and lc_mid is not None:
                                message = await facade.asyncio.wait_for(
                                    facade.pyro.get_messages(lc_cid, lc_mid),
                                    timeout=6,
                                )
                        except Exception:
                            pass
                if not self._sender:
                    try:
                        self._sender = await facade.tg_gate.get_cached_user(facade.pyro, self.sender)
                    except Exception:
                        pass
                sender_mention = (
                    self._sender.mention(style="html")
                    if self._sender and hasattr(self._sender, "mention")
                    else f"User <code>{facade.html_escape(self.sender)}</code>"
                )
                if message:
                    await facade.tg_gate.execute(
                        message.edit,
                        f"<b>⬇️ {facade.html_escape(msg)}</b> sent by {sender_mention}\n" + dl_info,
                        reply_markup=reply_markup,
                        parse_mode=facade.normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                        max_retries=1,
                        max_wait=5.0,
                        raise_on_flood=False,
                    )
                    self.lm = message
            except Exception as _exc:
                await facade.logger(_exc)

    async def start(self, dl, file, message="", e="", select=None, attempt=1):
        self.host_cooldown_deferred = False
        self.file_name = dl
        self.workspace_root=facade.os.path.abspath(self.dl_folder or "downloads")
        self.register()
        # Telegram's precise media metadata is available before the first
        # progress callback. Never use stale Queue estimates or URL/torrent
        # sizes from another transfer to populate this slot.
        self.dashboard_progress.expected_bytes = (
            facade.telegram_media_size(message if message else file) if not (self.qbit or self.uri) else None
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
                        self.path = dl = facade.safe_join_under(base_folder, orig_dl)
                    except ValueError as path_err:
                        self.download_error = f"Unsafe download path rejected: {path_err}"
                        facade.LOGS.warning(f"[download] {self.download_error}")
                        await self.clean_download()
                        self.un_register()
                        return None
                elif not hasattr(self, "path") or not self.path:
                    self.path = dl

                # Determine the target object: message or file
                target = message if message else file
                is_valid, media_type, error_reason = facade.validate_pyrogram_media(target)
                if not is_valid:
                    chat_info = f"chat={getattr(e, 'chat_id', 'unknown')}" if e else ""
                    msg_info = f"msg={getattr(target, 'id', 'unknown')}" if hasattr(target, "id") else ""
                    facade.LOGS.error(
                        f"[download] Invalid Telegram media target | "
                        f"job={self.id} | {chat_info} | {msg_info} | "
                        f"type={media_type} | reason={error_reason}"
                    )
                    self.download_error = f"Invalid Telegram media: {error_reason}"
                    if e:
                        try:
                            await facade.tg_gate.execute(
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

                dl_snap = facade.tg_gate.media_gate.snapshot_aimd_counters()
                dl_t0 = facade.time.monotonic()
                self.time = ttt = facade.time.time()
                dashboard_slot = self.dashboard_progress
                if message and hasattr(message, "media") and message.media:
                    media_type_str = str(message.media)
                    if "DOCUMENT" in media_type_str:
                        media_mssg = "Downloading a file…"
                    else:
                        media_mssg = "Downloading a video…"
                    if e:
                        try:
                            await facade.edit_message(
                                e,
                                f"<b>⬇️ {facade.html_escape(media_mssg)}</b>",
                                force=True,
                                min_interval=0.0,
                                parse_mode="html",
                            )
                        except Exception:
                            pass
                    facade.LOGS.info(f"[download] Starting Telegram media download | file={facade.os.path.basename(dl)} | type={media_type}")
                    async with facade.tg_gate.media_download_slot(), transfer_watchdog.watch():
                        dl_t0 = facade.time.monotonic()
                        dl_snap = facade.tg_gate.media_gate.snapshot_aimd_counters()
                        download_task = await facade.pyro.download_media(
                            message=target,
                            file_name=dl,
                            progress=self.progress_for_pyrogram,
                            progress_args=(facade.pyro, media_mssg, e, ttt, dashboard_slot),
                        )
                else:
                    facade.LOGS.info(f"[download] Starting Telegram media download from file object | file={facade.os.path.basename(dl)} | type={media_type}")
                    async with facade.tg_gate.media_download_slot(), transfer_watchdog.watch():
                        dl_t0 = facade.time.monotonic()
                        dl_snap = facade.tg_gate.media_gate.snapshot_aimd_counters()
                        download_task = await facade.pyro.download_media(
                            message=target,
                            file_name=dl,
                            progress=self.progress_for_pyrogram,
                            progress_args=(facade.pyro, "Downloading a file…", e, ttt, dashboard_slot),
                        )
                dl_elapsed = facade.time.monotonic() - dl_t0
                if self.is_cancelled:
                    facade.LOGS.info(f"[download] Download cancelled by user | file={facade.os.path.basename(dl)}")
                    await self.clean_download()
                    self.un_register()
                    return None
                if not download_task or not await facade.file_io(facade.file_exists, download_task) or await facade.file_io(facade.os.path.getsize, download_task) == 0:
                    if not self.is_cancelled:
                        self.download_error = self.download_error or "Telegram download failed or timed out."
                    facade.LOGS.warning(f"[download] Download incomplete or empty | file={facade.os.path.basename(dl)} | error={self.download_error}")
                    await self.clean_download()
                    self.un_register()
                    return None
                dl_size = await facade.file_io(facade.os.path.getsize, download_task)
                facade.tg_gate.media_gate.log_download_complete(
                    facade.os.path.basename(download_task), dl_size, dl_elapsed, dl_snap
                )
                facade.LOGS.info(f"[download] Telegram media download complete | file={facade.os.path.basename(dl)} | size={facade.hbs(dl_size)}")
                await self.wait()
                if self.is_cancelled:
                    await self.clean_download()
                self.un_register()
                return download_task

            except facade.pyro_errors.BadRequest as err:
                self.download_error = f"Telegram BadRequest: {err}"
                facade.LOGS.warning(f"[download] BadRequest from Telegram API: {err}")
                await self.clean_download()
                self.un_register()
                await facade.logger(err)
                return None

            except facade.pyro_errors.FloodWait as err:
                wait_sec = float(err.value)
                await facade.tg_gate.record_flood_wait(wait_sec, method="download_media")
                facade.LOGS.warning(f"[download] FloodWait during download: wait={wait_sec}s attempt={curr_attempt}/{max_attempts}")
                if wait_sec > 30.0 or curr_attempt >= max_attempts:
                    self.download_error = f"Telegram FloodWait of {wait_sec:.0f}s exceeded threshold"
                    await self.clean_download()
                    self.un_register()
                    return None
                if e:
                    try:
                        await facade.tg_gate.execute(
                            e.edit,
                            f"`Failed: FloodWait error {facade.enmoji2()}\nRetrying in {wait_sec + 1:.0f}s…`",
                            max_retries=1,
                            max_wait=3.0,
                            raise_on_flood=False,
                        )
                    except Exception:
                        pass
                try:
                    await facade.asyncio.sleep(wait_sec + 1)
                except facade.asyncio.CancelledError:
                    await self.clean_download()
                    self.un_register(force=True)
                    raise
                curr_attempt += 1
                continue

            except facade.asyncio.CancelledError:
                facade.LOGS.info(f"[download] Download task cancelled | file={facade.os.path.basename(str(dl or self.path or ''))}")
                await self.clean_download()
                self.un_register(force=True)
                raise

            except (TimeoutError, ConnectionError, OSError) as err:
                if self.is_cancelled:
                    facade.LOGS.info(
                        f"[download] Download cancelled during transient {type(err).__name__} | "
                        f"file={facade.os.path.basename(str(dl or self.path or ''))}"
                    )
                    await self.clean_download()
                    self.un_register(force=True)
                    return None
                if curr_attempt < max_attempts:
                    backoff = min(2.0 * curr_attempt, 6.0)
                    facade.LOGS.warning(
                        f"[download] Transient {type(err).__name__} during download: {err} "
                        f"| attempt={curr_attempt}/{max_attempts} | retrying in {backoff:.1f}s"
                    )
                    await self.clean_download()
                    try:
                        await facade.asyncio.sleep(backoff)
                    except facade.asyncio.CancelledError:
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
                facade.LOGS.error(
                    f"[download] Transient download error exhausted after "
                    f"{curr_attempt}/{max_attempts} attempts: {type(err).__name__}: {err}"
                )
                await self.clean_download()
                self.un_register()
                await facade.logger(err)
                return None

            except Exception as err:
                self.download_error = self.download_error or str(err) or "Download error"
                facade.LOGS.error(f"[download] Unexpected download error: {type(err).__name__}: {err}")
                await self.clean_download()
                self.un_register()
                await facade.logger(err)
                return None

        await self.clean_download()
        self.un_register()
        return None

    async def start3(self, dl, file, message, e, s):
        from bot.utils.source_session_manager import (
            is_queue_meta_auth_required,
            source_sessions,
        )

        job_qid = getattr(self, "queue_id", None)
        qmeta = facade._bot.queue_meta.get(job_qid) if job_qid is not None else None
        if (
            getattr(self, "auth_required_meta", None)
            or is_queue_meta_auth_required(qmeta)
            or source_sessions.is_queue_job_restricted(job_qid)
        ):
            self.download_error = "authorization_required"
            raise PermissionError("authorization_required")
        try:
            await self.log_download()
            await facade.asyncio.sleep(3)
            self.qb = await facade.sync_to_async(facade.get_qbclient)
            self.message = e
            dl_base = str(facade.safe_resolve_under(".", self.dl_folder or "downloads/"))
            result = await facade.sync_to_async(
                self.qb.torrents_add,
                self.uri,
                save_path=dl_base,
                seeding_time_limit=0,
                is_paused=False,
                tags=self.id,
            )
            self.time = ttt = facade.time.time()
            if result.lower() == "ok.":
                tor_info = await facade.sync_to_async(self.qb.torrents_info, tag=self.id)
                if len(tor_info) == 0:
                    while True:
                        tor_info = await facade.sync_to_async(
                            self.qb.torrents_info, tag=self.id
                        )
                        if len(tor_info) > 0:
                            break
                        elif facade.time.time() - ttt >= 120:
                            self.download_error = "Failed to add torrent…"
                            raise Exception(self.download_error)
                        await facade.asyncio.sleep(1)
            else:
                self.download_error = (
                    "This Torrent already added or unsupported/invalid link/file"
                )
                raise Exception(self.download_error)
            if tor_info[0].state == "metaDL":
                st = facade.time.time()
                if e:
                    try:
                        edit_fn = getattr(e, "edit_text", getattr(e, "edit", None))
                        if edit_fn:
                            await facade.tg_gate.execute(
                                edit_fn,
                                "`Getting torrent's metadata. Please wait…`",
                                max_retries=1,
                                max_wait=2.0,
                                raise_on_flood=False,
                            )
                    except Exception:
                        pass
                while True:
                    tor_info = await facade.sync_to_async(self.qb.torrents.info, tag=self.id)
                    if not tor_info:
                        self.download_error = "Torrent disappeared while getting metadata…"
                        raise Exception(self.download_error)
                    if tor_info[0].state != "metaDL":
                        break
                    elif facade.time.time() - st >= 360:
                        self.download_error = "Failed to get metadata…"
                        raise Exception(self.download_error)
                    await facade.asyncio.sleep(1)
            if tor_info[0].state == "error":
                self.download_error = "An unknown error occurred."
                raise Exception(self.download_error)
            self.uri_gid = tor_info[0].hash
            await facade.sync_to_async(self.qb.torrents_pause, torrent_hashes=self.uri_gid)
            file_list = await facade.get_files_from_torrent(self.uri_gid, self.id)
            name = file_list[0] if len(file_list) == 1 else None
            self.file_name = (
                file_list[s] if s is not None else (name or tor_info[0].name)
            )
            self.path = facade.safe_join_under(self.dl_folder or "downloads/", self.file_name)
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
                await facade.sync_to_async(
                    self.qb.torrents_file_priority,
                    torrent_hash=self.uri_gid,
                    file_ids=x,
                    priority=0,
                )
                if x
                else None
            )
            await facade.sync_to_async(self.qb.torrents_resume, torrent_hashes=self.uri_gid)
            while True:
                download = await self.progress_for_qbit()
                if not download:
                    break
                if download.state in ("pausedUP", "stoppedUP"):
                    break
            await self.wait()
            self.un_register()
            return download

        except facade.asyncio.CancelledError:
            self.download_error = "Download was cancelled"
            self.is_cancelled = True
            await self.clean_download()
            self.un_register(force=True)
            raise

        except Exception as err:
            self.download_error = self.download_error or str(err) or "Download error"
            await self.clean_download()
            self.un_register()
            await facade.logger(err)
            return None

    def register(self):
        if self.dashboard_progress.closed:
            self.dashboard_progress = facade.TransferSlot()
        try:
            facade.code(self, index=self.id)
            if self.lc:
                lc_cid = facade.extract_chat_id(self.lc)
                lc_mid = facade.extract_message_id(self.lc)
                if lc_cid and lc_mid:
                    self.log_id = f"{lc_cid}:{lc_mid}"
                    facade.code(self, index=self.log_id)
        except Exception as _exc:
            facade.log(_exc)

    def un_register(self, force=False):
        facade.finish_transfer("download", getattr(self, "dashboard_progress", None),
                        keep_complete=not self.is_cancelled and not self.download_error)
        if (self.dl_info and facade.conf.COMP_MODE) and not force:
            return
        try:
            facade.decode(self.id, pop=True)
            if self.log_id:
                facade.decode(self.log_id, pop=True)
        except Exception as _exc:
            facade.log(_exc)

    async def clean_download(self):
        try:
            if self.qbit:
                await facade.rm_torrent_file(self.uri_gid, qb=self.qb)
                await facade.rm_torrent_tag(self.id, qb=self.qb)
            elif self.yt_height is not None:
                if self.path:
                    await facade.asyncio.to_thread(facade.s_remove, self.path)
            elif self.uri and self.uri_gid:
                await facade.sync_to_async(facade.rm_leech_file, self.uri_gid)
            else:
                if self.path:
                    await facade.sync_to_async(facade.s_remove, self.path, f"{self.path}.temp", f"{self.path}.part")
        except Exception as _exc:
            facade.log(_exc)

    async def download_timeout(self):
        try:
            self.download_error = "E28: Download took longer than the specified time limit and has therefore been cancelled!"
            await self.clean_download()
        except Exception as _exc:
            facade.log(_exc)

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
            reply_markup = facade.InlineKeyboardMarkup(reply_markup)
            base_text = ""
            raw_msg_text = getattr(self.message, "text", None)
            if raw_msg_text is not None:
                base_text = getattr(raw_msg_text, "markdown", None) or str(raw_msg_text)
            edit_ok = False
            try:
                res = await facade.tg_gate.execute(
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
        deadline = facade.time.monotonic() + 120.0
        while self.dl_info and self.display_dl_info and self.pause_on_dl_info:
            if facade.time.monotonic() >= deadline:
                self.display_dl_info = False
                break
            await facade.asyncio.sleep(5)
