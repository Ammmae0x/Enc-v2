"""Telegram front end for the configuration-only backup and restore."""

import io
import json
import re

from bot.utils import config_backup, operations_audit
from bot.utils.msg_utils import user_is_owner


async def backup_cmd(event, args, client=None):
    """Use /backup export or reply to a config JSON with /backup import (owner DM)."""
    if not user_is_owner(event.sender_id):
        return await event.delete()
    if not event.is_private:
        return await event.reply("Open the bot in a private chat to transfer configuration.")
    issued = str(args or "").split()
    try:
        if issued == ["export"]:
            data, excluded = await config_backup.export_config()
            with io.BytesIO(config_backup.compact_json(data).encode()) as doc:
                doc.name = "enc-v2-config.json"
                caption = "Reply with /backup import to preview the restore."
                if excluded:
                    caption += f" Excluded {excluded} non-portable entries."
                return await event.reply(caption, file=doc)
        if issued == ["import"] or (
            len(issued) == 3 and issued[:2] == ["import", "apply"] and re.fullmatch("[0-9a-f]{64}", issued[2])
        ):
            reply = await event.get_reply_message() if event.is_reply else None
            size = getattr(getattr(reply, "document", None), "size", 0) or 0
            if not 0 < size <= config_backup.MAX_BYTES:
                return await event.reply("Reply to a configuration JSON document up to 256 KiB.")
            raw = await reply.download_media(bytes)
            if not isinstance(raw, bytes):
                return await event.reply("Could not download the configuration JSON.")
            payload = config_backup.read_json(raw)
            with operations_audit.actor_scope(event.sender_id, "owner"):
                result = await config_backup.restore_config(payload, issued[2] if len(issued) == 3 else None)
            if result["applied"]:
                return await event.reply("Configuration backup restored.")
            diff = result["diff"]
            counts = ", ".join(f"{len(paths)} {status}" for status, paths in diff.items())
            with io.BytesIO(json.dumps(diff, ensure_ascii=False, indent=2).encode()) as doc:
                doc.name = "config-diff.json"
                return await event.reply(
                    f"Dry-run review · {counts}\nReply to the original backup with /backup import apply {result['review']}",
                    file=doc,
                )
    except config_backup.BackupConflict:
        return await event.reply("Configuration changed. Run /backup import to preview again.")
    except (TypeError, ValueError, OverflowError, RecursionError):
        return await event.reply("Invalid or credential-bearing configuration backup.")
    except (OSError, RuntimeError):
        return await event.reply("Configuration backup operation unavailable.")
    return await event.reply("Use /backup export or reply to a config JSON with /backup import.")
