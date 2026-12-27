"""Telegram handlers for /tracks picker, /norm audio normalization, and /hardsub subtitle burn-in."""

from __future__ import annotations

from typing import Any


async def _handle_tracks_rule_subcmd(event, tokens: list[str]) -> Any:
    """Handle `/tracks rule [show|on|off|reset|audio=...|sub=...|max_audio=...|drop_commentary=...|drop_pgs=...|default_audio=...|default_sub=...]`."""
    from . import media_tools as facade

    from bot.utils.track_utils import (
        default_track_policy,
        format_track_policy_html,
        get_track_policy,
        normalize_track_policy,
    )
    from bot.workers.handlers.settings import persist_setting

    sender_id = facade._get_sender_id(event)
    pol = get_track_policy()
    if not tokens or (len(tokens) == 1 and tokens[0].lower() in ("show", "status", "view")):
        return await facade.reply_message(event, format_track_policy_html(pol), quote=True, parse_mode="html")

    if not facade.user_is_owner(sender_id):
        return await facade.reply_message(
            event, "<b>🔒 Only the owner can modify track auto-selector rules.</b>", quote=True, parse_mode="html"
        )

    updated = dict(pol)
    explicit_enabled: bool | None = None
    errors_list: list[str] = []
    for tok in tokens:
        low = tok.strip().lower()
        if low in ("on", "enable", "enabled"):
            updated["enabled"] = True
            explicit_enabled = True
        elif low in ("off", "disable", "disabled"):
            updated["enabled"] = False
            explicit_enabled = False
        elif low == "reset":
            updated = default_track_policy()
            explicit_enabled = False
        elif "=" in tok:
            k_raw, v_raw = tok.split("=", 1)
            k = k_raw.strip().lower()
            v = v_raw.strip()
            v_low = v.lower()
            if k in ("audio", "audio_langs", "a"):
                updated["audio_langs"] = [] if v_low in ("all", "any", "*") else v
                if explicit_enabled is None:
                    updated["enabled"] = True
            elif k in ("sub", "subs", "sub_langs", "s"):
                updated["sub_langs"] = [] if v_low in ("all", "any", "*") else v
                if explicit_enabled is None:
                    updated["enabled"] = True
            elif k in ("max_audio", "max_audio_tracks"):
                try:
                    updated["max_audio_tracks"] = max(0, int(v))
                except ValueError:
                    errors_list.append(f"Invalid max_audio={v}")
            elif k in ("drop_commentary", "commentary"):
                updated["drop_commentary"] = v_low in ("on", "true", "1", "yes", "drop")
            elif k in ("drop_pgs", "drop_pgs_on_mp4", "pgs"):
                updated["drop_pgs_on_mp4"] = v_low in ("on", "true", "1", "yes", "drop")
            elif k in ("default_audio", "def_audio"):
                updated["default_audio_lang"] = "" if v_low in ("none", "off", "-") else v
            elif k in ("default_sub", "def_sub"):
                updated["default_sub_lang"] = "" if v_low in ("none", "off", "-") else v
            else:
                errors_list.append(f"Unknown key '{k_raw}'")
        else:
            errors_list.append(f"Unknown token '{tok}'")

    if errors_list:
        return await facade.reply_message(
            event,
            f"<b>⚠️ Invalid <code>/tracks rule</code> args:</b> <code>{facade.html_escape('; '.join(errors_list))}</code>\n\n"
            + format_track_policy_html(pol),
            quote=True,
            parse_mode="html",
        )

    if explicit_enabled is not None:
        updated["enabled"] = explicit_enabled
    saved_pol = await persist_setting("track_policy", normalize_track_policy(updated))
    return await facade.reply_message(
        event,
        "<b>✅ Track auto-selector rule updated.</b>\n\n" + format_track_policy_html(saved_pol),
        quote=True,
        parse_mode="html",
    )

async def tracks_cmd(event, args, client):
    """
    Inspect video/audio/subtitle streams and interactively toggle tracks to keep,
    or configure global declarative auto-selection rules (`/tracks rule ...`).
    Usage:
      Reply to a video/document or pass a direct URL: /tracks
      Configure auto rules: /tracks rule on audio=jpn,eng sub=eng max_audio=2 drop_commentary=on
    """
    from . import media_tools as facade

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    pos = [a for a in facade._tokenize_cli(args or "") if a.strip()]
    if pos and pos[0].lower() in ("rule", "rules", "policy"):
        return await facade._handle_tracks_rule_subcmd(event, pos[1:])
    work_dir = facade.os.path.join("temp", f"tracks_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Inspecting media tracks…`")
    handoff_to_session = False
    try:
        src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        meta = await facade.probe_media_details(src)
        streams = facade.extract_picker_streams(meta)
        if not streams:
            return await facade.edit_message(status_msg, "`No selectable video/audio/subtitle streams found.`", force=True, min_interval=0.0)

        rep_info = None
        has_tg_media = False
        if reply_target is not None:
            r_cid = facade.extract_chat_id(reply_target)
            r_mid = getattr(reply_target, "id", None)
            if r_cid and r_mid:
                rep_info = (r_cid, int(r_mid))
                has_tg_media = bool(getattr(reply_target, "video", None) or getattr(reply_target, "document", None))

        token = facade.create_track_session(
            owner_id=sender_id,
            src=src,
            display_name=disp_name or "video",
            work_dir=work_dir,
            streams=streams,
            reply_msg_info=rep_info,
            has_telegram_media=has_tg_media,
            download_obj=download_obj,
        )
        sess = facade.get_track_session(token)
        handoff_to_session = True
        await facade.edit_message(
            status_msg,
            facade.build_tracks_text(sess),
            buttons=facade.build_tracks_keyboard(token, sess),
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(
            status_msg,
            f"<b>🚨 Track inspection failed:</b> <code>{facade.html_escape(str(exc)[:1000])}</code>",
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        if not handoff_to_session:
            if download_obj:
                try:
                    await download_obj.clean_download()
                except Exception:
                    pass
            await facade.async_rmtree(work_dir)

async def tracks_callback(client, query):
    """Handle interactive /tracks inline buttons (`trk_<action>_<token>[_<idx>]`)."""
    from . import media_tools as facade

    user_id, chat_id, msg_id, data = facade.extract_callback_identity(query)
    if not facade.user_is_allowed(user_id):
        return await facade.safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    parts = data.split("_")
    if len(parts) < 3 or parts[0] != "trk":
        return await facade.safe_callback_answer(query, "Invalid track action.", show_alert=True)

    action = parts[1]
    token = parts[2]
    sess = facade.get_track_session(token)
    if not sess:
        return await facade.safe_callback_answer(query, "Track session expired. Run /tracks again.", show_alert=True)

    owner_id = sess.get("owner_id")
    if not (facade.user_is_owner(user_id) or (owner_id is not None and user_id == owner_id)):
        return await facade.safe_callback_answer(query, "Only the requester or owner can edit this session.", show_alert=True)

    if action == "x":
        popped = facade.pop_track_session(token, cleanup_dir=False)
        await facade.cleanup_track_session_async(popped, cleanup_dir=True)
        await facade.safe_callback_answer(query, "Closed.")
        try:
            if hasattr(query, "message") and query.message is not None:
                await facade.tg_gate.execute(query.message.delete, max_retries=1, raise_on_flood=False)
            elif hasattr(query, "delete"):
                await facade.tg_gate.execute(query.delete, max_retries=1, raise_on_flood=False)
        except Exception:
            pass
        return

    if action in ("p", "t"):
        if len(parts) != 4 or not parts[3].isascii() or not parts[3].isdigit():
            return await facade.safe_callback_answer(query, "Invalid page or stream.", show_alert=True)
        index = int(parts[3])
        if action == "p":
            sess["page"] = index
        else:
            for st in sess.get("streams") or []:
                if int(st["index"]) == index:
                    st["selected"] = not bool(st.get("selected"))
                    break
        await facade.safe_callback_answer(query)
        await facade.edit_message(
            query,
            facade.build_tracks_text(sess),
            buttons=facade.build_tracks_keyboard(token, sess),
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
        return

    map_args = facade.build_map_args_from_selection(sess.get("streams") or [])
    if not map_args:
        return await facade.safe_callback_answer(query, "Select at least one track!", show_alert=True)

    if action == "s":
        facade.set_pending_next_map(map_args)
        popped = facade.pop_track_session(token, cleanup_dir=False)
        await facade.cleanup_track_session_async(popped, cleanup_dir=True)
        await facade.safe_callback_answer(query, "✅ Saved track map for next encode!", show_alert=True)
        await facade.edit_message(
            query,
            f"<b>📌 Saved Track Map for Next Encode:</b>\n<code>{facade.html_escape(' '.join(map_args))}</code>\n\n<i>(Next queued job will apply these <code>-map</code> streams automatically.)</i>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    if action == "q":
        rep_info = sess.get("reply_msg_info")
        if sess.get("has_telegram_media") and rep_info:
            r_cid, r_mid = rep_info
            try:
                from bot.workers.handlers.queue import pencode

                media = await facade._resolve_pyro_message(client, r_cid, int(r_mid))
                if media is None:
                    return await facade.safe_callback_answer(
                        query, "Original media message could not be fetched.", show_alert=True
                    )
                queued_res = await pencode(media, None, user_id, track_map=map_args)
                is_queued = queued_res is not False and (
                    not isinstance(queued_res, bool) or (r_cid, int(r_mid)) in facade.get_queue()
                )
                if not is_queued:
                    await facade.safe_callback_answer(
                        query,
                        "Could not queue encode (duplicate, unsupported file, or groupenc disabled).",
                        show_alert=True,
                    )
                    return
                popped = facade.pop_track_session(token, cleanup_dir=False)
                await facade.cleanup_track_session_async(popped, cleanup_dir=True)
                await facade.safe_callback_answer(query, "✅ Queued encode with selected tracks!", show_alert=True)
                await facade.edit_message(
                    query,
                    f"<b>➕ Queued Encode with Custom Map:</b>\n<code>{facade.html_escape(' '.join(map_args))}</code>",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                )
                return
            except Exception as exc:
                await facade.logger(exc)
                return await facade.safe_callback_answer(query, f"Failed to queue: {exc}", show_alert=True)

        facade.set_pending_next_map(map_args)
        popped = facade.pop_track_session(token, cleanup_dir=False)
        await facade.cleanup_track_session_async(popped, cleanup_dir=True)
        await facade.safe_callback_answer(query, "Map saved for your next /l job!", show_alert=True)
        await facade.edit_message(
            query,
            f"<b>📌 Saved Track Map for Next <code>/l</code> Job:</b>\n<code>{facade.html_escape(' '.join(map_args))}</code>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    if action == "m":
        work_dir = sess.get("work_dir") or facade.os.path.join("temp", f"tracks_{facade.uuid.uuid4().hex[:8]}")
        facade.pop_track_session(token, cleanup_dir=False)
        try:
            # Once retired, this handler owns cleanup even if the first
            # callback response is cancelled before FFmpeg starts.
            await facade.safe_callback_answer(query, "Remuxing selected tracks…")
            facade.os.makedirs(work_dir, exist_ok=True)
            disp_name = facade.sanitize_filename(sess.get("display_name") or "remux.mkv")
            stem, ext = facade.os.path.splitext(disp_name)
            out_ext = ext if ext.lower() in (".mkv", ".mp4", ".mov") else ".mkv"
            out_name = f"{stem}_[Tracks]{out_ext}"
            out_path = facade.os.path.join(work_dir, out_name)

            await facade.edit_message(
                query,
                f"<b>✂️ Remuxing selected tracks</b> (<code>{facade.html_escape(' '.join(map_args))}</code>)…",
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
            selected_streams = [st for st in (sess.get("streams") or []) if st.get("selected")]
            keep_attachments = any(
                str(st.get("type") or st.get("codec_type") or "").lower() == "subtitle"
                for st in selected_streams
            )
            argv = facade.build_remux_selected_argv(
                sess["src"], out_path, map_args, keep_subtitle_attachments=keep_attachments,
            )
            async with facade.get_media_tool_semaphore():
                rc, _, err_txt = await facade.run_subprocess_exec(argv, timeout=600.0)
            if rc != 0 or not facade.os.path.isfile(out_path) or facade.os.path.getsize(out_path) == 0:
                await facade.edit_message(
                    query,
                    f"<b>🚨 Remux failed:</b> <code>{facade.html_escape((err_txt.strip() or f'exit {rc}')[-1200:])}</code>",
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                )
                return

            up_msg = getattr(query, "message", None)
            if up_msg is None and chat_id and msg_id:
                up_msg = await facade._resolve_pyro_message(client, chat_id, int(msg_id))
            reply_target = (
                up_msg
                if (up_msg is not None and (hasattr(up_msg, "reply_video") or hasattr(up_msg, "reply_document")))
                else None
            )

            has_video = (
                any(str(st.get("type") or st.get("codec_type") or "").lower() == "video" for st in selected_streams)
                if selected_streams
                else any(":v" in str(m).lower() or str(m).strip() == "0" for m in map_args)
            )
            u_id = f"{chat_id}:{msg_id}"
            up = facade.uploader(user_id or 0, u_id)
            up.force_up_as_files = not has_video
            cap = f"🎛 **Remuxed Selected Tracks** — `{out_name}`\n`{' '.join(map_args)}`"
            sent = await up.start(
                chat_id,
                out_path,
                up_msg or query,
                None,
                cap,
                reply_target,
                force_video=has_video,
            )
            if sent:
                if up_msg:
                    await facade.try_delete(up_msg)
                elif hasattr(query, "delete"):
                    try:
                        await facade.tg_gate.execute(query.delete, max_retries=1, raise_on_flood=False)
                    except Exception:
                        pass
            elif not sent:
                await facade.edit_message(
                    query,
                    f"<b>🚨 Upload failed:</b> <code>{facade.html_escape(up.upload_error or 'unknown error')}</code>",
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                )
        except Exception as exc:
            await facade.logger(exc)
            await facade.edit_message(
                query,
                f"<b>🚨 Remux failed:</b> <code>{facade.html_escape(str(exc))}</code>",
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
        finally:
            try:
                await facade.cleanup_track_session_async(sess, cleanup_dir=False)
            finally:
                # Cancellation can propagate after owner cleanup settles;
                # the remux workspace still belongs to this handler.
                await facade.async_rmtree(work_dir)
        return

    await facade.safe_callback_answer(query, "Unknown track command.", show_alert=True)

async def _download_pyro_doc_to_path(
    client: Any,
    pyro_msg: Any,
    dst_path: str,
) -> str | None:
    """Download a small Telegram document (e.g. `.srt`/`.ass`) with iterative FloodWait retries."""
    from . import media_tools as facade

    import asyncio as _asyncio

    from bot import pyro_errors as _pe

    cli = client or facade.pyro
    curr_attempt = 1
    max_retries = 3
    while curr_attempt <= max_retries:
        try:
            async with facade.tg_gate.media_download_slot():
                res = await cli.download_media(pyro_msg, file_name=dst_path)
            return str(res) if res and facade.os.path.isfile(str(res)) else None
        except _pe.FloodWait as exc:
            wait_val = float(getattr(exc, "value", 5) or 5)
            await facade.tg_gate.record_flood_wait(wait_val, method="download_media")
            if wait_val > 60.0 or curr_attempt >= max_retries:
                raise
            await _asyncio.sleep(wait_val + 1)
            curr_attempt += 1
    return None

async def _send_studio_document(
    client: Any,
    chat_id: Any,
    doc_path: str,
    caption_html: str,
    *,
    reply_to_msg: Any = None,
) -> Any:
    """Upload a lossless PNG/document via Pyrogram media plane with iterative FloodWait retries."""
    from . import media_tools as facade

    import asyncio as _asyncio

    from bot import pyro_errors as _pe
    from bot.utils.tg_gate import normalize_parse_mode

    cli = client or facade.pyro
    try:
        from wzgram.types import ReplyParameters
    except ImportError:
        try:
            from pyrogram.types import ReplyParameters
        except ImportError:
            ReplyParameters = None

    send_kw: dict[str, Any] = {
        "caption": caption_html,
        "parse_mode": normalize_parse_mode("html", is_pyrogram=True),
    }
    mid = getattr(reply_to_msg, "id", None)
    if ReplyParameters is not None and isinstance(mid, int) and not isinstance(mid, bool) and mid < 2_147_483_647:
        send_kw["reply_parameters"] = ReplyParameters(message_id=mid)
    thread_id = getattr(reply_to_msg, "message_thread_id", None) if reply_to_msg is not None else None
    if isinstance(thread_id, int) and not isinstance(thread_id, bool):
        send_kw["message_thread_id"] = thread_id

    curr_attempt = 1
    max_retries = 3
    while curr_attempt <= max_retries:
        try:
            async with facade.tg_gate.media_upload_slot():
                return await cli.send_document(chat_id=chat_id, document=doc_path, **send_kw)
        except _pe.FloodWait as exc:
            wait_val = float(getattr(exc, "value", 5) or 5)
            await facade.tg_gate.record_flood_wait(wait_val, method="send_document")
            if wait_val > 60.0 or curr_attempt >= max_retries:
                raise
            await _asyncio.sleep(wait_val + 1)
            curr_attempt += 1
    return None

async def norm_cmd(event, args, client):
    """
    Fast EBU R128 2-pass linear audio loudness normalization with video stream-copy (`/norm`).
    Flags:
      -i <LUFS>    Target integrated loudness (default -16)
      -tp <dBTP>   Target true peak (default -1.5)
      -lra <LU>    Target loudness range (default 11)
      -c <codec>   Audio codec: aac (default), opus, ac3, flac
      -b <rate>    Audio bitrate (default 192k for aac, 128k for opus)
      -stereo      Downmix to stereo (2ch)
    Usage:
      Reply to a video or pass a direct URL: /norm [-c opus] [-i -16]
    """
    from . import media_tools as facade

    from bot.utils.audio_utils import (
        format_loudness_report_html,
        normalize_audio_remux,
        parse_norm_args,
    )

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    try:
        opts, pos = parse_norm_args(args)
    except ValueError as err:
        return await facade.reply_message(event, f"`Invalid argument: {err}`")

    work_dir = facade.os.path.join("temp", f"norm_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing EBU R128 2-pass loudness normalization…`")
    try:
        src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        async def _status_cb(text: str):
            await facade.edit_message(status_msg, f"🔊 `{text}`")

        out_path, stats = await normalize_audio_remux(
            src,
            work_dir,
            opts,
            output_name=disp_name,
            on_status=_status_cb,
        )
        out_sz = facade.os.path.getsize(out_path) if facade.os.path.isfile(out_path) else 0
        cap = format_loudness_report_html(facade.os.path.basename(out_path), stats, opts, out_size=out_sz)

        u_id = f"{facade.extract_chat_id(status_msg)}:{getattr(status_msg, 'id', 0)}"
        up = facade.uploader(sender_id or 0, u_id)
        sent = await up.start(
            facade.extract_chat_id(event),
            out_path,
            status_msg,
            None,
            cap,
            reply_target,
            force_video=True,
            parse_mode="html",
        )
        if not up.is_cancelled:
            if sent:
                await facade.try_delete(status_msg)
            else:
                await facade.edit_message(
                    status_msg,
                    f"`Normalized upload failed: {up.upload_error or 'unknown error'}`",
                    force=True,
                    min_interval=0.0,
                )
        else:
            await facade.edit_message(status_msg, "`Normalized upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(status_msg, f"`Loudness normalization failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)

async def hardsub_cmd(event, args, client):
    """
    Burn embedded or external `.srt`/`.ass` subtitles into a video (`/hardsub [idx|lang]`).
    Supports:
      • Reply to a video: `/hardsub`, `/hardsub 0`, `/hardsub ar`, `/hardsub eng -q 22`
      • Reply to an external `.srt`/`.ass`/`.ssa`/`.vtt` file first to stage it, then reply `/hardsub` to the video
      • Or pass an owner local `.srt`/`.ass` path alongside a replied video
    Flags:
      -q <crf>        CRF quality (default 23)
      -pre <preset>   x264/x265 preset (default veryfast)
      -c <codec>      libx264 (default) or libx265
    """
    from . import media_tools as facade

    from bot.utils.sub_utils import (
        format_hardsub_caption_html,
        is_external_subtitle_file,
        parse_hardsub_args,
        pop_pending_hardsub_file,
        run_standalone_hardsub,
        set_pending_hardsub_file,
    )

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    try:
        opts, pos = parse_hardsub_args(args)
    except ValueError as err:
        return await facade.reply_message(event, f"`Invalid argument: {err}`")

    chat_id = facade.extract_chat_id(event)
    pyro_client = client or facade.pyro
    rep_event = await event.get_reply_message() if getattr(event, "is_reply", False) else None
    pyro_rep = await facade._resolve_pyro_message(pyro_client, chat_id, getattr(rep_event, "id", None)) if rep_event else None

    # Check if user replied directly to an external subtitle document (.srt/.ass/.ssa/.vtt)
    rep_doc = getattr(pyro_rep, "document", None) if pyro_rep is not None else None
    rep_doc_name = getattr(rep_doc, "file_name", "") or "" if rep_doc is not None else ""
    if rep_doc is not None and is_external_subtitle_file(rep_doc_name):
        sub_stage_dir = facade.os.path.join("temp", f"sub_stage_{facade.uuid.uuid4().hex[:10]}")
        from bot.utils.queue_utils import protect_temp_path
        protect_temp_path(sub_stage_dir)
        await facade.asyncio.to_thread(facade.os.makedirs, sub_stage_dir, exist_ok=True)
        safe_sub_name = facade.sanitize_filename(rep_doc_name)
        try:
            saved_sub = await facade._download_pyro_doc_to_path(
                pyro_client, pyro_rep, facade.os.path.join(sub_stage_dir, safe_sub_name)
            )
        except BaseException:
            await facade.async_rmtree(sub_stage_dir)
            raise
        if not saved_sub:
            await facade.async_rmtree(sub_stage_dir)
            return await facade.reply_message(event, "`Failed to download replied subtitle file.`")

        # If no video URL/path was passed alongside, stage it for the next video reply
        if not pos:
            await facade.asyncio.to_thread(set_pending_hardsub_file,
                sender_id,
                chat_id,
                saved_sub,
                display_name=safe_sub_name,
                owned_dir=sub_stage_dir,
            )
            return await facade.reply_message(
                event,
                f"<b>📝 Subtitle Staged:</b> <code>{facade.html_escape(safe_sub_name)}</code>\n"
                f"<i>Now reply <code>/hardsub</code> to the target video within 15 minutes to burn it in.</i>",
                quote=True,
                parse_mode="html",
            )

        # User supplied both a replied subtitle AND a positional video URL/path: burn immediately!
        work_dir = facade.os.path.join("temp", f"hardsub_{facade.uuid.uuid4().hex[:10]}")
        download_obj = None
        status_msg = None
        try:
            status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing external subtitle burn-in…`")
            src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
                event, pos, client, work_dir, status_msg
            )
            if not src:
                return

            async def _status_cb(text: str):
                await facade.edit_message(status_msg, f"📝 `{text}`")

            out_path, sub_meta = await run_standalone_hardsub(
                src,
                work_dir,
                opts,
                external_sub_path=saved_sub,
                output_name=disp_name,
                on_status=_status_cb,
            )
            out_sz = facade.os.path.getsize(out_path) if facade.os.path.isfile(out_path) else 0
            cap = format_hardsub_caption_html(facade.os.path.basename(out_path), sub_meta, opts, out_size=out_sz)
            u_id = f"{facade.extract_chat_id(status_msg)}:{getattr(status_msg, 'id', 0)}"
            up = facade.uploader(sender_id or 0, u_id)
            sent = await up.start(
                facade.extract_chat_id(event),
                out_path,
                status_msg,
                None,
                cap,
                reply_target,
                force_video=True,
                parse_mode="html",
            )
            if not up.is_cancelled and sent:
                await facade.try_delete(status_msg)
            elif not up.is_cancelled:
                await facade.edit_message(status_msg, f"`Hardsub upload failed: {up.upload_error or 'unknown'}`", force=True, min_interval=0.0)
            else:
                await facade.edit_message(status_msg, "`Hardsub upload cancelled.`", force=True, min_interval=0.0)
        except Exception as exc:
            await facade.logger(exc)
            if status_msg:
                await facade.edit_message(status_msg, f"`Hardsub failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
        finally:
            if download_obj:
                try:
                    await download_obj.clean_download()
                except Exception:
                    pass
            await facade.async_rmtree(work_dir)
            await facade.async_rmtree(sub_stage_dir)
        return

    # Check if positional arg is an owner local external subtitle file (when replying to a video)
    ext_sub_path: str | None = None
    ext_sub_owned_dir: str | None = None
    video_pos = list(pos)
    if video_pos and is_external_subtitle_file(video_pos[0]) and facade.user_is_owner(sender_id):
        try:
            resolved_sub = facade.safe_resolve_under(".", video_pos[0])
            if facade.os.path.isfile(str(resolved_sub)):
                ext_sub_path = str(resolved_sub)
                video_pos = video_pos[1:]
        except ValueError:
            pass

    work_dir = facade.os.path.join("temp", f"hardsub_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing subtitle burn-in…`")
    try:
        src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
            event, video_pos, client, work_dir, status_msg
        )
        if not src:
            return

        # Pop any staged external subtitle only after source acquisition succeeds so failures do not discard it.
        if ext_sub_path is None and opts.selector is None:
            staged = await facade.asyncio.to_thread(pop_pending_hardsub_file, sender_id, chat_id)
            if staged:
                ext_sub_path = staged["path"]
                ext_sub_owned_dir = staged.get("dir")
                if ext_sub_owned_dir:
                    from bot.utils.queue_utils import protect_temp_path
                    protect_temp_path(ext_sub_owned_dir)

        async def _status_cb(text: str):
            await facade.edit_message(status_msg, f"📝 `{text}`")

        out_path, sub_meta = await run_standalone_hardsub(
            src,
            work_dir,
            opts,
            external_sub_path=ext_sub_path,
            output_name=disp_name,
            on_status=_status_cb,
        )
        out_sz = facade.os.path.getsize(out_path) if facade.os.path.isfile(out_path) else 0
        cap = format_hardsub_caption_html(facade.os.path.basename(out_path), sub_meta, opts, out_size=out_sz)

        u_id = f"{facade.extract_chat_id(status_msg)}:{getattr(status_msg, 'id', 0)}"
        up = facade.uploader(sender_id or 0, u_id)
        sent = await up.start(
            facade.extract_chat_id(event),
            out_path,
            status_msg,
            None,
            cap,
            reply_target,
            force_video=True,
            parse_mode="html",
        )
        if not up.is_cancelled:
            if sent:
                await facade.try_delete(status_msg)
            else:
                await facade.edit_message(
                    status_msg,
                    f"`Hardsub upload failed: {up.upload_error or 'unknown error'}`",
                    force=True,
                    min_interval=0.0,
                )
        else:
            await facade.edit_message(status_msg, "`Hardsub upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(status_msg, f"`Hardsub failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)
        if ext_sub_owned_dir:
            await facade.async_rmtree(ext_sub_owned_dir)
