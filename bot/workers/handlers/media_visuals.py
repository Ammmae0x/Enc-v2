"""Telegram handlers for /sheet contact sheets, /diff, /compare, /qplan, /abtest, and chart delivery."""

from __future__ import annotations

from typing import Any


async def _send_chart_photo(
    chat_id: Any,
    chart_path: str,
    caption: str,
    *,
    source_msg: Any = None,
    client: Any = None,
) -> None:
    """Send a chart PNG with iterative FloodWait retry and topic/thread context preservation."""
    from . import media_tools as facade

    from pyrogram import errors as _pyro_errors

    from bot.utils.msg_utils import _extract_pyro_context_kwargs
    from bot.utils.tg_gate import normalize_parse_mode

    extra_kw: dict[str, Any] = {}
    if source_msg is not None:
        inner = getattr(source_msg, "message", None) or source_msg
        _extract_pyro_context_kwargs(inner, extra_kw)
    flood_types = (_pyro_errors.FloodWait,)
    fpw = getattr(_pyro_errors, "FloodPremiumWait", None)
    if fpw is not None:
        flood_types = (_pyro_errors.FloodWait, fpw)

    curr_attempt = 1
    max_retries = 3
    while curr_attempt <= max_retries:
        try:
            async with facade.tg_gate.media_upload_slot():
                await (client or facade.pyro).send_photo(
                    chat_id=chat_id,
                    photo=chart_path,
                    caption=caption,
                    parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                    **extra_kw,
                )
            return
        except flood_types as fw:
            wait_val = float(getattr(fw, "value", 5) or 5)
            await facade.tg_gate.record_flood_wait(wait_val, method="send_photo")
            if wait_val > 60.0 or curr_attempt >= max_retries:
                raise
            await facade.asyncio.sleep(wait_val + 1.0)
            curr_attempt += 1

async def sheet_cmd(event, args, client):
    """
    Generate a tiled contact sheet grid with video metadata header (`/sheet [RxC] [-doc] [-auto on|off|status]`).
    Examples:
      `/sheet` (default 4x4 JPEG photo)
      `/sheet 3x3 -doc` (lossless PNG document)
      `/sheet -auto on|off|status` (owner toggle post-encode contact sheet)
    """
    from . import media_tools as facade

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    try:
        opts, pos = facade.parse_sheet_args(args)
    except ValueError as err:
        return await facade.reply_message(event, f"`Invalid argument: {err}`")

    if opts.auto_action is not None:
        if not facade.user_is_owner(sender_id):
            return await facade.reply_message(event, "<b>🔒 Only the owner can toggle auto-sheet.</b>", quote=True, parse_mode="html")
        if opts.auto_action == "status":
            cur = bool(getattr(facade._bot, "auto_sheet", getattr(facade.conf, "AUTO_SHEET", False)))
            return await facade.reply_message(
                event,
                f"<b>🖼 Auto Contact Sheet after encode:</b> <code>{'ON' if cur else 'OFF'}</code>",
                quote=True,
                parse_mode="html",
            )
        enabled = opts.auto_action == "on"
        from bot.workers.handlers.settings import persist_setting

        await persist_setting("auto_sheet", enabled)
        return await facade.reply_message(
            event,
            f"<b>🖼 Auto Contact Sheet after encode turned</b> <code>{'ON' if enabled else 'OFF'}</code>.",
            quote=True,
            parse_mode="html",
        )

    work_dir = facade.os.path.join("temp", f"sheet_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Generating {opts.rows}x{opts.cols} contact sheet…`")
    try:
        src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        out_path, meta = await facade.generate_contact_sheet(
            src,
            work_dir,
            opts,
            display_name=disp_name,
        )
        cap_html = facade.format_sheet_caption(disp_name or "video", opts, meta)
        sheet_spoiler = bool(getattr(facade._bot, "spoiler_mode", getattr(facade.conf, "UVS", False)))
        await facade.upload_contact_sheet(
            facade.extract_chat_id(event),
            out_path,
            cap_html,
            reply_to_msg=reply_target,
            as_doc=opts.as_doc,
            has_spoiler=sheet_spoiler,
        )
        await facade.try_delete(status_msg)
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(
            status_msg,
            f"<b>🚨 Sheet generation failed:</b> <code>{facade.html_escape(str(exc)[:1000])}</code>",
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)

async def diff_cmd(event, args, client=None):
    """Display the Before → After technical diff of the last (or Nth recent) completed encode (`/diff [N]`)."""
    from . import media_tools as facade

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    raw = str(args or "").strip()
    recent = getattr(facade._bot, "recent_encode_diffs", None)
    if raw.isdigit() and isinstance(recent, list) and recent:
        idx = int(raw)
        if 1 <= idx <= len(recent):
            card = recent[-idx]
            return await facade.reply_message(event, card, quote=True, parse_mode="html", disable_preview=True)
        return await facade.reply_message(
            event,
            f"<b>ℹ️ Choose a recent diff index between <code>1</code> and <code>{len(recent)}</code>.</b>",
            quote=True,
            parse_mode="html",
        )

    last_diff = getattr(facade._bot, "last_encode_diff", None)
    if not last_diff:
        return await facade.reply_message(
            event,
            "<b>🔍 Encode Diff</b>\n\n<i>No completed encode diff recorded in this session yet.</i>",
            quote=True,
            parse_mode="html",
        )
    return await facade.reply_message(event, str(last_diff), quote=True, parse_mode="html", disable_preview=True)

def _msg_to_compare_spec(msg_obj: Any, fallback_name: str = "source.mkv") -> Any:
    """Validate a resolved Telegram message for `/compare`, returning `('msg'|'url', ...)` or `None`."""
    from . import media_tools as facade

    if msg_obj is None:
        return None
    if getattr(msg_obj, "video", None):
        return ("msg", msg_obj, fallback_name or facade.get_filename(msg_obj) or "source.mkv")
    doc = getattr(msg_obj, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", "") or ""
        fname = getattr(doc, "file_name", "") or ""
        if (
            not mime
            or mime in facade.video_mimetype
            or fname.lower().endswith((".mkv", ".mp4", ".webm", ".mov", ".avi", ".ts", ".m4v"))
        ):
            return ("msg", msg_obj, fallback_name or facade.get_filename(msg_obj) or "source.mkv")
        return None
    txt = getattr(msg_obj, "text", None) or getattr(msg_obj, "caption", None) or ""
    if isinstance(txt, str) and txt.strip():
        for tok in txt.strip().split():
            if facade.is_http_url(tok):
                return ("url", tok, fallback_name or facade.os.path.basename(tok.split("?")[0]) or "source.mkv")
    return None

async def _download_compare_media(
    pyro_msg: Any,
    sender_id: Any,
    chat_id: Any,
    status_msg: Any,
    dest_dir: str,
    label: str,
) -> tuple[str | None, str | None, Any]:
    """Download a Telegram video/document for `/compare` into `dest_dir`."""
    from . import media_tools as facade

    facade.os.makedirs(dest_dir, exist_ok=True)
    fname = facade.get_filename(pyro_msg) or f"{label}.mkv"
    safe_name = facade.sanitize_filename(fname)
    dl_obj = facade.downloader(
        sender=sender_id or 0,
        _id=f"{chat_id}:{getattr(status_msg, 'id', 0)}",
        uri=None,
        folder=dest_dir.rstrip("/") + "/",
    )
    downloaded = await dl_obj.start(safe_name, 0, pyro_msg, status_msg)
    if dl_obj.is_cancelled or dl_obj.download_error or not downloaded:
        await facade.report_failed_download(dl_obj, status_msg, safe_name, sender_id)
        return None, None, dl_obj
    return dl_obj.path or facade.safe_join_under(dest_dir, safe_name), safe_name, dl_obj

async def compare_cmd(event, args, client):
    """
    Objective (SSIM + PSNR + auto libvmaf) & 2x2 zoomed 1:1 crop visual comparison (`/compare`).
    Workflows:
      1. Reply `/compare` to any bot-encoded video (auto-matches recorded/cached source)
      2. Reply `/compare` to Source video (pins it), then reply `/compare` to Encoded video
      3. Reply to Encoded video with `/compare <src_msg_id|url|path>`, or pass two paths/IDs: `/compare <src> <enc>`
    """
    from . import media_tools as facade

    from bot.utils.compare_utils import (
        format_compare_caption_html,
        lookup_compare_source,
        pop_pending_compare_source,
        run_quality_comparison,
        set_pending_compare_source,
    )

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    chat_id = facade.extract_chat_id(event)
    pyro_client = client or facade.pyro
    tokens = facade._tokenize_cli(args)
    rep_event = await event.get_reply_message() if getattr(event, "is_reply", False) else None
    pyro_rep = await facade._resolve_pyro_message(pyro_client, chat_id, getattr(rep_event, "id", None)) if rep_event else None

    document = "--document" in tokens
    tokens = [token for token in tokens if token != "--document"]
    src_spec: Any = None  # ("path", path, name) | ("msg", pyro_msg) | ("url", url, name)
    enc_spec: Any = None

    def _resolve_token_spec(tok: str) -> Any:
        if facade.is_http_url(tok):
            return ("url", tok, facade.os.path.basename(tok.split("?")[0]) or "remote.mkv")
        if tok.isdigit():
            return ("msgid", int(tok), None)
        if facade.user_is_owner(sender_id):
            try:
                rp = facade.safe_resolve_under(".", tok)
                if facade.os.path.isfile(str(rp)):
                    return ("path", str(rp), facade.os.path.basename(str(rp)))
            except ValueError:
                pass
        return None

    # Case 1: Two explicit arguments `/compare <src> <enc>`
    if len(tokens) >= 2:
        src_spec = _resolve_token_spec(tokens[0])
        enc_spec = _resolve_token_spec(tokens[1])
    # Case 2: Replied message + 1 explicit argument (arg = source, reply = encoded)
    elif pyro_rep is not None and len(tokens) == 1:
        src_spec = _resolve_token_spec(tokens[0])
        enc_spec = facade._msg_to_compare_spec(pyro_rep, facade.get_filename(pyro_rep) or "encoded.mkv")
    # Case 3: Replied message only -> auto-compare against recorded/cached source, or 2-step pin
    elif pyro_rep is not None:
        if not getattr(pyro_rep, "video", None) and not getattr(pyro_rep, "document", None):
            return await facade.reply_message(event, "`Reply to a video/document message to run /compare.`")
        rep_mid = getattr(pyro_rep, "id", None)
        auto_src = lookup_compare_source(chat_id, rep_mid)
        if auto_src is not None:
            cached_p = auto_src.get("src_path")
            cached_uri = auto_src.get("src_uri")
            if cached_p and facade.os.path.isfile(cached_p):
                src_spec = ("path", cached_p, auto_src.get("src_name") or facade.os.path.basename(cached_p))
            elif cached_uri and facade.is_http_url(str(cached_uri)):
                uri_str = str(cached_uri)
                src_spec = (
                    "url",
                    uri_str,
                    auto_src.get("src_name") or facade.os.path.basename(uri_str.split("?")[0]) or "source.mkv",
                )
            elif auto_src.get("src_chat_id") and auto_src.get("src_msg_id"):
                src_msg = await facade._resolve_pyro_message(pyro_client, auto_src["src_chat_id"], auto_src["src_msg_id"])
                if src_msg is not None:
                    src_spec = facade._msg_to_compare_spec(
                        src_msg, auto_src.get("src_name") or facade.get_filename(src_msg) or "source.mkv"
                    )
            enc_spec = ("msg", pyro_rep, auto_src.get("enc_name") or facade.get_filename(pyro_rep) or "encoded.mkv")
            if src_spec is None:
                return await facade.reply_message(
                    event,
                    "<b>⚠️ Recorded source video is no longer available</b> (deleted or expired).\n"
                    "<i>Pass an explicit source instead: <code>/compare &lt;src_msg_id|url|path&gt;</code></i>",
                    quote=True,
                    parse_mode="html",
                )

        if src_spec is None:
            pending = pop_pending_compare_source(sender_id, chat_id)
            if pending is not None and pending.get("msg_id") != rep_mid:
                if pending.get("local_path") and facade.os.path.isfile(pending["local_path"]):
                    src_spec = ("path", pending["local_path"], pending.get("display_name") or "source.mkv")
                else:
                    p_msg = await facade._resolve_pyro_message(pyro_client, pending["chat_id"], pending["msg_id"])
                    if p_msg is not None:
                        src_spec = facade._msg_to_compare_spec(
                            p_msg, pending.get("display_name") or facade.get_filename(p_msg) or "source.mkv"
                        )
                enc_spec = ("msg", pyro_rep, facade.get_filename(pyro_rep) or "encoded.mkv")
            else:
                disp = facade.get_filename(pyro_rep) or "source.mkv"
                set_pending_compare_source(sender_id, chat_id, rep_mid, display_name=disp)
                return await facade.reply_message(
                    event,
                    f"<b>📌 Source Video Pinned:</b> <code>{facade.html_escape(disp[:120])}</code>\n"
                    f"<i>Now reply <code>/compare</code> to the Encoded video within 15 minutes to run SSIM/PSNR/VMAF + 2×2 visual comparison.</i>",
                    quote=True,
                    parse_mode="html",
                )
    else:
        return await facade.reply_message(
            event,
            "<b>🔬 /compare Usage</b>\n"
            "• Reply <code>/compare</code> to a bot-encoded video (auto-compares with source)\n"
            "• Or reply <code>/compare</code> to Source, then reply <code>/compare</code> to Encoded\n"
            "• Or pass two message IDs / paths: <code>/compare &lt;src&gt; &lt;enc&gt;</code>",
            quote=True,
            parse_mode="html",
        )

    if src_spec is None or enc_spec is None:
        return await facade.reply_message(
            event,
            "<b>⚠️ Could not resolve both Source and Encoded media for /compare.</b>",
            quote=True,
            parse_mode="html",
        )

    work_dir = facade.os.path.join("temp", f"compare_{facade.uuid.uuid4().hex[:10]}")
    dl_objs: list[Any] = []
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing 3×4s SSIM/PSNR/VMAF + 2×2 visual comparison…`")
    try:
        async def _materialize(spec, label: str) -> tuple[str | None, str | None]:
            kind, val, disp = spec
            if kind == "url":
                from bot.web.intake import resolve_and_validate_public_http_url

                val = await resolve_and_validate_public_http_url(val, fail_closed_on_dns_error=True)
            if kind in ("path", "url"):
                return str(val), str(disp or facade.os.path.basename(str(val)))
            msg_obj = val
            if kind == "msgid":
                msg_obj = await facade._resolve_pyro_message(pyro_client, chat_id, val)
                if msg_obj is None:
                    await facade.edit_message(status_msg, f"`Could not fetch message #{val} for {label}.`", force=True, min_interval=0.0)
                    return None, None
                resolved_spec = facade._msg_to_compare_spec(msg_obj, f"{label}.mkv")
                if resolved_spec is None:
                    await facade.edit_message(
                        status_msg,
                        f"`Message #{val} for {label} has no downloadable video/document or HTTP URL.`",
                        force=True,
                        min_interval=0.0,
                    )
                    return None, None
                if resolved_spec[0] == "url":
                    return await _materialize(resolved_spec, label)
                msg_obj = resolved_spec[1]
            path_out, name_out, dl_o = await facade._download_compare_media(
                msg_obj, sender_id, chat_id, status_msg, facade.os.path.join(work_dir, label), label
            )
            if dl_o is not None:
                dl_objs.append(dl_o)
            return path_out, name_out

        src_path, src_name = await _materialize(src_spec, "src")
        if not src_path:
            return
        enc_path, enc_name = await _materialize(enc_spec, "enc")
        if not enc_path:
            return

        async def _status_cb(text: str):
            await facade.edit_message(status_msg, f"🔬 `{text}`")

        result = await run_quality_comparison(
            src_path,
            enc_path,
            work_dir,
            src_name=src_name,
            enc_name=enc_name,
            on_status=_status_cb,
        )
        cap_html = format_compare_caption_html(result)
        png_path = result.get("png_path")
        reply_target = await facade._get_pyro_reply_target(event, pyro_client, rep_event)
        if png_path and facade.os.path.isfile(png_path):
            from bot.utils.file_io import file_io
            from bot.utils.os_utils import get_hd_photo_mode, prepare_hd_photo

            mode = "document" if document else get_hd_photo_mode()
            photo = await file_io(prepare_hd_photo, png_path, mode=mode) if mode != "document" else None
            if photo:
                await _send_chart_photo(chat_id, photo, cap_html, source_msg=reply_target, client=pyro_client)
            else:
                await facade._send_studio_document(
                    pyro_client, chat_id, png_path, cap_html, reply_to_msg=reply_target,
                )
            await facade.try_delete(status_msg)
        else:
            await facade.edit_message(
                status_msg,
                cap_html,
                force=True,
                min_interval=0.0,
                parse_mode="html",
                disable_preview=True,
            )
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(
            status_msg,
            f"<b>🚨 Comparison failed:</b> <code>{facade.html_escape(str(exc)[:1000])}</code>",
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        for dl_o in dl_objs:
            try:
                await dl_o.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)

async def qplan_cmd(event, args, client=None):
    from . import media_tools as facade
    from bot.utils.queue_intel import forecast
    from bot.workers.auto import job_control
    from bot.workers.auto.pipeline import upload_pipeline

    if not facade.user_is_allowed(facade._get_sender_id(event)):
        return await facade.try_delete(event)
    tokens = (args or "").casefold().split()
    detail = "detail" in tokens
    if detail:
        tokens.remove("detail")
    raw = " ".join(tokens) or "50"
    if raw != "all" and (not raw.isdecimal() or len(raw) > 8 or int(raw) < 1):
        return await facade.reply_message(
            event, "Usage: /qplan [positive limit or all] [detail]"
        )
    async with facade.queue_lock:
        queue = facade.get_queue()
        # Overlapped Stage 3 and inline delivery still retain queue slots,
        # but their encoding is finished. Do not plan their download and
        # encode again, or spend the requested limit on those slots.
        delivering = upload_pipeline.in_flight_qids | job_control.delivery_qids()
        keys = [key for key in queue if key not in delivering]
        excluded = len(queue) - len(keys)
        if raw != "all":
            keys = keys[: int(raw)]
        rows = []
        for key in keys:
            meta = facade._bot.queue_meta.get(key)
            rows.append(dict(meta if isinstance(meta, dict) else {}, name=queue[key][0]))
    if not rows and excluded:
        text = "No jobs awaiting encoding."
    else:
        text = forecast(rows, (facade._bot.encode_history or {}).get("records", []), facade._bot, detail)
    if excluded:
        text += f"\nExcluded {excluded} encoded job(s) awaiting delivery."
    return await facade.reply_message(event, facade.html_escape(text), parse_mode="html")

def parse_abtest(args):
    tokens = (args or "").split()
    options = {}
    for flag, key, low, high in (("--dur", "duration", 10, 60), ("--at", "at", 5, 90)):
        if flag in tokens:
            i = tokens.index(flag)
            if (
                i + 1 >= len(tokens)
                or not tokens[i + 1].isdecimal()
                or not low <= int(tokens[i + 1]) <= high
            ):
                raise ValueError(f"{flag} requires {low}–{high}")
            options[key] = int(tokens[i + 1])
            del tokens[i : i + 2]
    slot = None
    if len(tokens) > 2:
        last = tokens[-1]
        if last.startswith("#") and last[1:].isdecimal():
            slot = tokens.pop()[1:]
        elif last.isdecimal():
            from bot.utils.preset_utils import get_preset

            # Keep legacy bare slots unless this is a valid numeric preset.
            if len(tokens) > 4 or get_preset(last) is None:
                slot = tokens.pop()
    if not 2 <= len(tokens) <= 4 or any(p.startswith("--") for p in tokens):
        raise ValueError(
            "Usage: /abtest presetA presetB [C] [D] [#slot] [--dur 10-60] [--at 5-90]"
        )
    return tokens, slot, options

def comparison_buttons(presets):
    from . import media_tools as facade
    import time

    buttons = []
    for preset in presets:
        token = facade.uuid.uuid4().hex[:16]
        facade._ab_choices[token] = (time.monotonic() + 600, preset["name"], preset["command"])
        while len(facade._ab_choices) > 64:
            facade._ab_choices.popitem(last=False)
        buttons.append(facade.ui_button("Use " + preset["name"], data="flex_ab_" + token))
    return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]

async def flex_callback(client, query):
    from . import media_tools as facade
    import time

    from bot.utils.preset_utils import PresetChangedError, activate_preset
    from bot.utils.quarantine_utils import panel_action

    user, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_owner(user):
        return await facade.safe_callback_answer(query, "Owner only!", show_alert=True)
    if data.startswith("flex_ab_"):
        token = data.removeprefix("flex_ab_")
        choice = facade._ab_choices.pop(token, None)
        if not choice or choice[0] < time.monotonic():
            return await facade.safe_callback_answer(
                query, "Expired comparison. Run /abtest again.", show_alert=True
            )
        _, name, command = choice
        if name == "current":
            if facade._get_active_ffmpeg_template() != command:
                return await facade.safe_callback_answer(
                    query,
                    "Active template changed. Run /abtest again.",
                    show_alert=True,
                )
        else:
            try:
                await activate_preset(name, expected_command=command)
            except PresetChangedError:
                return await facade.safe_callback_answer(
                    query, "Preset changed. Run /abtest again.", show_alert=True
                )
            except (OSError, RuntimeError):
                if choice[0] > time.monotonic():
                    facade._ab_choices[token] = choice
                    while len(facade._ab_choices) > 64:
                        facade._ab_choices.popitem(last=False)
                return await facade.safe_callback_answer(
                    query, "Could not save the preset. Try the button again.", show_alert=True
                )
        return await facade.safe_callback_answer(query, f"Active preset · {name}")
    try:
        toast, (text, buttons) = await panel_action(data)
    except (ValueError, KeyError):
        return await facade.safe_callback_answer(
            query, "Refresh /failed quarantine", show_alert=True
        )
    await facade.safe_callback_answer(query, toast)
    return await facade.edit_message(
        query, text, buttons=buttons, force=True, min_interval=0.0, parse_mode="html"
    )

async def abtest_cmd(event, args, client):
    """Compare existing presets without admitting work to the encode queue."""
    from . import media_tools as facade

    from bot.utils.file_io import temporary_directory

    from bot.utils.media_sampling import compare_presets
    from bot.utils.preset_utils import get_preset
    from bot.utils.queue_utils import is_any_stage_active, resolve_source_msg_id

    sender = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender):
        return await facade.try_delete(event)
    try:
        parts, slot, options = facade.parse_abtest(args)
    except ValueError as exc:
        return await facade.reply_message(event, str(exc))
    presets = [
        {"name": "current", "command": facade._get_active_ffmpeg_template()}
        if p.lower() == "current"
        else get_preset(p)
        for p in parts
    ]
    if not all(presets):
        return await facade.reply_message(event, "Unknown preset. Check /preset.")
    if slot is not None:
        if not facade.user_is_owner(sender):
            return await facade.try_delete(event)
        if not slot.isdecimal() or len(slot) > 8 or int(slot) >= len(facade.get_queue()):
            return await facade.reply_message(event, "Unknown queue slot.")
        chat, mid = list(facade.get_queue())[int(slot)]
        source = await facade._resolve_pyro_message(client, chat, resolve_source_msg_id(mid))
    else:
        source = (
            await facade._get_pyro_reply_target(event, client, await event.get_reply_message())
            if getattr(event, "is_reply", False)
            else None
        )
    if not source or not (
        getattr(source, "video", None) or getattr(source, "document", None)
    ):
        return await facade.reply_message(event, "Reply to a video or video document.")
    if (
        is_any_stage_active()
        or getattr(facade._bot, "abtest_active", False)
        or facade._bot.draining
        or "maintenance" in facade._bot.paused
    ):
        return await facade.reply_message(
            event, "Worker busy or draining. Try again when idle."
        )
    facade._bot.abtest_active = True
    try:
        async with facade.asyncio.timeout(300):
            async with temporary_directory() as tmp:
                status = await facade.reply_message(event, "Comparing presets…")
                dl = facade.downloader(
                    sender=sender,
                    _id=f"{facade.extract_chat_id(event)}:{status.id}",
                    uri=None,
                    folder=tmp + "/",
                )
                if not await dl.start("source.mkv", 0, source, status):
                    return await facade.reply_message(
                        event, "Unable to download comparison source."
                    )
                result = await compare_presets(dl.path, presets, facade.Path(tmp), **options)
                return await facade.reply_message(
                    event,
                    "<pre>" + facade.html_escape(result) + "</pre>",
                    parse_mode="html",
                    buttons=facade.comparison_buttons(presets),
                )
    except TimeoutError:
        return await facade.reply_message(event, "Preset test exceeded five minutes.")
    except (ValueError, TypeError, RuntimeError, OSError) as exc:
        await facade.logger(exc)
        return await facade.reply_message(
            event, "Comparison failed. Check the media and preset compatibility."
        )
    finally:
        facade._bot.abtest_active = False


async def probe_cmd(event, args, client):
    """Inspect video/audio/subtitle streams, HDR, chapters, and recommended preset (`/probe`)."""
    from bot.utils.media_profile import build_media_inspection

    from . import media_tools as facade

    sender = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender):
        return await facade.try_delete(event)

    tokens = facade._tokenize_cli(args)
    status_msg = await facade.reply_message(
        event,
        "<b>🔍 Probing media streams…</b>",
        quote=True,
        parse_mode="html",
    )
    work_dir = facade.safe_join_under("temp", f"probe_{facade.uuid.uuid4().hex[:8]}")
    facade.os.makedirs(work_dir, exist_ok=True)
    download_obj = None
    try:
        src_path, display_name, download_obj, _ = await facade._acquire_media_source(
            event, tokens, client, work_dir, status_msg
        )
        if not src_path:
            return
        report = await build_media_inspection(src_path, filename=display_name)
        await facade.edit_message(
            status_msg,
            report["html"],
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(
            status_msg,
            f"<b>❌ Probe failed:</b> <code>{facade.html_escape(str(exc)[:300])}</code>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    finally:
        if download_obj is not None:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)
