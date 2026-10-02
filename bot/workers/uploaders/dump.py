import asyncio
import shutil
from os.path import split as path_split

from bot import LOGS, Path, pyro, pyro_errors
from bot.config import conf
from bot.utils.log_utils import logger
from bot.utils.msg_utils import edit_message
from bot.utils.os_utils import parse_dl, s_remove
from bot.utils.tg_gate import tg_gate
from bot.workers.uploaders.upload import Uploader as uploader

h_sticker = "CAACAgEAAxkBAAI0aWKx36P2GY9Fq6xvN0SBU1V2xZYIAAKXAgACJ_hhR9HcWzoditT7HgQ"


async def dumpdl(dl, name, thum, user, message):
    dmp = "dump/" + (path_split(dl))[1]
    try:
        shutil.copy2(dl, dmp)
        _dmp = Path(dmp)
        dump_ = conf.DUMP_CHANNEL or None
        fname = f"`{name}`"
        sticker = conf.FSTICKER or h_sticker
        if dump_:
            message = await tg_gate.execute(
                pyro.send_message,
                dump_,
                "`🚨 Incoming! 🚨`\n\n" + await parse_dl(name),
            )
            await asyncio.sleep(5)
            reply = await tg_gate.execute(message.reply, f"__Dumping:__\n {fname}__…__", quote=True)
            user = dump_
        elif message:
            reply = await tg_gate.execute(message.reply, f"`Dumping` {fname}`…`", quote=True)
        await asyncio.sleep(2)
        if int(_dmp.stat().st_size) > 2126000000:
            dp = await reply.reply("**File too large to dump, Aborting…**", quote=True)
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
                await f_reply.copy(chat_id=chat)
            except Exception:
                pass
            if dp is not None:
                try:
                    await dp.copy(chat_id=chat)
                except Exception:
                    pass
    except pyro_errors.FloodWait as e:
        await tg_gate.record_flood_wait(e.value)
        LOGS.warning(f"[dumpdl] FloodWait during dump: {e.value}s")
    except pyro_errors.BadRequest as e:
        LOGS.error(f"[dumpdl] Dump upload failed with BadRequest: {e}")
    except Exception:
        await logger(Exception)
    finally:
        s_remove(dmp)
        await asyncio.sleep(5)
        if dump_:
            await message.reply_sticker(sticker, quote=False)
