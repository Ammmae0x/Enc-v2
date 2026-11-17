import asyncio
import os
import shutil
from os.path import split as path_split

from bot import LOGS, Path, pyro, pyro_errors
from bot.config import conf
from bot.utils.bot_utils import sync_to_async
from bot.utils.log_utils import logger
from bot.utils.msg_utils import edit_message
from bot.utils.os_utils import parse_dl, s_remove, safe_join_under
from bot.utils.tg_gate import tg_gate
from bot.workers.uploaders.upload import Uploader as uploader

h_sticker = "CAACAgEAAxkBAAI0aWKx36P2GY9Fq6xvN0SBU1V2xZYIAAKXAgACJ_hhR9HcWzoditT7HgQ"


async def dumpdl(dl, name, thum, user, message):
    os.makedirs("dump", exist_ok=True)
    dmp = safe_join_under("dump", (path_split(dl))[1])
    dump_header_msg = None
    dump_ = conf.DUMP_CHANNEL or None
    sticker = conf.FSTICKER or h_sticker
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
            reply = await tg_gate.execute(message.reply, f"__Dumping:__\n {fname}__…__", quote=True)
            user = dump_
        elif message:
            reply = await tg_gate.execute(message.reply, f"`Dumping` {fname}`…`", quote=True)
        if not reply:
            return
        await asyncio.sleep(2)
        if int(_dmp.stat().st_size) > 2126000000:
            dp = await tg_gate.execute(
                reply.reply,
                "**File too large to dump, Aborting…**",
                quote=True,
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
                    res = await edit_message(reply, f"{fname} __dumped successfully.__")
                    if res:
                        f_reply = res
                else:
                    res = await edit_message(reply, f"{fname} __dump failed: {upload.upload_error or 'unknown error'}__")
                    if res:
                        f_reply = res
            else:
                res = await edit_message(reply, f"`Dumping of {fname} was cancelled.`")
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
    except pyro_errors.FloodWait as e:
        await tg_gate.record_flood_wait(e.value, method="reply_document")
        LOGS.warning(f"[dumpdl] FloodWait during dump: {e.value}s")
    except pyro_errors.BadRequest as e:
        LOGS.error(f"[dumpdl] Dump upload failed with BadRequest: {e}")
    except Exception as exc:
        await logger(exc)
    finally:
        s_remove(dmp)
        await asyncio.sleep(5)
        if dump_ and dump_header_msg:
            try:
                await tg_gate.execute(
                    dump_header_msg.reply_sticker,
                    sticker,
                    quote=False,
                    max_retries=1,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                pass
