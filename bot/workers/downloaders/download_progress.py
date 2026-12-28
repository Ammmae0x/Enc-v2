"""Implementation for download progress."""

from bot.utils import transfer_watchdog
from . import download as facade


class TransferProgress:
    async def progress_for_pyrogram(self, current, total, app, ud_type, message, start, slot=None):
        transfer_watchdog.advance(current, total)
        slot = slot if slot is not None else self.dashboard_progress
        if slot.closed:
            return
        facade.transfer("download", self.file_name, current, total, start=start, slot=slot,
                 display_name=self.file_name)
        if self.is_cancelled:
            app.stop_transmission()
            return
        if not message or facade.tg_gate.is_flooded():
            return
        now = facade.time.time()
        diff = now - start

        interval = float(getattr(facade.conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
        if (now - self._last_progress_edit >= interval or current == total) and not self._progress_editing:
            self._progress_editing = True
            self._last_progress_edit = now
            try:
                percentage = current * 100 / total if total > 0 else 0
                status = "downloads" + "/status.json"
                if await facade.file_io(facade.os.path.exists, status):
                    try:
                        async with facade.aiofiles.open(status, mode="r") as f:
                            statusMsg = facade.json.loads(await f.read())
                        if not statusMsg["running"]:
                            app.stop_transmission()
                    except Exception:
                        pass
                elapsed_time = facade.time_formatter(diff)
                speed = current / diff if diff > 0 else 0
                eta_sec = (
                    int((total - current) / speed)
                    if (speed > 0 and total > current)
                    else (0 if total > 0 and current >= total else None)
                )
                base_eta, eta_clock = facade.format_eta_value(eta_sec)
                clean_title = str(ud_type or "Downloading…").strip("`*")
                card_text = facade.render_transfer_card(
                    title=f"⬇️ {clean_title}",
                    filename=facade.os.path.basename(self.file_name) if self.file_name else None,
                    pct=percentage if total > 0 else None,
                    current_str=facade.hbs(current),
                    total_str=facade.hbs(total),
                    speed_str=facade.hbs(speed),
                    eta_base=base_eta,
                    eta_clock=eta_clock,
                    elapsed_str=elapsed_time if elapsed_time != "" else "0 s",
                )
                try:
                    # Attach the button to the message with an inline keyboard
                    reply_markup = []
                    dl_info = facade._dl_info_to_html(await self.get_dl_info())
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
                    reply_markup = facade.InlineKeyboardMarkup(reply_markup)
                    res = await facade.edit_progress_message(
                        message,
                        dsp,
                        reply_markup=reply_markup,
                        max_wait=0.0 if current != total else 3.0,
                        priority=facade.tg_gate.PRIORITY_P3_PROGRESS if current != total else facade.tg_gate.PRIORITY_P1_IMPORTANT,
                        parse_mode="html",
                        disable_preview=True,
                    )
                    if res:
                        self.message = res
                except (facade.pyro_errors.FloodWait, getattr(facade.pyro_errors, "FloodPremiumWait", facade.pyro_errors.FloodWait), facade.errors.FloodWaitError) as e:
                    wait_s = getattr(e, "value", None)
                    if wait_s is None:
                        wait_s = getattr(e, "seconds", 0)
                    await facade.tg_gate.record_flood_wait(
                        float(wait_s),
                        method="edit",
                        chat_id=facade.extract_chat_id(message),
                        msg_id=facade.extract_message_id(message),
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
        facade.transfer(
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
        if not message or facade.tg_gate.is_flooded():
            return
        now = facade.time.time()
        interval = float(getattr(facade.conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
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
            base_eta, eta_clock = facade.format_eta_value(eta_sec)
            src_line = f"via yt-dlp · Frag {int(frag_idx)}/{int(frag_cnt)}" if (frag_idx is not None and frag_cnt) else "via yt-dlp"
            card_text = facade.render_transfer_card(
                title="⬇️ Downloading",
                filename=facade.os.path.basename(shown_name) if shown_name else None,
                source_line=src_line,
                pct=pct,
                current_str=facade.hbs(downloaded),
                total_str=facade.hbs(total) if total > 0 else "Unknown",
                speed_str=facade.hbs(speed) if speed else "—",
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=facade.time_formatter(diff) or "0 s",
            )
            _, _, _, cancel_button = self.gen_buttons()
            res = await facade.edit_progress_message(
                message,
                card_text,
                reply_markup=facade.InlineKeyboardMarkup([[cancel_button]]),
                max_wait=0.0 if not is_final else 3.0,
                priority=facade.tg_gate.PRIORITY_P3_PROGRESS if not is_final else facade.tg_gate.PRIORITY_P1_IMPORTANT,
                parse_mode="html",
                disable_preview=True,
            )
            if res:
                self.message = res
        except (facade.pyro_errors.FloodWait, getattr(facade.pyro_errors, "FloodPremiumWait", facade.pyro_errors.FloodWait), facade.errors.FloodWaitError) as exc:
            wait_s = getattr(exc, "value", None)
            if wait_s is None:
                wait_s = getattr(exc, "seconds", 0)
            await facade.tg_gate.record_flood_wait(
                float(wait_s),
                method="edit",
                chat_id=facade.extract_chat_id(message),
                msg_id=facade.extract_message_id(message),
            )
        except Exception:
            pass
        finally:
            self._progress_editing = False

    async def progress_for_aria2(self, download, start, message, silent=False):
        try:
            download = await facade.sync_to_async(lambda: download.live)
            if download.followed_by_ids:
                gid = download.followed_by_ids[0]
                try:
                    download = await facade.sync_to_async(self.aria2.get_download, gid)
                except Exception as _exc:
                    facade.log(_exc)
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
                self.path = facade.safe_join_under(self.dl_folder or "downloads/", self.file_name)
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
            facade.transfer("download", self.file_name, current, total, speed=speed, slot=self.dashboard_progress,
                     display_name=self.file_name)
            now = facade.time.time()
            diff = now - start

            if facade.conf.ADL_TIMEOUT and (diff >= facade.conf.ADL_TIMEOUT):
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
            base_eta, eta_clock = facade.format_eta_value(eta_sec)

            src_desc = None
            disp_name = None
            if not download.name.endswith(".torrent"):
                disp_name = download.name
                src_desc = "via Torrent" if download.is_torrent else "via Direct Link"
            card_text = facade.render_transfer_card(
                title="⬇️ Downloading" if disp_name else "⬇️ Download Pending…",
                filename=disp_name,
                source_line=src_desc,
                pct=download.progress if total > 0 else None,
                current_str=str(facade.value_check(facade.hbs(current))),
                total_str=str(facade.value_check(facade.hbs(total))),
                speed_str=str(facade.value_check(facade.hbs(speed))),
                remaining_str=str(facade.value_check(facade.hbs(remaining_size))),
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=facade.time_formatter(diff),
            )
            if silent:
                await facade.asyncio.sleep(10)
                return download
            dsp = card_text
            reply_markup = None
            try:
                reply_markup = []
                dl_info = facade._dl_info_to_html(await self.get_dl_info())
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
                reply_markup = facade.InlineKeyboardMarkup(reply_markup)
            except Exception as exc:
                reply_markup = None
                await facade.logger(exc)
            if not message:
                await facade.asyncio.sleep(10)
                return download
            res = await facade.edit_progress_message(
                message,
                dsp,
                reply_markup=reply_markup,
                max_wait=1.0,
                parse_mode="html",
                disable_preview=True,
            )
            if res:
                self.message = res

            await facade.asyncio.sleep(10)

        except facade.pyro_errors.BadRequest:
            await facade.asyncio.sleep(10)

        except (facade.pyro_errors.FloodWait, getattr(facade.pyro_errors, "FloodPremiumWait", facade.pyro_errors.FloodWait)) as e:
            await facade.tg_gate.record_flood_wait(
                e.value,
                method="edit",
                chat_id=facade.extract_chat_id(message),
                msg_id=facade.extract_message_id(message),
            )
            await facade.asyncio.sleep(e.value + 1)

        except Exception as e:
            self.download_error = str(e)
            await facade.logger(e)
            download = await self.clean_download()

        return download

    async def progress_for_qbit(self):
        download = None
        try:
            download = await facade.sync_to_async(self.qb.torrents_info, tag=self.id)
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
                file_name = (facade.os.path.split(self.file_name))[1]
                ud_type = f"**Downloading:**\n`{file_name}`"
                ud_type += "\n**via:** Torrent."
            else:
                await facade.logger(e=download.state)
            total = download.size
            current = download.completed
            speed = download.dlspeed
            facade.transfer("download", self.file_name, current, total, speed=speed, slot=self.dashboard_progress,
                     display_name=self.file_name)
            remaining = total - current
            now = facade.time.time()
            start = self.time or now
            diff = now - start
            raw_eta = getattr(download, "eta", None)
            eta_sec = (
                int(raw_eta)
                if isinstance(raw_eta, (int, float)) and 0 <= raw_eta < 8640000
                else None
            )
            base_eta, eta_clock = facade.format_eta_value(eta_sec)
            d_progress = (current / total) * 100 if total > 0 else 0

            if facade.conf.QDL_TIMEOUT and (diff >= facade.conf.QDL_TIMEOUT):
                download = None
                return await self.download_timeout()

            if download.state == "downloading" and self.file_name:
                q_title = "⬇️ Downloading"
                q_name = facade.os.path.split(self.file_name)[1]
                q_src = "via Torrent"
            else:
                q_title = f"⬇️ {ud_type.strip('`')}"
                q_name = None
                q_src = None
            card_text = facade.render_transfer_card(
                title=q_title,
                filename=q_name,
                source_line=q_src,
                pct=d_progress if total > 0 else None,
                current_str=str(facade.value_check(facade.hbs(current))),
                total_str=str(facade.value_check(facade.hbs(total))),
                speed_str=str(facade.value_check(facade.hbs(speed))),
                remaining_str=str(facade.value_check(facade.hbs(remaining))),
                eta_base=base_eta,
                eta_clock=eta_clock,
                elapsed_str=facade.time_formatter(diff),
            )
            dsp = card_text
            reply_markup = None
            try:
                reply_markup = []
                dl_info = facade._dl_info_to_html(await self.get_dl_info())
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
                reply_markup = facade.InlineKeyboardMarkup(reply_markup)
            except Exception as exc:
                reply_markup = None
                await facade.logger(exc)
            if not self.message:
                await facade.asyncio.sleep(10)
                return download
            res = await facade.edit_progress_message(
                self.message,
                dsp,
                reply_markup=reply_markup,
                max_wait=1.0,
                parse_mode="html",
                disable_preview=True,
            )
            if res:
                self.message = res

            await facade.asyncio.sleep(10)

        except facade.pyro_errors.BadRequest:
            await facade.asyncio.sleep(10)

        except (facade.pyro_errors.FloodWait, getattr(facade.pyro_errors, "FloodPremiumWait", facade.pyro_errors.FloodWait)) as e:
            await facade.tg_gate.record_flood_wait(
                e.value,
                method="edit",
                chat_id=facade.extract_chat_id(self.message),
                msg_id=facade.extract_message_id(self.message),
            )
            await facade.asyncio.sleep(e.value + 1)

        except Exception as e:
            self.download_error = str(e)
            await facade.logger(e)
            download = await self.clean_download()

        return download
