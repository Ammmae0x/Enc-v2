"""Lifecycle, restart, update, nuke, pause, group permissions, and cleanup handlers."""

from __future__ import annotations


def _strip_confirm_force_flag(args: str | None) -> tuple[bool, str]:
    """Return `(force_confirmed, remaining_args)` stripping `-y` / `--force` tokens."""
    tokens = str(args or "").split()
    force = False
    kept = []
    for tok in tokens:
        if tok.lower() in ("-y", "--yes", "--force"):
            force = True
        else:
            kept.append(tok)
    return force, " ".join(kept).strip()

async def _execute_nuke_action(reply_fn) -> None:
    from . import manage as facade
    if not facade._bot.docker_deployed:
        await reply_fn("<b>☢️ Nuked:</b> <code>Exited.</code>")
    else:
        rst = await reply_fn("<b>☢️ Trying To Nuke…</b>")
        await facade.asyncio.sleep(1)
        if rst is not None:
            await facade.edit_message(
                rst,
                "<b>☢️ Nuked!</b>",
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )

    try:
        await facade.clean_all_qb()
    except Exception as exc:
        facade.LOGS.debug(f"[nuke] qBittorrent cleanup skipped: {exc}")

    try:
        from bot.startup.after import on_termination

        await on_termination(exit_process=False)
    except Exception as exc:
        facade.LOGS.warning(f"[nuke] Graceful termination flush warning: {exc}")

    try:
        from bot.utils.os_utils import clean_inactive_workspace_dirs

        clean_inactive_workspace_dirs()
    except Exception as exc:
        facade.LOGS.warning(f"[nuke] Workspace cleanup warning: {exc}")

    facade.sys.exit(0)

async def nuke(event, args, client):
    """Stop/Nuke bot. Requires inline confirmation unless `-y` or `--force` is passed."""
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.msg_sleep_delete(event, "😂", time=5, del_rep=True)
    try:
        force, _ = facade._strip_confirm_force_flag(args)
        if not force:
            async def _on_nuke(query, _entry):
                uid, _, _, _ = facade.extract_callback_identity(query)
                if not facade.user_is_owner(uid):
                    return await facade.safe_callback_answer(query, "Owner only!", show_alert=True)
                await facade._execute_nuke_action(
                    lambda txt: facade.edit_message(query, txt, buttons=[], force=True, min_interval=0.0, parse_mode="html")
                )

            token = facade.create_confirmation_token(
                "nuke",
                event.sender_id,
                facade.extract_chat_id(event),
                on_confirm=_on_nuke,
            )
            prompt = (
                "<b>⚠️ Confirm Bot Nuke</b>\n"
                "This will purge qBittorrent tasks, wipe workspace files, and shut down the bot.\n\n"
                "<i>Tip: Pass <code>/nuke -y</code> to skip confirmation. Expires in 60s.</i>"
            )
            return await facade.reply_message(
                event,
                prompt,
                quote=True,
                buttons=facade.build_confirm_keyboard(token, "☢️ Yes, Nuke Bot"),
                parse_mode="html",
            )

        await facade._execute_nuke_action(
            lambda txt: facade.reply_message(event, txt, quote=True, parse_mode="html")
        )
    except Exception as _exc:
        await event.reply("Error Occurred")
        await facade.logger(_exc)

async def restart(event, args, client):
    """Restart the bot after draining active resources."""
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    try:
        rst = await event.reply("`Trying To Restart`")
        await facade.asyncio.sleep(1)
        rst_msg = "Restarting Please Wait…"
        edited_rst = await facade.edit_message(rst, f"`{rst_msg}`")
        if edited_rst:
            rst = edited_rst
        rst_cid = facade.extract_chat_id(rst, fallback=getattr(event, "chat_id", None))
        rst_mid = facade.extract_message_id(rst)
        message = f"{rst_cid}:{rst_mid}" if (rst_cid and rst_mid) else str(rst)
        await facade.enquoter(rst_msg, rst)
        try:
            await facade.asyncio.wait_for(facade.clean_all_qb(), timeout=2.0)
        except Exception:
            pass
        await facade.re_x("restart", message)
    except Exception as _exc:
        await event.reply("Error Occurred")
        await facade.logger(_exc)

async def update2(client, message):
    """Fetches latest update for bot"""
    from . import manage as facade

    try:
        sender_id = getattr(getattr(message, "from_user", None), "id", None) or getattr(
            message, "sender_id", None
        )
        if not facade.user_is_owner(sender_id):
            return await facade.try_delete(message)
        from bot.config import is_railway_environment

        command = getattr(message, "command", None)
        if isinstance(command, (list, tuple)) and command:
            args = " ".join(str(part) for part in command[1:]).strip().casefold()
        else:
            text = str(getattr(message, "text", "") or "").split(maxsplit=1)
            args = text[1].strip().casefold() if len(text) == 2 else ""
        if is_railway_environment():
            from bot.utils.deployment_revision import runtime_revision
            from bot.utils.drain_state import drain_message, drain_status, set_drain

            # Railway deploys immutable GitHub builds. Never drain destructively,
            # clean download files or restart a container to run a no-op updater.
            if args in ("", "status"):
                revision = runtime_revision(getattr(facade._bot, "repo_branch", None))
                status = drain_status()
                return await message.reply(
                    f"Railway deployment · Revision: {revision.label or 'Unknown'}\n"
                    f"Maintenance: {drain_message(status)}\n\n"
                    "Updates are deployed by Railway, not in-container Git.\n"
                    "/update prepare — wait for active work and durable queue writes.\n"
                    "/update cancel — release maintenance only.\n"
                    "Deploy from Railway only after the bot reports Drained."
                )
            if args == "prepare":
                status = set_drain(True, owner=sender_id)
                return await message.reply(
                    f"{drain_message(status)}\n"
                    "Wait for Drained before deploying from Railway. "
                    "No restart or deployment has been triggered."
                )
            if args == "cancel":
                status = set_drain(False, owner=sender_id)
                return await message.reply(
                    f"{drain_message(status)} Other pause reasons are unchanged."
                )
            return await message.reply("Usage: /update [status|prepare|cancel]")
        if args:
            return await message.reply("Usage on a local installation: /update")
        upt_mess = "Updating…"
        reply = await message.reply(f"`{upt_mess}`")
        await facade.enquoter(upt_mess, reply)
        try:
            await facade.asyncio.wait_for(facade.clean_all_qb(), timeout=2.0)
        except Exception:
            pass
        await facade.updater(reply)
    except Exception as _exc:
        await facade.logger(_exc)
        try:
            await facade.reply_message(message, f"`❌ Update failed: {str(_exc).replace('`', '')[:300]}`", quote=True)
        except Exception:
            pass

async def clean_all_aria2():
    from . import manage as facade
    aria2 = await facade.sync_to_async(facade.get_aria2)
    if aria2:
        downloads = await facade.sync_to_async(aria2.get_downloads)
        await facade.asyncio.sleep(3)
        await facade.sync_to_async(
            aria2.remove, downloads, force=True, files=True, clean=True
        )

async def clean_all_qb():
    from . import manage as facade
    qb = await facade.sync_to_async(facade.get_qbclient)
    for torrent in await facade.sync_to_async(qb.torrents_info):
        print(f"{torrent.hash[-6:]}: {torrent.name} ({torrent.state})")
        await facade.sync_to_async(
            qb.torrents_delete, delete_files=True, torrent_hashes=torrent.hash
        )

def _persist_runtime_setting(key: str, value) -> None:
    """Persist a runtime setting when `key` is allowlisted."""
    from . import manage as facade

    try:
        from bot.workers.handlers.settings import (
            ALLOWLISTED_SETTING_KEYS,
            update_runtime_setting,
        )

        if key in ALLOWLISTED_SETTING_KEYS:
            update_runtime_setting(key, value)
    except Exception as exc:
        facade.LOGS.debug(f"[manage] Settings persistence skipped for {key}: {exc}")

async def _execute_clean_queue() -> str:
    from . import manage as facade
    from bot import batch_lock, queue_lock
    from bot.utils.bot_utils import encode_info as einfo
    from bot.utils.queue_query import clear_queue_undo_snapshot
    from bot.utils.queue_utils import QUEUE_SAVE_ERROR, QueueSnapshot, bump_queue_version
    from bot.workers.auto import transcode
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.downloaders.dl_helpers import cancel_prefetch
    from bot.workers.handlers.queue import sync_active_queue_uids

    async with queue_lock, batch_lock:
        before = QueueSnapshot(deleting=True)
        queue = facade.get_queue()
        protected_qids: set = set(upload_pipeline.in_flight_qids or ())
        active_id = getattr(einfo, "queue_id", None)
        if active_id is not None and active_id in queue:
            protected_qids.add(active_id)

        removed_keys = [k for k in list(queue.keys()) if k not in protected_qids]
        count = len(removed_keys)
        for k in removed_keys:
            queue.pop(k, None)

        bqueue = facade.get_bqueue()
        if not protected_qids:
            bqueue.clear()
        else:
            for bk in [k for k in list(bqueue.keys()) if k not in protected_qids]:
                bqueue.pop(bk, None)

        for mk in [k for k in list(facade._bot.queue_meta.keys()) if k not in protected_qids]:
            facade._bot.queue_meta.pop(mk, None)

        protected_override_keys = set(protected_qids)
        for pk in protected_qids:
            if isinstance(pk, tuple) and len(pk) == 2:
                protected_override_keys.add(f"{pk[0]}:{pk[1]}")
                protected_override_keys.add(str(pk))

        for ok in [k for k in list(facade._bot.job_map_overrides.keys()) if k not in protected_override_keys]:
            facade._bot.job_map_overrides.pop(ok, None)
        for ak in [k for k in list(transcode._job_attempts.keys()) if k not in protected_override_keys]:
            transcode._job_attempts.pop(ak, None)

        if not await before.persist(facade.save2db_queue_and_batches, finalize_removals=False):
            return QUEUE_SAVE_ERROR
        removed = before.record_removals()
        sync_active_queue_uids()
        clear_queue_undo_snapshot()
        bump_queue_version()
        if not protected_qids:
            cancel_prefetch(force=True)
        else:
            for qid in removed_keys:
                cancel_prefetch(target_qid=qid)
        await before.discard_removed_subtitles(removed)

    if protected_qids:
        return (
            f"<b>🧹 Cleared pending queued items</b> (<code>{count}</code> removed, "
            f"<code>{len(protected_qids)}</code> active/in-flight preserved)."
        )
    return f"<b>🧹 Cleared ALL queued items</b> (<code>{count}</code> removed)."

async def _execute_clean_all() -> str:
    from . import manage as facade
    from bot import batch_lock, queue_lock
    from bot.utils.queue_query import clear_queue_undo_snapshot
    from bot.utils.queue_utils import QUEUE_SAVE_ERROR, QueueSnapshot, bump_queue_version
    from bot.workers.auto import transcode
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.downloaders.dl_helpers import cancel_prefetch
    from bot.workers.encoders.encode import kill_all_active_encoders
    from bot.workers.handlers.queue import sync_active_queue_uids

    await kill_all_active_encoders(grace_timeout=1.2)
    stopped = await upload_pipeline.cancel_all(timeout=1.0)
    if stopped is False:
        return (
            "<b>⚠️ Partial Cleanup</b>\n"
            "Active upload worker did not stop in time; queue and workspace were preserved to avoid corrupting in-flight files."
        )
    async with queue_lock, batch_lock:
        before = QueueSnapshot(deleting=True)
        q_count = len(facade.get_queue())
        facade.get_bqueue().clear()
        facade.get_queue().clear()
        facade._bot.queue_meta.clear()
        facade._bot.job_map_overrides.clear()
        transcode._job_attempts.clear()
        if not await before.persist(facade.save2db_queue_and_batches):
            return QUEUE_SAVE_ERROR
        sync_active_queue_uids()
        clear_queue_undo_snapshot()
        bump_queue_version()
    cancel_prefetch(force=True)
    await facade.qclean()
    await facade.clean_all_aria2()
    try:
        await facade.clean_all_qb()
    except Exception:
        pass
    return f"<b>🧹 Workspace Cleaned</b>\nCleared <code>{q_count}</code> queued job(s), stopped active processes, and wiped temporary/cached downloads."

async def clean(event, args, client):
    """
    Cleans:
        all files in known working directories
        queued items
        encoding processes
        cached files - if caching is enabled

    Or:
    if 'aria2' is specified;
        cleans only files downloaded by aria2
            Not advised if you're currently encoding.
    if 'ffmpeg' is specified;
        kills all ffmpeg processes
            Not advised if you're running multiple ffmpeg process.
    if 'queue' is specified;
        clears all queued items.
            Not advised if encoding as already started, use /clear all instead
    Pass `-y` or `--force` to skip inline confirmation.
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    try:
        force, cleaned_arg = facade._strip_confirm_force_flag(args)
        low_arg = cleaned_arg.casefold()
        if low_arg == "ffmpeg":
            facade.kill_process("ffmpeg")
            return await facade.reply_message(event, "<b>🛑 Killed all <code>ffmpeg</code> processes.</b>", quote=True, parse_mode="html")
        if low_arg == "queue":
            if not force:
                q_count = len(facade.get_queue())
                async def _on_clean_q(query, _entry):
                    uid, _, _, _ = facade.extract_callback_identity(query)
                    if not facade.user_is_owner(uid):
                        return await facade.safe_callback_answer(query, "Owner only!", show_alert=True)
                    msg = await facade._execute_clean_queue()
                    await facade.edit_message(query, msg, buttons=[], force=True, min_interval=0.0, parse_mode="html")

                token = facade.create_confirmation_token("clean_queue", event.sender_id, facade.extract_chat_id(event), on_confirm=_on_clean_q)
                return await facade.reply_message(
                    event,
                    f"<b>⚠️ Confirm Queue Wipe</b>\nThis will clear all <code>{q_count}</code> queued job(s) &amp; batches.\n\n<i>Pass <code>/clean queue -y</code> to skip confirmation. Expires in 60s.</i>",
                    quote=True,
                    buttons=facade.build_confirm_keyboard(token, "🧹 Clear All Queue"),
                    parse_mode="html",
                )
            msg = await facade._execute_clean_queue()
            return await facade.reply_message(event, msg, quote=True, parse_mode="html")

        if low_arg in ("aria", "aria2"):
            await facade.clean_all_aria2()
            return await facade.reply_message(event, "<b>🧹 Cleaned up all aria2 files.</b>", quote=True, parse_mode="html")
        if low_arg in ("qbit", "qbittorrent", "qb"):
            await facade.clean_all_qb()
            return await facade.reply_message(event, "<b>🧹 Cleaned up all qBittorrent files.</b>", quote=True, parse_mode="html")
        if low_arg not in ("", "all"):
            return await facade.reply_message(
                event,
                f"<b>Unknown /clean target:</b> <code>{facade.html_escape(cleaned_arg)}</code>\n"
                "Use <code>/clean</code>, <code>/clean all</code>, <code>/clean queue</code>, <code>/clean ffmpeg</code>, <code>/clean aria</code>, or <code>/clean qbit</code>.",
                quote=True,
                parse_mode="html",
            )

        if not force:
            q_count = len(facade.get_queue())
            async def _on_clean_all(query, _entry):
                uid, _, _, _ = facade.extract_callback_identity(query)
                if not facade.user_is_owner(uid):
                    return await facade.safe_callback_answer(query, "Owner only!", show_alert=True)
                await facade.edit_message(query, "<b>🧹 Cleaning workspace &amp; stopping encodes…</b>", buttons=[], force=True, min_interval=0.0, parse_mode="html")
                msg = await facade._execute_clean_all()
                await facade.edit_message(query, msg, buttons=[], force=True, min_interval=0.0, parse_mode="html")

            token = facade.create_confirmation_token("clean_all", event.sender_id, facade.extract_chat_id(event), on_confirm=_on_clean_all)
            return await facade.reply_message(
                event,
                f"<b>⚠️ Confirm Full Clean</b>\nStops active encodes, clears <code>{q_count}</code> queued job(s), and wipes downloads/encode/aria2/qBit files.\n\n<i>Pass <code>/clean -y</code> to skip confirmation. Expires in 60s.</i>",
                quote=True,
                buttons=facade.build_confirm_keyboard(token, "🧹 Yes, Clean All"),
                parse_mode="html",
            )

        msg = await facade._execute_clean_all()
        await facade.reply_message(event, msg, quote=True, parse_mode="html")
        return
    except Exception as e:
        await facade.logger(e)
        await facade.reply_message(event, f"<b>🚨 Clean Error:</b> <pre><code>{facade.html_escape(str(e))}</code></pre>", quote=True, parse_mode="html")

async def allowgroupenc(event, args, client):
    """
    Turns on group encoding on and off;
    Group encoding allows bot to:
        - Download & encode files in group (doesn't affect the /leech command)
        - Set thumbnails in group.

    Required arguments:
        - off/disable (disable group encode)
        - on/enable (enable group encode)
        <All arguments are not case sensitive.>
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await event.delete()
    groupenc = facade.get_var("groupenc")

    if not args:
        if groupenc:
            return await event.reply("`Encoding in group is enabled.`")
        else:
            return await event.reply("`Encoding in group is disabled.`")

    if args.casefold() == "off" or args.casefold() == "disable":
        if not groupenc:
            return await event.reply("**Already turned off**")
        groupenc.clear()
        await event.reply("**Turned off Successfully**")
    if args.casefold() == "on" or args.casefold() == "enable":
        if groupenc:
            return await event.reply("**Already turned on**")
        groupenc.append(1)
        await event.reply(
            "**Group Encoding Turned on Successfully**\n__Persists till bot restarts!__"
        )

async def pause(event, args, client):
    """
    Pause bot;
    Prevent bot from encoding for a specified duration.
    muxing and renaming are not paused.
    Arguments:
        - A number
            • for instance: /pause 900 to pause for 900 seconds or;
              /pause 0 to pause indefinitely till you cancel with /pause off"
        - off/disable (To unpause)
        - no argument; (To check state)
    """
    from . import manage as facade

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    try:
        action = str(args or "").strip().casefold()
        if action == "drain":
            if "maintenance" in facade._bot.paused:
                return await event.reply("Already drained and paused.")
            facade._bot.draining = True
            facade._bot.drain_owner = event.sender_id
            return await event.reply("Draining active work. New jobs will wait.")
        if action in ("cancel", "off", "disable") and (facade._bot.draining or "maintenance" in facade._bot.paused):
            facade._bot.draining = False
            facade._bot.paused[:] = [p for p in facade._bot.paused if p != "maintenance"]
            return await event.reply("Maintenance pause cancelled.")
        if action == "cancel":
            return await event.reply("No drain in progress.")
        if not args:
            if facade._bot.draining or "maintenance" in facade._bot.paused:
                return await event.reply("Draining" if facade._bot.draining else "Drained and paused")
            if 0 in facade._bot.paused:
                reply = "**Pause Status:** `Bot is currently paused.`"
            elif facade.dl_pause in facade._bot.paused:
                if facade.has_active_pause_lease(facade.dl_pause):
                    reply = "**Pause Status:** `Temporarily paused during multi-link ingestion (dl_pause).`"
                else:
                    reply = "**Pause Status:** `Stale internal download pause (dl_pause) is blocking queue. Use /pause off to clear.`"
            elif facade.get_pause_status() is not None:
                reply = f"**Pause Status:** `Internal pause state active: {facade.get_pause_status()}`"
            else:
                reply = "**Pause Status:** `Bot is not paused.`"
            return await event.reply(reply)
        elif args.casefold() in ("disable", "off"):
            from bot.workers.auto.schedule import WINDOW_PAUSE_STATUS

            if getattr(facade._bot, "pause_after_current", False):
                facade._bot.pause_after_current = False
            if 0 in facade._bot.paused:
                facade.entime.stop_timer()
                reply = "**Pausing Cancelled**"
            elif facade.dl_pause in facade._bot.paused:
                if facade.has_active_pause_lease(facade.dl_pause):
                    reply = "**Cannot unpause:** `Multi-link ingestion (dl_pause) is actively running.`"
                else:
                    facade._bot.paused[:] = [x for x in facade._bot.paused if x != facade.dl_pause]
                    reply = "**Cleared stale internal download pause (`dl_pause`).**"
            elif WINDOW_PAUSE_STATUS in facade._bot.paused:
                reply = (
                    "**Bot is paused by the scheduled `/window` pause.**\n"
                    "Use `/window off` to disable the active schedule window."
                )
            else:
                reply = "**Bot was not paused**"
            return await event.reply(reply)
        elif not args.isdigit():
            return await event.reply("No clue as to what " f"'`{args}`' means.")
        args = int(args)
        if args == 0:
            reply = "**Bot has been paused indefinitely.**"
        else:
            reply = f"`Bot has been paused for {facade.time_formatter(args)}`"
        event2 = await event.reply(reply)
        l_msg = await facade.bc_msg(reply, event.sender_id, [event2])
        if not args:
            facade.entime.pause_indefinitely(l_msg)
        else:
            facade.entime.new_timer(args, l_msg)
    except Exception as _exc:
        await facade.logger(_exc)
        try:
            await event.reply("Error Occurred")
        except Exception:
            pass


async def pauseafter(event, args, client=None):
    """Toggle or set one-click Pause After Current Job (`/pauseafter [on|off|status]`)."""
    from . import manage as facade
    from bot.startup.after import set_pause_after_current

    if not facade.user_is_owner(event.sender_id):
        return await facade.try_delete(event)
    raw = str(args or "").strip().casefold()
    current = bool(getattr(facade._bot, "pause_after_current", False))
    if raw == "status":
        state = "armed (queue will pause after the active job finishes)" if current else "disarmed"
        return await event.reply(f"**Pause After Current:** `{state}`")
    if raw in ("on", "enable", "true", "1"):
        target = True
    elif raw in ("off", "disable", "false", "0", "cancel"):
        target = False
    elif not raw:
        target = not current
    else:
        return await event.reply("Usage: `/pauseafter [on|off|status]`")
    await set_pause_after_current(target)
    if target:
        return await event.reply(
            "**⏸ Pause After Current Armed.**\n"
            "The active job will finish normally, lookahead prefetch is suppressed, "
            "and the queue will pause before the next job starts."
        )
    return await event.reply("**▶️ Pause After Current Disarmed.**")

async def fc_forward(msg, args, client):
    """Forwards replied message to conf.FCHANNEL"""
    from . import manage as facade

    if msg.from_user:
        if not facade.user_is_owner(msg.from_user.id):
            return
    else:
        if msg.chat.id != facade.conf.FCHANNEL:
            return
    try:
        if not facade.conf.FCHANNEL:
            return await msg.reply("`conf.FCHANNEL var not set.`")
        if not msg.reply_to_message:
            return await msg.reply("`Reply with a message to forward to conf.FCHANNEL`")
        f_msg = msg.reply_to_message
        await facade.tg_gate.execute(
            f_msg.copy,
            chat_id=facade.conf.FCHANNEL,
            priority=facade.tg_gate.PRIORITY_NORMAL,
            max_retries=2,
        )
        rep = await msg.reply("`Forwarded succesfully.`")
        if args:
            await facade.try_delete(msg)
            await facade.try_delete(rep)
    except Exception as _exc:
        await facade.logger(_exc)
        try:
            await msg.reply(f"`❌ Forward failed: {str(_exc).replace('`', '')[:300]}`")
        except Exception:
            pass
