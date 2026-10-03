import aiofiles
import aiofiles.os
import json
from bot import *
from bot.config import conf
from bot.fun.emojis import enhearts, enmoji, enmoji2
from bot.utils.bot_utils import code, decode, hbs, time_formatter
from bot.utils.log_utils import logger
from bot.utils.msg_utils import edit_message
from bot.utils.os_utils import file_exists, get_video_metadata, get_video_thumbnail, prepare_thumbnail
from bot.utils.tg_gate import tg_gate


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
        self.unfin_str = conf.UN_FINISHED_PROGRESS_STR

    def __str__(self):
        return "#wip"

    async def start(
        self, from_user_id, filepath, reply, thum, caption, message, attempt=1
    ):
        try:
            if not thum or not (thum and file_exists(thum)):
                if not file_exists(thumb):
                    thum = None
                else:
                    thum = thumb
            code(self, index=self.id)
            fm = f"**From folder:** `{os.path.split(filepath)[0]}`"
            fm += f"\n**File:** `{os.path.split(filepath)[1]}`"
            if conf.UAV and not self.force_up_as_files:
                s = await self.upload_video(
                    caption, filepath, fm, from_user_id, message, reply, thum, attempt=attempt
                )
                return s

            max_retries = getattr(self, "max_retries", 3) or 3
            curr_attempt = attempt
            while curr_attempt <= max_retries:
                try:
                    try:
                        await edit_message(reply, "🔺Uploading🔺")
                    except Exception:
                        pass
                    self.time = u_start = time.time()
                    final_thumb = await prepare_thumbnail(filepath)
                    async with tg_gate.media_upload_slot():
                        s = await message.reply_document(
                            document=filepath,
                            quote=True,
                            thumb=final_thumb,
                            caption=caption,
                            progress=self.progress_for_pyrogram,
                            progress_args=(
                                pyro,
                                f"**{conf.CAP_DECO} Uploading…**",
                                reply,
                                u_start,
                                fm,
                            ),
                        )
                    decode(self.id, pop=True)
                    return s
                except pyro_errors.BadRequest as exc:
                    self.upload_error = f"Telegram BadRequest: {exc}"
                    LOGS.error(f"[uploader] Telegram upload rejected with BadRequest: {exc}")
                    decode(self.id, pop=True)
                    return None

                except pyro_errors.FloodWait as e:
                    await tg_gate.record_flood_wait(e.value)
                    if curr_attempt < max_retries:
                        sleep_time = min(float(e.value) + 1, 60.0)
                        if e.value > 60.0:
                            LOGS.warning(f"[uploader] Large FloodWait received ({e.value}s); capping sleep to {sleep_time}s")
                        await asyncio.sleep(sleep_time)
                        curr_attempt += 1
                        continue
                    self.upload_error = f"FloodWait exceeded max retries: {e}"
                    decode(self.id, pop=True)
                    return None

                except Exception as exc:
                    self.upload_error = str(exc) or type(exc).__name__
                    decode(self.id, pop=True)
                    await logger(Exception)
                    return None
            return None
        except Exception as exc:
            self.upload_error = str(exc) or type(exc).__name__
            decode(self.id, pop=True)
            await logger(Exception)
            return None

    async def upload_video(
        self, caption, filepath, fm, from_user_id, message, reply, thum, attempt=1
    ):
        max_retries = getattr(self, "max_retries", 3) or 3
        curr_attempt = attempt
        while curr_attempt <= max_retries:
            try:
                dur, width, height = await get_video_metadata(filepath)
                final_thumb = await prepare_thumbnail(filepath, duration=dur)
                try:
                    await edit_message(reply, "🔺Uploading🔺")
                except Exception:
                    pass
                self.time = u_start = time.time()
                async with tg_gate.media_upload_slot():
                    s = await message.reply_video(
                        video=filepath,
                        quote=True,
                        thumb=final_thumb,
                        caption=caption,
                        duration=dur,
                        width=width,
                        height=height,
                        has_spoiler=conf.UVS,
                        supports_streaming=True,
                        progress=self.progress_for_pyrogram,
                        progress_args=(
                            pyro,
                            f"**{conf.CAP_DECO} Uploading…**",
                            reply,
                            u_start,
                            fm,
                        ),
                    )
                decode(self.id, pop=True)
                return s
            except pyro_errors.BadRequest as exc:
                self.upload_error = f"Telegram BadRequest: {exc}"
                LOGS.error(f"[uploader] Telegram video upload rejected with BadRequest: {exc}")
                decode(self.id, pop=True)
                return None
            except pyro_errors.FloodWait as e:
                await tg_gate.record_flood_wait(e.value)
                if curr_attempt < max_retries:
                    sleep_time = min(float(e.value) + 1, 60.0)
                    if e.value > 60.0:
                        LOGS.warning(f"[uploader] Large FloodWait received ({e.value}s); capping sleep to {sleep_time}s")
                    await asyncio.sleep(sleep_time)
                    curr_attempt += 1
                    continue
                self.upload_error = f"FloodWait exceeded max retries: {e}"
                decode(self.id, pop=True)
                return None
            except Exception as exc:
                self.upload_error = str(exc) or type(exc).__name__
                decode(self.id, pop=True)
                await logger(Exception)
                return None
        return None

    async def progress_for_pyrogram(
        self, current, total, app, ud_type, message, start, file_info
    ):
        if not message or tg_gate.is_flooded():
            return
        fin_str = enhearts()
        now = time.time()
        diff = now - start
        if self.is_cancelled:
            app.stop_transmission()
            return

        interval = float(getattr(conf, "PROGRESS_UPDATE_INTERVAL", 30.0))
        if (now - self._last_progress_edit >= interval or current == total) and not self._progress_editing:
            self._progress_editing = True
            self._last_progress_edit = now
            try:
                percentage = current * 100 / total if total > 0 else 0
                status = "downloads/status.json"
                if await aiofiles.os.path.exists(status):
                    async with aiofiles.open(status, "r+") as f:
                        content = await f.read()
                        statusMsg = json.loads(content)
                        if not statusMsg["running"]:
                            app.stop_transmission()
                elapsed_time = time_formatter(diff)
                speed = current / diff if diff > 0 else 0
                time_to_completion = (
                    time_formatter(int((total - current) / speed)) if speed > 0 else "0 s"
                )

                progress = "```\n{0}{1}```\n{2}\n<b>Progress:</b> `{3}%`\n".format(
                    "".join([fin_str for i in range(math.floor(percentage / 10))]),
                    "".join(
                        [self.unfin_str for i in range(10 - math.floor(percentage / 10))]
                    ),
                    file_info,
                    round(percentage, 2),
                )

                tmp = (
                    progress
                    + "`{0} of {1}`\n**Speed:** `{2}/s`\n**ETA:** `{3}`\n**Elapsed:** `{4}`\n".format(
                        hbs(current),
                        hbs(total),
                        hbs(speed),
                        time_to_completion if time_to_completion else "0 s",
                        elapsed_time if elapsed_time != "" else "0 s",
                    )
                )
                try:
                    # Create a "Cancel" button
                    cancel_button = InlineKeyboardButton(
                        text=f"{enmoji()} Cancel", callback_data=self.callback_data
                    )
                    # Attach the button to the message with an inline keyboard
                    reply_markup = InlineKeyboardMarkup([[cancel_button]])
                    if not message.photo:
                        await tg_gate.execute(
                            message.edit_text,
                            text="{}\n{}".format(ud_type, tmp),
                            reply_markup=reply_markup,
                            max_wait=0.0 if current != total else 3.0,
                            raise_on_flood=False,
                            max_retries=1,
                            priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    else:
                        await tg_gate.execute(
                            message.edit_caption,
                            caption="{}\n{}".format(ud_type, tmp),
                            reply_markup=reply_markup,
                            max_wait=0.0 if current != total else 3.0,
                            raise_on_flood=False,
                            max_retries=1,
                            priority=tg_gate.PRIORITY_P3_PROGRESS if current != total else tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                except pyro_errors.FloodWait as e:
                    await tg_gate.record_flood_wait(e.value)
                except BaseException:
                    pass
            finally:
                self._progress_editing = False
