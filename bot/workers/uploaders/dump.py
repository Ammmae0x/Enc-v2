from bot.utils.file_io import file_io
import asyncio
import os
import shutil
import uuid
from os.path import split as path_split

from bot import LOGS, Path, pyro, pyro_errors
from bot.config import _bot, conf
from bot.utils.bot_utils import sync_to_async, u_cancelled
from bot.utils.log_utils import logger
from bot.utils.msg_utils import edit_message, pyro_unquoted_send
from bot.utils.os_utils import parse_dl, s_remove, safe_join_under
from bot.utils.tg_gate import tg_gate
from bot.workers.uploaders.upload import Uploader as uploader

h_sticker = "CAACAgEAAxkBAAI0aWKx36P2GY9Fq6xvN0SBU1V2xZYIAAKXAgACJ_hhR9HcWzoditT7HgQ"


async def dumpdl(dl, name, thum, user, message):
    await file_io(os.makedirs, "dump", exist_ok=True)
    dmp = safe_join_under("dump", f"{uuid.uuid4().hex[:8]}_{path_split(dl)[1]}")
    dump_header_msg = None
    dump_ = conf.DUMP_CHANNEL or None
    sticker = conf.FSTICKER or h_sticker
    u_id = None
    dump_succeeded = False
    was_cancelled = False
    try:
        await sync_to_async(shutil.copy2, dl, dmp)
        _dmp = Path(dmp)
        fname = f"`{name}`"
        reply = None
        if dump_:
            dump_header_msg = await tg_gate.execute(
                pyro.send_message,
                dump_,
                "`🚨 Incoming! 🚨`\n\n" + await parse_dl(name),
            )
            message = dump_header_msg
            if not message:
                return
            await asyncio.sleep(5)
            reply = await tg_gate.execute(message.reply, f"__Dumping:__\n {fname}__…__")
            user = dump_
        elif message:
            reply = await tg_gate.execute(message.reply, f"`Dumping` {fname}`…`")
        if not reply:
            return
        await asyncio.sleep(2)
        if int((await file_io(_dmp.stat)).st_size) > 2126000000:
            dp = await tg_gate.execute(
                reply.reply,
                "**File too large to dump, Aborting…**",
                priority=tg_gate.PRIORITY_NORMAL,
                max_retries=2,
            )
            f_reply = reply
        else:
            u_id = f"{reply.chat.id}:{reply.id}"
            upload = uploader(_id=u_id)
            dp = await upload.start(user, dmp, reply, thum, fname, message)

            f_reply = reply
            if not upload.is_cancelled:
                if dp is not None:
                    dump_succeeded = True
                    res = await edit_message(
                        reply,
                        f"{fname} __dumped successfully.__",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                    )
                    if res:
                        f_reply = res
                else:
                    res = await edit_message(
                        reply,
                        f"{fname} __dump failed: {upload.upload_error or 'unknown error'}__",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                    )
                    if res:
                        f_reply = res
            else:
                res = await edit_message(
                    reply,
                    f"`Dumping of {fname} was cancelled.`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                )
                if res:
                    f_reply = res
        if conf.LOG_CHANNEL and f_reply:
            chat = int(conf.LOG_CHANNEL)
            try:
                await tg_gate.execute(
                    f_reply.copy,
                    chat_id=chat,
                    priority=tg_gate.PRIORITY_NORMAL,
                    max_retries=2,
                )
            except Exception:
                pass
            if dp is not None:
                try:
                    await tg_gate.execute(
                        dp.copy,
                        chat_id=chat,
                        priority=tg_gate.PRIORITY_NORMAL,
                        max_retries=2,
                    )
                except Exception:
                    pass
    except asyncio.CancelledError:
        was_cancelled = True
        raise
    except pyro_errors.FloodWait as e:
        await tg_gate.record_flood_wait(e.value, method="reply_document")
        LOGS.warning(f"[dumpdl] FloodWait during dump: {e.value}s")
    except pyro_errors.BadRequest as e:
        LOGS.error(f"[dumpdl] Dump upload failed with BadRequest: {e}")
    except Exception as exc:
        await logger(exc)
    finally:
        await file_io(s_remove, dmp)
        if u_id:
            while u_id in u_cancelled():
                u_cancelled().remove(u_id)
        if (
            dump_succeeded
            and dump_
            and dump_header_msg
            and not was_cancelled
            and not getattr(_bot, "shutting_down", False)
        ):
            await asyncio.sleep(5)
            try:
                await pyro_unquoted_send(
                    dump_header_msg,
                    "send_sticker",
                    "reply_sticker",
                    sticker,
                    max_retries=1,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                pass
