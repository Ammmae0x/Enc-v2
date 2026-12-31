"""FFmpeg config, mux args, presets, spoiler, watermark, and command diagnostics handlers."""

from __future__ import annotations

from bot.utils.file_io import file_io
import asyncio

from bot import config_lock
from bot.utils.backup_utils import change_config
from bot.utils.preset_utils import persist_override


async def _set_rename(facade, value):
    async with config_lock:
        try:
            if await facade.save2db2(value, "cus_rename") is False:
                return False
        except Exception:
            return False
        facade._bot.custom_rename = value
        return True


async def _override(facade, path, value, store):
    async with config_lock:
        return await persist_override(path, value, store, facade.save2db2)



async def custom_rename(event, args, client):
    """
    Set a custom rename format if args are passed without parameters
    Available variables:
        {season} Season number ('S' not added)
        {episode} Episode number
        {title} Title of video
        {quality} Quality of anime (Already in [])
        {codec} codec of video (Already in [])
        {audio} Audio(s) in video
        *Extension is added automatically
    Or send one of the following params:
        -c To check if a custom rename is set
        -d to delete previously set custom_rename
        -r to reset back to what was set in env

    """
    from . import manage as facade

    sender_id = getattr(event, "sender_id", None)
    if sender_id is None and getattr(event, "from_user", None) is not None:
        sender_id = getattr(event.from_user, "id", None)
    if not facade.user_is_owner(sender_id):
        return await facade.try_delete(event)
    arg, args = facade.get_args(
        ["-c", "store_true"],
        ["-d", "store_true"],
        ["-r", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if (arg.c or arg.d or arg.r) and args:
        return await event.reply(f"`{facade.custom_rename.__doc__}`")
    state = f"**Custom rename format is {'not ' if not facade._bot.custom_rename else ''}present.**"
    if arg.c:
        return await event.reply(state)
    if arg.d:
        if not facade._bot.custom_rename:
            return await event.reply(state)
        if not await _set_rename(facade, None):
            return await event.reply("Failed to persist custom rename.")
        return await event.reply("Custom rename format deleted.")
    if arg.r:
        if not facade.conf.CUSTOM_RENAME:
            return await event.reply("Custom rename format not added in env.")
        if not await _set_rename(facade, facade.conf.CUSTOM_RENAME.strip()):
            return await event.reply("Failed to persist custom rename.")
        return await event.reply("Custom rename format has been reset to value in env.")
    if not await _set_rename(facade, args):
        return await event.reply("Failed to persist custom rename.")
    return await event.reply("**Custom rename format has been changed.**")

async def set_mux_args(event, args, client):
    """
    Set, reset or disable muxing after transcoding.
    Arguments:
        ffmpeg params without the (-i input & output)
            Do not pass encoding params, only map, metadata, dispositions are allowed.
        or:

        reset
            to reset the mux_args to same parameter in env.
            - if env is not set it is disabled.
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    try:
        if args.casefold() == "reset":
            if not facade.conf.MUX_ARGS:
                if await asyncio.to_thread(facade.file_exists, facade.mux_file):
                    if not await _override(facade, facade.mux_file, None, "mux_args"):
                        return await event.reply("Failed to persist parameters.")
                    return await event.reply("**Successfully unset mux_args**")
                else:
                    return await event.reply(
                        f"**Muxing argument was not set; Therefore cannot {args}!**"
                    )
            args = facade.conf.MUX_ARGS
        if not await _override(facade, facade.mux_file, args, "mux_args"):
            return await event.reply("Failed to persist parameters.")
        await facade.reply_message(
            event,
            f"<b>⚙️ Updated <code>mux_args</code></b>\n<pre><code>{facade.html_escape(args)}</code></pre>",
            quote=True,
            buttons=facade.build_copy_buttons("📋 Copy Mux Args", str(args)),
            parse_mode="html",
        )
    except Exception as _exc:
        await facade.logger(_exc)

async def get_mux_args(event, args, client):
    """
    Get currently set mux_args
    Requires no arguments and any given will be ignored.
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    if not await asyncio.to_thread(facade.file_exists, facade.mux_file):
        return await facade.avoid_flood(event.reply, "__mux_args not set.__")
    m = (await file_io(facade.safe_read_text, facade.mux_file, "") or "").rstrip("\n").rstrip()
    if not m:
        return await facade.avoid_flood(event.reply, "__mux_args not set.__")

    await facade.reply_message(
        event,
        f"<b>⚙️ Current <code>mux_args</code></b>\n<pre><code>{facade.html_escape(m)}</code></pre>",
        quote=True,
        buttons=facade.build_copy_buttons("📋 Copy Mux Args", m),
        parse_mode="html",
    )

async def change(event, args, client):
    """
    Changes bot encoding params;

    Requires full shell command with '''{}''' for input and output (use double quotes for better performance)
        - Binary name must me be included in argument and must installed locally or in docker
        - Both ffmpeg and handbrake-cli are tested and supported. (Test if others work)
        - ffmpeg two-pass requires specifying input twice which is currently not supported.
            • As a workaround you can create a custom shell script (.sh)
              check handbrakecli.sh for an example on how to create a custom script then do /set myscript.sh
              for bot to always use your script while encoding.
    Or… path/to/shell_script.sh as arguments.
    To set for FFMPEG2(or 3 or 4), add -2 or -3 and so on, before the shell command for encoding.
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    try:
        do_check = False
        raw_args = str(args or "").strip()
        if raw_args.startswith("--check "):
            do_check = True
            args = raw_args[len("--check "):].strip()
        elif raw_args.endswith(" --check"):
            do_check = True
            args = raw_args[: -len(" --check")].strip()

        if args.startswith("-2"):
            args = (args.split("-2", maxsplit=1)[1]).strip()
            file = facade.ffmpeg_file2
            db = "ffmpeg2"
            s = "2"
        elif args.startswith("-3"):
            args = (args.split("-3", maxsplit=1)[1]).strip()
            file = facade.ffmpeg_file3
            db = "ffmpeg3"
            s = "3"
        elif args.startswith("-4"):
            args = (args.split("-4", maxsplit=1)[1]).strip()
            file = facade.ffmpeg_file4
            db = "ffmpeg4"
            s = "4"
        else:
            file = facade.ffmpeg_file
            db = "ffmpeg"
            s = ""

        if args.startswith("--check "):
            do_check = True
            args = args[len("--check "):].strip()

        from bot.workers.encoders.encode import sanitize_ffmpeg_template

        args = sanitize_ffmpeg_template(args)

        if do_check:
            from bot.utils.preset_utils import validate_ffmpeg_template

            ok, elapsed_s, detail = await validate_ffmpeg_template(args)
            if not ok:
                return await facade.reply_message(
                    event,
                    f"<b>❌ Dry-Run Validation Failed (<code>{elapsed_s:.2f}s</code>) — Not Saved</b>\n"
                    f"<pre><code>{facade.html_escape(detail)}</code></pre>",
                    quote=True,
                    parse_mode="html",
                )

        if not await _override(facade, file, args, db):
            return await event.reply("Failed to persist parameters.")
        facade.ejob.reset() if s else None
        busy_note = (
            "\n<i>(Active multi-pass job keeps its snapshotted config until completion.)</i>"
            if s and facade.ejob.busy
            else ""
        )
        await facade.reply_message(
            event,
            f"<b>⚙️ Updated <code>ffmpeg{facade.html_escape(s)}</code> Parameters</b>\n"
            f"<pre><code>{facade.html_escape(args)}</code></pre>{busy_note}",
            quote=True,
            buttons=facade.build_copy_buttons("📋 Copy Command", str(args)),
            parse_mode="html",
        )
    except Exception as _exc:
        await facade.logger(_exc)

async def check(event, args, client):
    """
    Get custom encoding params.
    Arguments:
        -2
        -3
        -4
        To check for ffmpeg2, 3 and 4 custom encoding params
    No argument to check first encoding params
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    if not args:
        file = facade.ffmpeg_file
        args = ""
    elif "-2" in (args := args[:2]):
        file = facade.ffmpeg_file2
    elif "-3" in args:
        file = facade.ffmpeg_file3
    elif "-4" in args:
        file = facade.ffmpeg_file4
    else:
        return

    if not await file_io(facade.file_exists, file):
        return await event.reply(
            "**Encoding params not found, use /set to set encoding params.**"
        )

    ffmpeg = (await file_io(facade.safe_read_text, file, "") or "").rstrip()
    if not ffmpeg:
        return await event.reply(
            "**Encoding params not found, use /set to set encoding params.**"
        )

    slot = args[1:] if args else ""
    await facade.reply_message(
        event,
        f"<b>⚙️ Active <code>ffmpeg{facade.html_escape(slot)}</code> Parameters</b>\n"
        f"<pre><code>{facade.html_escape(ffmpeg)}</code></pre>",
        quote=True,
        buttons=facade.build_copy_buttons("📋 Copy Command", ffmpeg),
        parse_mode="html",
    )

async def reffmpeg(event, args, client):
    """
    Reset encoding params.
    Default value to reset to, it is either set in .env or contained in .config
    Arguments:
        -2
        -3
        -4
        To reset or unset ffmpeg2,3,4
        No argument for first encoding param
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    try:
        if args and (args := args[:2]) in ("-2", "-3", "-4"):
            return await facade.reffmpeg2(event, args, client)
        if not await _override(facade, facade.ffmpeg_file, facade.conf.FFMPEG, "ffmpeg"):
            return await event.reply("Failed to persist parameters.")
        await facade.reply_message(
            event,
            f"<b>♻️ Reset <code>ffmpeg</code> Parameters</b>\n"
            f"<pre><code>{facade.html_escape(facade.conf.FFMPEG)}</code></pre>",
            quote=True,
            buttons=facade.build_copy_buttons("📋 Copy Command", str(facade.conf.FFMPEG)),
            parse_mode="html",
        )
    except Exception as _exc:
        await facade.logger(_exc)

async def reffmpeg2(event, args, client):
    """
    Helper function to assist <reffmpeg>
    """
    from . import manage as facade

    try:
        s = args[1:]
        reset_cmd = None
        if "-2" in args:
            if not facade.conf.FFMPEG2 and not await asyncio.to_thread(facade.file_exists, facade.ffmpeg_file2):
                res = f"<b>ℹ️ FFMPEG{facade.html_escape(s)}</b> not set in <code>.env</code> or bot."
            elif await asyncio.to_thread(facade.file_exists, facade.ffmpeg_file2):
                if not await _override(facade, facade.ffmpeg_file2, None, f"ffmpeg{s}"):
                    return await event.reply("Failed to persist parameters.")
                res = f"<b>🗑 Deleted <code>FFMPEG{facade.html_escape(s)}</code> params.</b>\nRun again to reset to the value in <code>.env</code>."
            else:
                reset_cmd = str(facade.conf.FFMPEG2)
                if not await _override(facade, facade.ffmpeg_file2, facade.conf.FFMPEG2, f"ffmpeg{s}"):
                    return await event.reply("Failed to persist parameters.")
                res = f"<b>♻️ Reset <code>ffmpeg{facade.html_escape(s)}</code> Parameters</b>\n<pre><code>{facade.html_escape(reset_cmd)}</code></pre>"
        elif "-3" in args:
            if not facade.conf.FFMPEG3 and not await asyncio.to_thread(facade.file_exists, facade.ffmpeg_file3):
                res = f"<b>ℹ️ FFMPEG{facade.html_escape(s)}</b> not set in <code>.env</code> or bot."
            elif await asyncio.to_thread(facade.file_exists, facade.ffmpeg_file3):
                if not await _override(facade, facade.ffmpeg_file3, None, f"ffmpeg{s}"):
                    return await event.reply("Failed to persist parameters.")
                res = f"<b>🗑 Deleted <code>FFMPEG{facade.html_escape(s)}</code> params.</b>\nRun again to reset to the value in <code>.env</code>."
            else:
                reset_cmd = str(facade.conf.FFMPEG3)
                if not await _override(facade, facade.ffmpeg_file3, facade.conf.FFMPEG3, f"ffmpeg{s}"):
                    return await event.reply("Failed to persist parameters.")
                res = f"<b>♻️ Reset <code>ffmpeg{facade.html_escape(s)}</code> Parameters</b>\n<pre><code>{facade.html_escape(reset_cmd)}</code></pre>"
        elif "-4" in args:
            if not facade.conf.FFMPEG4 and not await asyncio.to_thread(facade.file_exists, facade.ffmpeg_file4):
                res = f"<b>ℹ️ FFMPEG{facade.html_escape(s)}</b> not set in <code>.env</code> or bot."
            elif await asyncio.to_thread(facade.file_exists, facade.ffmpeg_file4):
                if not await _override(facade, facade.ffmpeg_file4, None, f"ffmpeg{s}"):
                    return await event.reply("Failed to persist parameters.")
                res = f"<b>🗑 Deleted <code>FFMPEG{facade.html_escape(s)}</code> params.</b>\nRun again to reset to the value in <code>.env</code>."
            else:
                reset_cmd = str(facade.conf.FFMPEG4)
                if not await _override(facade, facade.ffmpeg_file4, facade.conf.FFMPEG4, f"ffmpeg{s}"):
                    return await event.reply("Failed to persist parameters.")
                res = f"<b>♻️ Reset <code>ffmpeg{facade.html_escape(s)}</code> Parameters</b>\n<pre><code>{facade.html_escape(reset_cmd)}</code></pre>"
        else:
            return

        facade.ejob.reset()
        if facade.ejob.busy:
            res += "\n<i>(Active multi-pass job keeps its snapshotted config until completion.)</i>"
        btns = facade.build_copy_buttons("📋 Copy Command", reset_cmd) if reset_cmd else None
        await facade.reply_message(
            event,
            res,
            quote=True,
            buttons=btns,
            parse_mode="html",
        )
    except Exception as _exc:
        await facade.logger(_exc)

async def version2(event, args, client):
    """
    Tag a realese with what numbers you specify:
        - numbers (floats can be specified.)
        - off/disable to turn off
    Sending this command without argument will check for previous version tags and display them.
    """
    from . import manage as facade


    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    version2 = facade.get_var("version2")
    if not args:
        if version2:
            return await event.reply(f"**Current Tag:** `V{version2[0]}`")
        else:
            return await event.reply(
                "__Unfortunately, I can't view what doesn't exist__"
            )

    if args.casefold() == "off" or args.casefold() == "disable":
        if version2:
            tag = version2[0]
            version2.clear()
            facade._persist_runtime_setting("version2", [])
            return await event.reply(f"**Removed V{tag} tag Successfully!**")
        else:
            return await event.reply("__No tag found__")
    cleaned_ver = args.strip()
    if facade.re.fullmatch(r"\d+(?:\.\d+)?", cleaned_ver):
        version2.clear()
        version2.append(cleaned_ver)
        facade._persist_runtime_setting("version2", [cleaned_ver])
        return await event.reply(f"**Added v{cleaned_ver} tag successfully!**")
    else:
        return await event.reply(f"Unknown argument: `{args}`")

def _preset_durability_note():
    from bot.utils.db_utils import mongo_mirror_status

    if mongo_mirror_status("presets") == "pending":
        return "\nSaved locally. MongoDB acknowledgement pending."
    return ""


async def preset_cmd(event, args, client):
    """
    Manage named encoding presets and switch active `ffmpeg.txt`.
    Usage:
      /preset                         Show interactive preset switcher panel
      /preset stats                   Compare retained encoding history
      /preset save <name> <cmd>       Save custom preset (reply or inline args)
      /preset load <name>             Activate preset immediately as default FFmpeg
      /preset del <name>              Remove a saved/built-in preset
    """
    from . import manage as facade

    sender_id = getattr(event, "sender_id", None)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    raw = (args or "").strip()
    if not raw or raw.casefold() == "list":
        text, buttons = facade.build_presets_view()
        return await facade.reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    parts = raw.split(maxsplit=2)
    action = parts[0].casefold()

    if action == "stats":
        from bot.utils.smart_ops import stats_pages

        for page in stats_pages((facade._bot.encode_history or {}).get("records", [])):
            await facade.reply_message(event, f"<pre>{facade.html_escape(page)}</pre>", parse_mode="html")
        return

    if action == "save":
        if not facade.user_is_owner(sender_id):
            return await facade.reply_message(
                event, "<b>🔒 Only the owner can save presets.</b>", quote=True, parse_mode="html"
            )
        if len(parts) < 2:
            return await facade.reply_message(
                event,
                "<b>Usage:</b> <code>/preset save &lt;name&gt; &lt;ffmpeg_args&gt;</code>",
                quote=True,
                parse_mode="html",
            )
        name = parts[1]
        cmd_txt = parts[2].strip() if len(parts) >= 3 else ""
        do_check = False
        if name == "--check":
            do_check = True
            sub_p = cmd_txt.split(maxsplit=1)
            name = sub_p[0] if sub_p else ""
            cmd_txt = sub_p[1].strip() if len(sub_p) > 1 else ""
        elif cmd_txt == "--check" or cmd_txt.startswith("--check "):
            do_check = True
            cmd_txt = cmd_txt[len("--check"):].strip()
        if not cmd_txt and getattr(event, "is_reply", False):
            rep = await event.get_reply_message()
            cmd_txt = (getattr(rep, "text", None) or getattr(rep, "raw_text", None) or "").strip()
        from bot.workers.encoders.encode import sanitize_ffmpeg_template

        cmd_txt = sanitize_ffmpeg_template(cmd_txt)
        if do_check:
            from bot.utils.preset_utils import validate_ffmpeg_template

            ok, elapsed_s, detail = await validate_ffmpeg_template(cmd_txt)
            if not ok:
                return await facade.reply_message(
                    event,
                    f"<b>❌ Preset Dry-Run Failed (<code>{elapsed_s:.2f}s</code>) — Not Saved</b>\n"
                    f"<pre><code>{facade.html_escape(detail)}</code></pre>",
                    quote=True,
                    parse_mode="html",
                )
        try:
            saved = await change_config("presets", facade.save_preset, name, cmd_txt)
        except ValueError as exc:
            return await facade.reply_message(
                event, f"<b>🚨 Invalid preset:</b> <code>{facade.html_escape(str(exc))}</code>", quote=True, parse_mode="html"
            )
        text, buttons = facade.build_presets_view(
            selected=saved["name"],
            note=f"💾 Saved preset <code>{facade.html_escape(saved['name'])}</code>." + _preset_durability_note(),
        )
        return await facade.reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    if action in ("load", "use", "apply"):
        if not facade.user_is_owner(sender_id):
            return await facade.reply_message(
                event, "<b>🔒 Only the owner can activate presets.</b>", quote=True, parse_mode="html"
            )
        if len(parts) < 2:
            return await facade.reply_message(
                event, "<b>Usage:</b> <code>/preset load &lt;name&gt;</code>", quote=True, parse_mode="html"
            )
        try:
            entry = await facade.activate_preset(parts[1])
        except KeyError:
            return await facade.reply_message(
                event,
                f"<b>❓ Unknown preset:</b> <code>{facade.html_escape(parts[1])}</code>",
                quote=True,
                parse_mode="html",
            )
        text, buttons = facade.build_presets_view(
            selected=entry["name"],
            note=f"✅ Activated preset <code>{facade.html_escape(entry['name'])}</code>.",
        )
        return await facade.reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    if action in ("del", "delete", "rm"):
        if not facade.user_is_owner(sender_id):
            return await facade.reply_message(
                event, "<b>🔒 Only the owner can delete presets.</b>", quote=True, parse_mode="html"
            )
        if len(parts) < 2:
            return await facade.reply_message(
                event, "<b>Usage:</b> <code>/preset del &lt;name&gt;</code>", quote=True, parse_mode="html"
            )
        try:
            deleted, = await change_config("presets", lambda: (facade.delete_preset(parts[1]),))
        except ValueError as exc:
            return await facade.reply_message(
                event, f"<b>🚨 Invalid name:</b> <code>{facade.html_escape(str(exc))}</code>", quote=True, parse_mode="html"
            )
        note = (
            f"🗑 Deleted preset <code>{facade.html_escape(parts[1].lower())}</code>."
            if deleted
            else f"❓ Preset <code>{facade.html_escape(parts[1])}</code> was not found."
        )
        text, buttons = facade.build_presets_view(note=note + (_preset_durability_note() if deleted else ""))
        return await facade.reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    # Shorthand: `/preset <name>` inspects that preset if found
    entry = facade.get_preset(action)
    if entry:
        text, buttons = facade.build_presets_view(selected=entry["name"])
        return await facade.reply_message(
            event, text, buttons=buttons, quote=True, parse_mode="html", disable_preview=True
        )

    return await facade.reply_message(
        event,
        "<b>❓ Unknown <code>/preset</code> subcommand.</b>\n"
        "Use <code>/preset</code>, <code>/preset save &lt;name&gt; &lt;cmd&gt;</code>, "
        "<code>/preset load &lt;name&gt;</code>, or <code>/preset del &lt;name&gt;</code>.",
        quote=True,
        parse_mode="html",
    )

async def preset_callback(client, query):
    """Handle `pre_*` inline callbacks for `/preset` switcher, inspect, and delete."""
    from . import manage as facade

    user_id, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_allowed(user_id):
        return await facade.safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    if data == "pre_x":
        await facade.safe_callback_answer(query, "Closed.")
        await facade.try_delete(getattr(query, "message", None) or query)
        return

    note = None
    selected = None
    if data == "pre_ref":
        await facade.safe_callback_answer(query, "Presets refreshed.")
    elif data.startswith("pre_ins_"):
        target = data[len("pre_ins_"):].strip()
        if not facade.get_preset(target):
            return await facade.safe_callback_answer(query, "Preset not found.", show_alert=True)
        selected = target
        await facade.safe_callback_answer(query, f"Inspecting {target}")
    elif data.startswith("pre_use_"):
        if not facade.user_is_owner(user_id):
            return await facade.safe_callback_answer(query, "Only the owner can activate presets!", show_alert=True)
        target = data[len("pre_use_"):].strip()
        try:
            entry = await facade.activate_preset(target)
        except KeyError:
            return await facade.safe_callback_answer(query, "Preset not found.", show_alert=True)
        selected = entry["name"]
        note = f"✅ Activated <code>{facade.html_escape(entry['name'])}</code>."
        await facade.safe_callback_answer(query, f"Activated {entry['name']}!")
    elif data.startswith("pre_del_"):
        if not facade.user_is_owner(user_id):
            return await facade.safe_callback_answer(query, "Only the owner can delete presets!", show_alert=True)
        target = data[len("pre_del_"):].strip()
        try:
            deleted, = await change_config("presets", lambda: (facade.delete_preset(target),))
        except ValueError:
            deleted = False
        if not deleted:
            return await facade.safe_callback_answer(query, "Preset not found.", show_alert=True)
        note = f"🗑 Deleted <code>{facade.html_escape(target)}</code>." + _preset_durability_note()
        await facade.safe_callback_answer(query, f"Deleted {target}.")
    else:
        return await facade.safe_callback_answer(query, "Unknown preset action.", show_alert=True)

    text, buttons = facade.build_presets_view(selected=selected, note=note)
    await facade.edit_message(
        query,
        text,
        buttons=buttons,
        force=True,
        min_interval=0.0,
        parse_mode="html",
        disable_preview=True,
    )

async def spoiler_cmd(event, args, client=None):
    """Toggle global Spoiler Privacy Mode across videos, galleries, contact sheets (photo), and samples.

    Usage:
      `/spoiler` / `/spoiler status` -> show current state
      `/spoiler on` / `/spoiler off` -> toggle globally (persisted in `.settings.json`)
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)

    from bot.workers.handlers.settings import persist_setting

    tok = str(args or "").strip().lower()
    if tok in ("on", "true", "1", "enable"):
        await persist_setting("spoiler_mode", True)
        return await facade.reply_message(
            event,
            "<b>🫣 Spoiler Privacy Mode:</b> <code>🟢 ON</code>\n"
            "<i>All uploaded videos, 10-photo galleries, contact sheets (photo), and samples will be blurred.</i>",
            quote=True,
            parse_mode="html",
        )
    if tok in ("off", "false", "0", "disable"):
        await persist_setting("spoiler_mode", False)
        return await facade.reply_message(
            event,
            "<b>🫣 Spoiler Privacy Mode:</b> <code>🔴 OFF</code>\n"
            "<i>You can still enable per-job spoilers with <code>-spoiler</code> on /add or /l.</i>",
            quote=True,
            parse_mode="html",
        )
    cur = bool(getattr(facade._bot, "spoiler_mode", getattr(facade.conf, "UVS", False)))
    return await facade.reply_message(
        event,
        f"<b>🫣 Spoiler Privacy Mode:</b> <code>{'🟢 ON' if cur else '🔴 OFF'}</code>\n"
        f"<b>Usage:</b> <code>/spoiler on|off</code> (or per-job <code>-spoiler</code>)",
        quote=True,
        parse_mode="html",
    )

async def watermark_cmd(event, args, client=None):
    """Configure optional text or PNG logo watermark overlay (`/wm`).

    Usage:
      `/wm` -> show current watermark status
      `/wm on` | `/wm off` | `/wm clear`
      `/wm text <label>` -> set text watermark
      `/wm pos <top-left|top-right|bottom-left|bottom-right>`
      `/wm opacity <0.1-1.0>`
      Reply to a PNG/image with `/wm set` -> save logo watermark (`fonts/watermark.png`)
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)

    from bot.utils.watermark_utils import (
        VALID_POSITIONS,
        WATERMARK_IMG_PATH,
        is_watermark_configured,
        is_watermark_image_file,
        load_watermark_config,
        save_watermark_config,
    )

    cfg = await file_io(load_watermark_config)
    raw = str(args or "").strip()
    parts = raw.split(maxsplit=1) if raw else []
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub in ("on", "enable", "true", "1"):
        if not await file_io(is_watermark_configured, cfg):
            return await facade.reply_message(
                event,
                "<b>⚠️ No watermark configured yet.</b>\n"
                "Set text via <code>/wm text YourTag</code> or reply to a PNG with <code>/wm set</code>.",
                quote=True,
                parse_mode="html",
            )
        cfg["enabled"] = True
        await change_config("watermark", save_watermark_config, cfg)
        return await facade.reply_message(event, "<b>💧 Watermark:</b> <code>🟢 ON</code>", quote=True, parse_mode="html")

    if sub in ("off", "disable", "false", "0"):
        cfg["enabled"] = False
        await change_config("watermark", save_watermark_config, cfg)
        return await facade.reply_message(event, "<b>💧 Watermark:</b> <code>🔴 OFF</code>", quote=True, parse_mode="html")

    if sub in ("clear", "reset", "del", "delete"):
        old_img = str(cfg.get("image_path") or "").strip()
        cfg["enabled"] = False
        cfg["text"] = ""
        cfg["mode"] = "text"
        cfg["image_path"] = WATERMARK_IMG_PATH
        await change_config("watermark", save_watermark_config, cfg)
        fonts_dir = facade.os.path.dirname(facade.os.path.abspath(WATERMARK_IMG_PATH))
        candidates = {WATERMARK_IMG_PATH}
        if old_img and facade.os.path.dirname(facade.os.path.abspath(old_img)) == fonts_dir:
            candidates.add(old_img)
        for img_p in candidates:
            if img_p and await file_io(facade.os.path.isfile, img_p):
                try:
                    await file_io(facade.os.remove, img_p)
                except OSError:
                    pass
        return await facade.reply_message(event, "<b>🗑 Watermark cleared and disabled.</b>", quote=True, parse_mode="html")

    if sub == "text":
        if not rest:
            return await facade.reply_message(event, "<b>Usage:</b> <code>/wm text YourLabel</code>", quote=True, parse_mode="html")
        cfg["mode"] = "text"
        cfg["text"] = rest[:60]
        await change_config("watermark", save_watermark_config, cfg)
        return await facade.reply_message(
            event,
            f"<b>💧 Text Watermark Saved:</b> <code>{facade.html_escape(cfg['text'])}</code>\n"
            f"<i>Enable globally with <code>/wm on</code> or per job with <code>-wm</code>.</i>",
            quote=True,
            parse_mode="html",
        )

    if sub in ("pos", "position"):
        p_val = rest.lower()
        if p_val not in VALID_POSITIONS:
            return await facade.reply_message(
                event,
                f"<b>⚠️ Invalid position.</b> Choose one of: <code>{', '.join(VALID_POSITIONS)}</code>",
                quote=True,
                parse_mode="html",
            )
        cfg["position"] = p_val
        await change_config("watermark", save_watermark_config, cfg)
        return await facade.reply_message(
            event,
            f"<b>💧 Watermark Position:</b> <code>{facade.html_escape(p_val)}</code>",
            quote=True,
            parse_mode="html",
        )

    if sub in ("opacity", "alpha"):
        try:
            op_v = float(rest)
            if not (0.1 <= op_v <= 1.0):
                raise ValueError
        except ValueError:
            return await facade.reply_message(
                event,
                "<b>⚠️ Opacity must be a number between <code>0.1</code> and <code>1.0</code>.</b>",
                quote=True,
                parse_mode="html",
            )
        cfg["opacity"] = round(op_v, 2)
        await change_config("watermark", save_watermark_config, cfg)
        return await facade.reply_message(
            event,
            f"<b>💧 Watermark Opacity:</b> <code>{cfg['opacity']}</code>",
            quote=True,
            parse_mode="html",
        )

    if sub == "set":
        if not getattr(event, "is_reply", False):
            return await facade.reply_message(
                event,
                "<b>⚠️ Reply to a PNG/image</b> with <code>/wm set</code> to save a logo watermark.",
                quote=True,
                parse_mode="html",
            )
        rep = await event.get_reply_message()
        if not rep:
            return await facade.reply_message(event, "<b>⚠️ Replied message not found.</b>", quote=True, parse_mode="html")
        dl_res = None
        try:
            if hasattr(rep, "download_media"):
                dl_res = await facade._atomic_download_replace(
                    lambda p: rep.download_media(file=p),
                    WATERMARK_IMG_PATH,
                    validate=is_watermark_image_file,
                )
        except Exception as exc:
            return await facade.reply_message(
                event,
                f"<b>❌ Failed saving watermark image:</b> <code>{facade.html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )
        if not dl_res or not await file_io(facade.os.path.isfile, dl_res):
            return await facade.reply_message(event, "<b>⚠️ Replied message does not contain an image.</b>", quote=True, parse_mode="html")
        cfg["mode"] = "image"
        cfg["image_path"] = str(dl_res)
        await change_config("watermark", save_watermark_config, cfg)
        return await facade.reply_message(
            event,
            f"<b>💧 Image Watermark Saved</b> (<code>{facade.html_escape(str(dl_res))}</code>)\n"
            f"<i>Enable globally with <code>/wm on</code> or per job with <code>-wm</code>.</i>",
            quote=True,
            parse_mode="html",
        )

    # Default: status card
    configured = await file_io(is_watermark_configured, cfg)
    mode_desc = (
        f"Image (<code>{facade.html_escape(cfg['image_path'])}</code>)"
        if cfg.get("mode") == "image"
        else f"Text (<code>{facade.html_escape(cfg.get('text') or '(unset)')}</code>)"
    )
    return await facade.reply_message(
        event,
        f"<b>💧 Watermark Status</b>\n"
        f"• <b>Enabled:</b> <code>{'🟢 ON' if cfg.get('enabled') else '🔴 OFF'}</code>\n"
        f"• <b>Configured:</b> <code>{'Yes' if configured else 'No'}</code>\n"
        f"• <b>Mode:</b> {mode_desc}\n"
        f"• <b>Position:</b> <code>{facade.html_escape(cfg['position'])}</code> | "
        f"<b>Opacity:</b> <code>{cfg['opacity']}</code>\n\n"
        f"<b>Usage:</b>\n"
        f"<code>/wm text &lt;label&gt;</code> · <code>/wm set</code> (reply PNG)\n"
        f"<code>/wm pos bottom-right</code> · <code>/wm opacity 0.45</code> · <code>/wm on|off|clear</code>",
        quote=True,
        parse_mode="html",
    )

async def testcmd_cmd(event, args, client=None):
    """Dry-run validate an FFmpeg template against a 0.5s synthetic lavfi clip (`/testcmd`).

    Usage:
      `/testcmd` -> test current active `ffmpeg.txt`
      `/testcmd <preset_name>` -> test a saved preset
      `/testcmd <ffmpeg ... {} ... {}>` -> test an inline command (or reply to one)
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)

    from bot.utils.preset_utils import (
        get_active_ffmpeg_command,
        validate_ffmpeg_template,
    )

    raw = str(args or "").strip()
    if not raw and getattr(event, "is_reply", False):
        rep = await event.get_reply_message()
        raw = (getattr(rep, "text", None) or getattr(rep, "raw_text", None) or "").strip()

    label = "Inline Command"
    if not raw:
        raw = get_active_ffmpeg_command()
        label = "Active ffmpeg.txt"
    elif " " not in raw:
        pre = facade.get_preset(raw)
        if pre and pre.get("command"):
            label = f"Preset '{pre['name']}'"
            raw = pre["command"]

    status = await facade.reply_message(
        event,
        f"<b>🧪 Dry-Running <code>{facade.html_escape(label)}</code></b> against 0.5s synthetic clip…",
        quote=True,
        parse_mode="html",
    )
    ok, elapsed_s, detail = await validate_ffmpeg_template(raw)
    if ok:
        out_html = (
            f"<b>✅ FFmpeg Dry-Run Passed</b> (<code>{facade.html_escape(label)}</code>)\n"
            f"• <code>{facade.html_escape(detail)}</code>\n"
            f"<pre><code>{facade.html_escape(raw[:700])}</code></pre>"
        )
    else:
        out_html = (
            f"<b>❌ FFmpeg Dry-Run Failed</b> (<code>{facade.html_escape(label)}</code> · <code>{elapsed_s:.2f}s</code>)\n"
            f"<pre><code>{facade.html_escape(detail)}</code></pre>"
        )
    if status:
        await facade.edit_message(status, out_html, force=True, min_interval=0.0, parse_mode="html")
    else:
        await facade.reply_message(event, out_html, quote=True, parse_mode="html")
