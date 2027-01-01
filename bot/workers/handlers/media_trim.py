"""Telegram handlers for /sample, /crftest, compression estimator callbacks, /trim, and /split."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

from bot import config_lock
from bot.utils.preset_utils import persist_override
from bot.utils.sample_utils import (
    MAX_MANUAL_SPLIT_PARTS, SplitPartLimitError, TrimNoVideoFramesError,
    crftest_profile_template, crftest_quality_options, parse_crftest_profile_args,
)


def _get_active_ffmpeg_template() -> str:
    from . import media_tools as facade
    if facade.file_exists(facade.ffmpeg_file):
        try:
            with open(facade.ffmpeg_file, "r", encoding="utf-8") as fh:
                content = fh.read().strip()
            if content:
                return content
        except Exception:
            pass
    return str(facade.conf.FFMPEG)

async def sample_cmd(event, args, client):
    """
    Generate a multi-timestamp highlight montage reel (default ~60s MP4).
    Aliases: /sample, /highlights, /hl
    Flags:
      -t <sec>        Total target montage duration (default 60)
      -n <count>      Number of highlight clips (default 6)
      -c <sec>        Duration per highlight clip (overrides auto split)
      -trim <a[,b]>   Skip intro/outro % (default 5 -> skips first/last 5%)
      -q <crf>        Re-encode quality CRF (default 26)
      -res <height>   Max vertical height (default 720; 0/orig keeps source)
      -preset <name>  H.264 speed preset (manual default veryfast)
      -fps <1-60>     Maximum output frame rate (manual default 60)
      -fast           Stream-copy keyframe seek mode (faster, no re-encode)
      -mute           Strip audio
      -stamp / -nostamp  Burn HH:MM:SS source badge (default ON)
      -sync           Align clips around evenly-spaced screenshot timestamps
      -auto <on|off|status|min <sec>>  Configure post-encode smart auto-highlights (owner)
    Usage:
      Reply to a video or pass a direct URL: /sample -t 60 -n 6 -res 720
    """
    from . import media_tools as facade

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    try:
        opts, pos = facade.parse_sample_args(args)
    except ValueError as err:
        return await facade.reply_message(event, f"`Invalid argument: {err}`")

    if opts.auto_action is not None:
        if not facade.user_is_owner(sender_id):
            return await facade.reply_message(event, "`Only the owner can toggle auto-sample.`")
        from bot.workers.handlers.settings import persist_setting

        if opts.auto_action == "min":
            if opts.auto_min_duration == -1:
                await persist_setting("auto_sample_min_duration", None)
                eff_min = facade.get_effective_auto_sample_min_duration()
                return await facade.reply_message(
                    event,
                    f"**Auto-Sample minimum duration reset to default:** `{eff_min}s`",
                )
            saved_min = await persist_setting(
                "auto_sample_min_duration", int(opts.auto_min_duration)
            )
            return await facade.reply_message(
                event,
                f"**Auto-Sample minimum duration set to:** `{saved_min}s`",
            )
        if opts.auto_action == "status":
            cur = getattr(facade._bot, "auto_sample", facade.conf.AUTO_SAMPLE)
            eff_min = facade.get_effective_auto_sample_min_duration()
            src_tag = "runtime" if getattr(facade._bot, "auto_sample_min_duration", None) is not None else "default"
            return await facade.reply_message(
                event,
                f"**Auto-Sample after encode:** `{'ON' if cur else 'OFF'}`\n"
                f"**Min Duration:** `{eff_min}s` ({src_tag})\n"
                f"**Default Args:** `{facade.conf.AUTO_SAMPLE_ARGS}`",
            )
        enabled = opts.auto_action == "on"
        from bot.workers.handlers.settings import persist_setting

        await persist_setting("auto_sample", enabled)
        eff_min = facade.get_effective_auto_sample_min_duration()
        return await facade.reply_message(
            event,
            f"**Auto-Sample after encode turned** `{'ON' if enabled else 'OFF'}`.\n"
            f"**Min Duration:** `{eff_min}s` | **Preset args:** `{facade.conf.AUTO_SAMPLE_ARGS}`",
        )

    work_dir = facade.os.path.join("temp", f"sample_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing highlight montage…`")
    try:
        src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        async def _status_cb(text: str):
            raw_t = str(text or "")
            await facade.edit_message(status_msg, raw_t if "`" in raw_t else f"`{raw_t}`")

        out_path, segments, fallback_used = await facade.generate_sample_montage(
            src,
            work_dir,
            opts,
            output_name=disp_name,
            on_status=_status_cb,
        )

        stamps = ", ".join(facade.format_hms(s) for s, _ in segments)
        mode_note = "Fast Copy" if opts.fast else f"x264 CRF {opts.crf}"
        fallback_note = "\n_(Timestamp overlay skipped: drawtext/font unavailable)_" if fallback_used else ""
        from bot.utils.ui_utils import clamp_telegram_caption

        cap = clamp_telegram_caption(
            f"🎬 **Highlights Reel** — `{facade.sanitize_filename(disp_name or 'video')}`\n"
            f"⏱ **Clips ({len(segments)}):** `{stamps}`\n"
            f"⚙️ **Mode:** `{mode_note}`{fallback_note}",
            1024,
        )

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
        )
        if not up.is_cancelled:
            if sent:
                await facade.try_delete(status_msg)
            else:
                await facade.edit_message(
                    status_msg,
                    f"`Sample upload failed: {up.upload_error or 'unknown error'}`",
                    force=True,
                    min_interval=0.0,
                )
        else:
            await facade.edit_message(status_msg, "`Sample upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(status_msg, f"`Sample failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)

def _register_estimator_session(
    chat_id: Any,
    msg_id: Any,
    user_id: Any,
    name: str,
    report_html: str = "",
) -> str:
    from . import media_tools as facade
    tok = facade.uuid.uuid4().hex[:8]
    facade._ESTIMATOR_SESSIONS[tok] = {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "user_id": user_id,
        "name": str(name or "video"),
        "report_html": report_html,
    }
    facade._ESTIMATOR_SESSIONS.move_to_end(tok)
    while len(facade._ESTIMATOR_SESSIONS) > facade._MAX_ESTIMATOR_SESSIONS:
        facade._ESTIMATOR_SESSIONS.popitem(last=False)
    return tok

def _crftest_template_id(template: str) -> str:
    """Bind results to the exact tested recipe, not mutable active state."""
    return hashlib.sha256(template.encode("utf-8")).hexdigest()[:20]


def _parse_adaptive_preview_options(tokens):
    """Only explicit leading preview options; never read or update the preset."""
    full = False
    quality_first = False
    grain_trial = False
    reference = 26
    seen = set()
    pos = list(tokens)
    while pos and pos[0].startswith("--"):
        flag = pos.pop(0)
        if flag == "--":
            break
        if flag in seen or flag not in ("--full", "--reference", "--quality-first", "--grain-trial"):
            raise ValueError("Invalid adaptive preview option")
        seen.add(flag)
        if flag == "--full":
            full = True
        elif flag == "--quality-first":
            quality_first = full = True
        elif flag == "--grain-trial":
            grain_trial = True
        else:
            if not pos or pos[0] not in ("26", "28"):
                raise ValueError("Choose reference CRF26 or CRF28")
            reference = int(pos.pop(0))
    if grain_trial and (not quality_first or reference != 26):
        raise ValueError("Grain trial requires quality-first and reference 26")
    return full, reference, quality_first, grain_trial, pos


async def crftest_cmd(event, args, client):
    """
    Test multiple CRF values on multi-point sample clips and project full file size.
    Flags / Arguments:
      [24,27,30] or -c 24,27,30   CRFs (SVT defaults around current CRF)
      est [url|path]              What-If Compression Estimator (Fast vs 10-bit vs Active/Copy)
      adaptive [--full|--quality-first] [--reference 26|28] [--grain-trial] [local path]  Report-only scout. Grain trial requires --quality-first and CRF26 native H.264 BT.709 720p60.
      retention --offset <seconds> [local path]  Report-only 1080p30 original-display 900p trial.
      retention --offset <seconds> --container mp4 [local path]  Exact native MP4-clock H.264 1080p30 report only.
      retention --offset <seconds> --container mp4 --fps 25 [local path]  Exact native H.264 1080p25 MP4 report only.
      retention --offset <seconds> --container mp4 --fps 25 --reference q26-la14 --candidate q38.5 [local path]  Explicit scoped quality-margin sample.
      retention --offset <seconds> --container mp4 --fps 24 --source-profile hevc10 [local path]  Exact native HEVC10 24fps MP4 report only.
      retention --offset <seconds> --fps 24 --source-profile hevc10 [local path]  Native HEVC10 24fps report only.
      -n <points>                 Sample points across video (default 3)
      -d <sec>                    Duration per point (default 5s -> 3x5s = 15s)
      -pre <preset>               Override encoder speed temporarily
      -profile <stock AV1 name>   Preview a stock AV1 profile without activating it
    Usage:
      Reply to a video or pass a direct URL: /crftest 24,27,30  or  /crftest est
    """
    from . import media_tools as facade

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    preview_tokens = str(args or "").strip().split(None, 1)
    if preview_tokens and preview_tokens[0].lower() == "retention":
        from bot.utils.av1_resolution_cli import run_retention_command

        return await run_retention_command(event, preview_tokens[1] if len(preview_tokens) > 1 else "", client, facade)

    if preview_tokens and preview_tokens[0].lower() == "adaptive":
        import shlex

        from bot.utils.av1_adaptive_preview import (
            format_av1_adaptive_preview, run_av1_adaptive_preview,
        )

        try:
            tokens = shlex.split(preview_tokens[1]) if len(preview_tokens) > 1 else []
            full, reference_crf, quality_first, grain_trial, pos = _parse_adaptive_preview_options(tokens)
        except ValueError:
            return await facade.reply_message(event, "`Invalid adaptive preview argument. Use --full or --quality-first, and/or --reference 26|28. --grain-trial requires --quality-first and reference 26.`")
        work_dir = facade.os.path.join("temp", f"av1prev_{facade.uuid.uuid4().hex[:10]}")
        download_obj = None
        status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing report-only AV1 adaptive preview…`")
        try:
            src, _, download_obj, _ = await facade._acquire_media_source(
                event, pos, client, work_dir, status_msg
            )
            if not src:
                return

            async def _adaptive_status(text: str):
                await facade.edit_message(status_msg, text)

            report = await run_av1_adaptive_preview(
                src, work_dir, on_status=_adaptive_status, full=full, reference_crf=reference_crf,
                quality_first=quality_first, **({"grain_trial": True} if grain_trial else {}),
            )
            await facade.edit_message(
                status_msg,
                format_av1_adaptive_preview(report),
                buttons=[[facade.ui_button("❌ Close", data="crfd", style="danger")]],
                force=True,
                min_interval=0.0,
                parse_mode="html",
                disable_preview=True,
            )
        except Exception:
            await facade.edit_message(
                status_msg,
                "<b>AV1 adaptive preview unavailable.</b> Active encoder unchanged.",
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
        return

    is_est, est_pos = facade.parse_crftest_est_args(args)
    if is_est:
        work_dir = facade.os.path.join("temp", f"crfest_{facade.uuid.uuid4().hex[:10]}")
        download_obj = None
        status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Running What-If compression estimator…`")
        try:
            src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
                event, est_pos, client, work_dir, status_msg
            )
            if not src:
                return

            async def _status_cb(text: str):
                await facade.edit_message(status_msg, text)

            base_tmpl = facade._get_active_ffmpeg_template()
            report = await facade.run_compression_estimator(
                src,
                work_dir,
                active_template=base_tmpl,
                on_status=_status_cb,
            )
            text = facade.format_estimator_report(report, disp_name or "video")
            tgt_chat_id = facade.extract_chat_id(event)
            tgt_msg_id = getattr(reply_target, "id", None)
            measured = {row["key"] for row in report["results"]}
            available_buttons = [("▶️ Fast", "fast"), ("▶️ 10-bit", "10bit")]
            available_buttons = [(label, key) for label, key in available_buttons if key in measured]
            if tgt_chat_id and tgt_msg_id and available_buttons:
                tok = facade._register_estimator_session(
                    tgt_chat_id, tgt_msg_id, sender_id, disp_name or "video", text
                )
                buttons = [
                    [facade.ui_button(label, data=f"crfe_{tok}_{key}", style="primary")
                     for label, key in available_buttons],
                    [
                        facade.ui_button("⏭️ Skip", data=f"crfe_{tok}_skip", style="default"),
                        facade.ui_button("❌ Close", data="crfd", style="danger"),
                    ],
                ]
            else:
                buttons = [[facade.ui_button("❌ Close", data="crfd", style="danger")]]

            await facade.edit_message(
                status_msg,
                text,
                buttons=buttons,
                force=True,
                min_interval=0.0,
                parse_mode="html",
                disable_preview=True,
            )
        except Exception as exc:
            await facade.logger(exc)
            await facade.edit_message(
                status_msg,
                f"<b>🚨 Estimator failed:</b> <code>{facade.html_escape(str(exc)[:1000])}</code>",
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
        return

    try:
        preview_profile, sample_args = parse_crftest_profile_args(args)
        if preview_profile:
            base_tmpl = await asyncio.to_thread(crftest_profile_template, preview_profile)
        else:
            base_tmpl = await asyncio.to_thread(facade._get_active_ffmpeg_template)
        crfs, points, clip_s, preset_ov, pos = facade.parse_crftest_args(sample_args, base_template=base_tmpl)
    except ValueError as err:
        return await facade.reply_message(event, f"`Invalid argument: {err}`")

    work_dir = facade.os.path.join("temp", f"crftest_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing multi-point CRF test ({','.join(map(str, crfs))})…`")
    try:
        src, disp_name, download_obj, _ = await facade._acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        async def _status_cb(text: str):
            await facade.edit_message(status_msg, text)

        report = await facade.run_crftest(
            src,
            work_dir,
            crfs,
            base_tmpl,
            points=points,
            clip_s=clip_s,
            preset_override=preset_ov,
            on_status=_status_cb,
        )
        text = facade.format_crftest_report(report, disp_name or "video")

        buttons = []
        row = []
        _, max_crf = crftest_quality_options(base_tmpl)
        svt = max_crf == 63
        # An AV1 speed/preset override is informative but does not match
        # the active recipe. Applying only its CRF could be misleading.
        allow_apply = not preview_profile and (not svt or (not preset_ov and report.get("vcodec") == "libsvtav1"))
        if allow_apply:
            recipe_suffix = f"_{_crftest_template_id(base_tmpl)}" if svt else ""
            for entry in report["results"]:
                crf_val = entry["crf"]
                data = f"crfa_{crf_val}{recipe_suffix}"
                row.append(facade.ui_button(f"Apply CRF {crf_val}", data=data, style="primary"))
                if len(row) == 3:
                    buttons.append(row)
                    row = []
            if row:
                buttons.append(row)
        elif preview_profile:
            text += (
                f"\n<i>Profile preview: {facade.html_escape(preview_profile)}. "
                "Active FFmpeg recipe unchanged; report only.</i>"
            )
        else:
            text += "\n<i>Test only: the trial preset differs from the active recipe.</i>"
        buttons.append([facade.ui_button("❌ Close", data="crfd", style="danger")])

        await facade.edit_message(
            status_msg,
            text,
            buttons=buttons,
            force=True,
            min_interval=0.0,
            parse_mode="html",
            disable_preview=True,
        )
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(
            status_msg,
            f"<b>🚨 CRF test failed:</b> <code>{facade.html_escape(str(exc)[:1000])}</code>",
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

async def apply_crftest_callback(client, query):
    """Apply selected CRF value from /crftest buttons into ffmpeg.txt & DB."""
    from . import media_tools as facade

    user_id, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_owner(user_id):
        return await facade.safe_callback_answer(query, "Owner only!", show_alert=True)

    raw_val, _, recipe = data.removeprefix("crfa_").strip().partition("_")
    if not re.fullmatch(r"[0-9]{1,2}", raw_val) or (recipe and not re.fullmatch(r"[0-9a-f]{20}", recipe)):
        return await facade.safe_callback_answer(query, "Invalid CRF value.", show_alert=True)
    crf_val = int(raw_val)

    error = None
    saved = False
    async with config_lock:
        template = await asyncio.to_thread(facade._get_active_ffmpeg_template)
        _, max_crf = crftest_quality_options(template)
        if (max_crf == 63 and not recipe) or (recipe and (max_crf != 63 or recipe != _crftest_template_id(template))):
            error = "Active recipe changed or was not recorded. Run /crftest again."
        elif not 0 <= crf_val <= max_crf:
            error = f"CRF out of range (0-{max_crf})."
        else:
            updated = facade.build_crf_updated_template(template, crf_val)
            saved = await persist_override(facade.ffmpeg_file, updated, "ffmpeg", facade.save2db2)
            if saved and not facade.ejob.busy:
                facade.ejob.reset()

    if error:
        return await facade.safe_callback_answer(query, error, show_alert=True)
    if not saved:
        return await facade.safe_callback_answer(query, "Failed to persist CRF. Template unchanged.", show_alert=True)
    await facade.safe_callback_answer(query, f"✅ Updated FFmpeg preset to CRF {crf_val}", show_alert=True)

async def dismiss_crftest_callback(client, query):
    from . import media_tools as facade
    user_id, _, _, _ = facade.extract_callback_identity(query)
    if not facade.user_is_owner(user_id):
        return await facade.safe_callback_answer(query, "Owner only!", show_alert=True)
    await facade.safe_callback_answer(query)
    try:
        if hasattr(query, "message") and query.message is not None:
            await facade.tg_gate.execute(query.message.delete, max_retries=1, raise_on_flood=False)
        elif hasattr(query, "delete"):
            await facade.tg_gate.execute(query.delete, max_retries=1, raise_on_flood=False)
    except Exception:
        pass

async def estimator_action_callback(client, query):
    """Handle one-tap queue/skip actions from `/crftest est` inline buttons."""
    from . import media_tools as facade

    user_id, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_allowed(user_id):
        return await facade.safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    parts = str(data or "").split("_", 2)
    if len(parts) != 3 or parts[0] != "crfe":
        return await facade.safe_callback_answer(query, "Invalid estimator action.", show_alert=True)
    _, tok, action = parts

    existing = facade._ESTIMATOR_SESSIONS.get(tok)
    if isinstance(existing, dict):
        sess_owner = existing.get("user_id")
        if not facade.user_is_owner(user_id) and (sess_owner is None or int(sess_owner) != int(user_id)):
            return await facade.safe_callback_answer(query, "Only the owner or requester can use this button!", show_alert=True)

    if action == "skip":
        sess = facade._ESTIMATOR_SESSIONS.pop(tok, None)
        await facade.safe_callback_answer(query, "⏭️ Skipped queuing.", show_alert=False)
        target_msg = getattr(query, "message", None) or query
        if target_msg is not None:
            base_html = (sess or {}).get("report_html") or ""
            msg_html = f"{base_html}\n\n<i>⏭️ Skipped queuing.</i>" if base_html else "<i>⏭️ Skipped queuing.</i>"
            try:
                await facade.edit_message(
                    target_msg,
                    msg_html,
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                    disable_preview=True,
                )
            except Exception:
                pass
        return

    preset_map = {"fast": "hevc720_fast", "10bit": "hevc720_10bit"}
    preset_name = preset_map.get(action)
    if not preset_name:
        return await facade.safe_callback_answer(query, "Unknown estimator action.", show_alert=True)

    sess = facade._ESTIMATOR_SESSIONS.pop(tok, None)
    if not isinstance(sess, dict):
        return await facade.safe_callback_answer(
            query, "Estimator session expired. Run /crftest est again.", show_alert=True
        )

    chat_id = sess.get("chat_id")
    msg_id = sess.get("msg_id")
    media = None
    if chat_id and msg_id:
        try:
            tg_c = client or facade.pyro
            media = await tg_c.get_messages(chat_id, int(msg_id))
        except Exception:
            media = None
    if media is None or getattr(media, "empty", False) is True:
        return await facade.safe_callback_answer(
            query, "Source message unavailable. Reply again and run /crftest est.", show_alert=True
        )

    if not getattr(media, "file", None) and not getattr(media, "video", None) and not getattr(media, "document", None):
        return await facade.safe_callback_answer(
            query, f"Use /addqueue -pre {preset_name} on link messages.", show_alert=True
        )

    from bot.workers.handlers.queue import pencode

    ok = await pencode(media, f"-pre {preset_name}", user_id or sess.get("user_id"))
    if ok is False:
        return await facade.safe_callback_answer(
            query, f"Could not enqueue with {preset_name}.", show_alert=True
        )

    await facade.safe_callback_answer(query, f"✅ Queued with {preset_name}", show_alert=False)
    target_msg = getattr(query, "message", None) or query
    if target_msg is not None:
        base_html = sess.get("report_html") or ""
        suffix = f"<b>✅ Queued with preset:</b> <code>{facade.html_escape(preset_name)}</code>"
        msg_html = f"{base_html}\n\n{suffix}" if base_html else suffix
        try:
            await facade.edit_message(
                target_msg,
                msg_html,
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
                disable_preview=True,
            )
        except Exception:
            pass

async def trim_cmd(event, args, client):
    """
    Cut a time range or chapter cleanly without queueing a full encode.
    Usage:
      /trim <start> <end> [-enc] [-q <crf>]   e.g. /trim 01:24 03:50
      /trim -ch <N> [-enc]                    extract 1-based chapter N
      /trim detect [source]                   suggest black/silent edge trim points
      /trim -chapters                         list available chapters & times
    """
    from . import media_tools as facade

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    tokens = facade._tokenize_cli(args)
    detect = bool(tokens and tokens[0].lower() == "detect")
    try:
        opts, pos = (None, tokens[1:]) if detect else facade.parse_trim_args(args)
    except ValueError as err:
        return await facade.reply_message(event, f"`Invalid argument: {err}`")

    if not detect and not opts.list_chapters and opts.chapter is None and (opts.start_s is None or opts.end_s is None):
        return await facade.reply_message(event, f"`{facade.trim_cmd.__doc__}`")

    work_dir = facade.os.path.join("temp", f"trim_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing trim…`")
    try:
        src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        meta = await facade.probe_media_details(src)
        duration = meta["duration"]
        if detect:
            from bot.utils.media_sampling import detect_trim_range

            ranges = await detect_trim_range(src, duration, has_audio=bool(meta["has_audio"]))
            lines = ["Suggested trim ranges"] if ranges else ["No edge boundaries found in the sampled windows."]
            for name, (start, end) in ranges.items():
                lines.append(f"{name.title()} · `/trim {start:.3f} {end:.3f} -enc`")
            return await facade.edit_message(status_msg, "\n".join(lines), force=True, min_interval=0.0)

        chapters = meta["chapters"]

        if opts.list_chapters:
            if not chapters:
                return await facade.edit_message(
                    status_msg,
                    "<b>ℹ️ No chapters found in this video.</b>",
                    force=True,
                    min_interval=0.0,
                    parse_mode="html",
                )
            lines = [f"<b>📑 Chapters ({len(chapters)}) —</b> <code>{facade.html_escape(facade.sanitize_filename(disp_name or 'video'))}</code>\n"]
            budget = len(lines[0]) + 1
            shown = 0
            for ch in chapters[:40]:
                row = (
                    f"<code>{ch['index']:>2}.</code> <b>{facade.html_escape(ch['title'])}</b> "
                    f"(<code>{facade.format_hms(ch['start'])} → {facade.format_hms(ch['end'])}</code>)"
                )
                if shown > 0 and budget + len(row) + 1 > 3820:
                    break
                lines.append(row)
                budget += len(row) + 1
                shown += 1
            remaining = len(chapters) - shown
            if remaining > 0:
                lines.append(f"\n<i>…and {remaining} more chapters.</i>")
            return await facade.edit_message(
                status_msg,
                "\n".join(lines),
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )

        if opts.chapter is not None:
            if not chapters or opts.chapter > len(chapters):
                return await facade.edit_message(
                    status_msg,
                    f"`Chapter {opts.chapter} not found (total chapters: {len(chapters)}).`",
                    force=True,
                    min_interval=0.0,
                )
            ch = chapters[opts.chapter - 1]
            start_s, end_s = ch["start"], ch["end"]
            suffix_tag = f"Ch{opts.chapter:02d}"
        else:
            start_s, end_s = float(opts.start_s), float(opts.end_s)
            suffix_tag = f"{facade.format_hms(start_s).replace(':', '')}-{facade.format_hms(end_s).replace(':', '')}"

        if duration > 0:
            if start_s >= duration:
                return await facade.edit_message(status_msg, f"`Start time exceeds video duration ({facade.format_hms(duration)}).`", force=True, min_interval=0.0)
            end_s = min(end_s, duration)
        if end_s <= start_s:
            return await facade.edit_message(status_msg, "`End time must be greater than start time.`", force=True, min_interval=0.0)

        src_ext = facade.Path(disp_name or "clip.mp4").suffix or ".mkv"
        out_ext = ".mp4" if opts.reencode or src_ext.lower() in (".mp4", ".m4v", ".mov") else src_ext
        stem = facade.Path(facade.sanitize_filename(disp_name or "clip")).stem
        out_name = f"{stem}_[{suffix_tag}]{out_ext}"

        await facade.edit_message(status_msg, f"✂️ `Trimming {facade.format_hms(start_s)} → {facade.format_hms(end_s)}…`")
        out_path = await facade.run_trim_clip(
            src,
            work_dir,
            start_s,
            end_s,
            out_filename=out_name,
            reencode=opts.reencode,
            crf=opts.crf,
            has_audio=bool(meta["has_audio"]),
            media_details=meta,
        )

        cap = (
            f"✂️ **Trimmed Clip** — `{out_name}`\n"
            f"⏱ **Range:** `{facade.format_hms(start_s)} → {facade.format_hms(end_s)}` (`{'Re-encoded' if opts.reencode else 'Stream Copy'}`)"
        )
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
        )
        if not up.is_cancelled:
            if sent:
                await facade.try_delete(status_msg)
            else:
                await facade.edit_message(status_msg, f"`Upload failed: {up.upload_error or 'unknown error'}`", force=True, min_interval=0.0)
        else:
            await facade.edit_message(status_msg, "`Trim upload cancelled.`", force=True, min_interval=0.0)
    except Exception as exc:
        if detect:
            await facade.edit_message(status_msg, "Trim detection could not complete.", force=True, min_interval=0.0)
        else:
            await facade.logger(exc)
            await facade.edit_message(status_msg, f"`Trim failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)

def _split_output_name(stem: str, label: str, extension: str) -> str:
    """Fit the filename into Linux's byte limit without losing the part number."""
    stem_bytes = stem.encode("utf-8")
    label_bytes = label.encode("utf-8")
    budget = 255 - len(extension.encode("utf-8")) - 1  # Reserve the underscore.
    if len(stem_bytes) + len(label_bytes) <= budget:
        return f"{stem}_{label}{extension}"
    # Give the label any unused stem space, but don't let a long chapter title
    # crowd out the source name. The chapter/part number is first in the label.
    short_label = label_bytes[:max(budget // 2, budget - len(stem_bytes))].decode(
        "utf-8", errors="ignore"
    ).rstrip()
    stem_budget = budget - len(short_label.encode("utf-8"))
    short_stem = stem_bytes[:stem_budget].decode("utf-8", errors="ignore").rstrip()
    return f"{short_stem}_{short_label}{extension}"


async def split_cmd(event, args, client):
    """
    Split a video by duration (-m <minutes>) or chapters (-ch) and upload parts.
    Flags:
      -m <minutes>   Split into equal chunks (default 10m)
      -ch            Split by embedded MKV/MP4 chapters
      -enc           Re-encode cuts instead of fast stream-copy
      -q <crf>       CRF when using -enc (default 23)
    """
    from . import media_tools as facade

    sender_id = facade._get_sender_id(event)
    if not facade.user_is_allowed(sender_id):
        return await facade.try_delete(event)

    try:
        opts, pos = facade.parse_split_args(args)
    except ValueError as err:
        return await facade.reply_message(event, f"`Invalid argument: {err}`")

    work_dir = facade.os.path.join("temp", f"split_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, f"{facade.enmoji()} `Preparing video split…`")
    try:
        src, disp_name, download_obj, reply_target = await facade._acquire_media_source(
            event, pos, client, work_dir, status_msg
        )
        if not src:
            return

        meta = await facade.probe_media_details(src)
        duration = meta["duration"]
        if duration <= 0:
            return await facade.edit_message(status_msg, "`Could not determine video duration.`", force=True, min_interval=0.0)

        try:
            if opts.by_chapters:
                if not meta["chapters"]:
                    return await facade.edit_message(status_msg, "`No chapters found in this video for -ch split.`", force=True, min_interval=0.0)
                ranges = facade.compute_split_ranges(duration, chapters=meta["chapters"])
            else:
                ranges = facade.compute_split_ranges(duration, chunk_seconds=float(opts.minutes or 10.0) * 60.0)
            if len(ranges) > MAX_MANUAL_SPLIT_PARTS:
                raise SplitPartLimitError()
        except SplitPartLimitError as err:
            return await facade.edit_message(
                status_msg, f"`{err}`", force=True, min_interval=0.0,
            )

        if not ranges:
            return await facade.edit_message(status_msg, "`Nothing to split.`", force=True, min_interval=0.0)

        src_ext = facade.Path(disp_name or "part.mp4").suffix or ".mkv"
        out_ext = ".mp4" if opts.reencode or src_ext.lower() in (".mp4", ".m4v", ".mov") else src_ext
        stem = facade.Path(facade.sanitize_filename(disp_name or "video")).stem
        total_parts = len(ranges)
        uploaded_count = 0
        failed_parts: list[int] = []
        no_video_parts: list[int] = []

        for idx, (st_s, en_s, label) in enumerate(ranges, start=1):
            part_name = _split_output_name(stem, label, out_ext)
            await facade.edit_message(
                status_msg,
                f"✂️ `Splitting & uploading part {idx}/{total_parts} ({facade.format_hms(st_s)} → {facade.format_hms(en_s)})…`",
            )
            try:
                part_path = await facade.run_trim_clip(
                    src,
                    work_dir,
                    st_s,
                    en_s,
                    out_filename=part_name,
                    reencode=opts.reencode,
                    crf=opts.crf,
                    has_audio=bool(meta["has_audio"]),
                    media_details=meta,
                )
            except TrimNoVideoFramesError:
                failed_parts.append(idx)
                no_video_parts.append(idx)
                continue
            try:
                cap = (
                    f"📦 **Part {idx}/{total_parts}** — `{part_name}`\n"
                    f"⏱ `{facade.format_hms(st_s)} → {facade.format_hms(en_s)}`"
                )
                u_id = f"{facade.extract_chat_id(status_msg)}:{getattr(status_msg, 'id', 0)}"
                up = facade.uploader(sender_id or 0, u_id)
                sent = await up.start(
                    facade.extract_chat_id(event),
                    part_path,
                    status_msg,
                    None,
                    cap,
                    reply_target,
                    force_video=True,
                )
                if up.is_cancelled:
                    return await facade.edit_message(status_msg, "`Split upload cancelled.`", force=True, min_interval=0.0)
                if sent:
                    uploaded_count += 1
                else:
                    failed_parts.append(idx)
            finally:
                try:
                    facade.os.remove(part_path)
                except OSError:
                    pass

        if not failed_parts:
            summary = f"✅ `Split completed: uploaded {uploaded_count}/{total_parts} parts.`"
        else:
            failed = ", ".join(map(str, failed_parts))
            if uploaded_count:
                label = "⚠️ `Split incomplete"
            elif no_video_parts:
                label = "❌ `Split failed"
            else:
                label = "❌ `Split upload failed"
            detail = ""
            if no_video_parts:
                without_video = ", ".join(map(str, no_video_parts))
                detail = f" No video frames in parts: {without_video}."
            summary = f"{label}: uploaded {uploaded_count}/{total_parts} parts. Failed parts: {failed}.{detail}`"
        await facade.edit_message(
            status_msg,
            summary,
            force=True,
            min_interval=0.0,
        )
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(status_msg, f"`Split failed: {str(exc)[:1000]}`", force=True, min_interval=0.0)
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)


async def preview_cmd(event, args, client):
    """Create a silent animated highlight from a replied Telegram video."""
    from bot import pyro_errors
    from bot.utils.highlight_preview import highlight_preview, send_highlight

    from . import media_tools as facade

    if not facade.user_is_allowed(facade._get_sender_id(event)):
        return await facade.try_delete(event)
    if str(args or "").strip() or not getattr(event, "is_reply", False):
        return await facade.reply_message(event, "Reply to a Telegram video with /preview.")
    replied = await event.get_reply_message()
    if not getattr(replied, "document", None) and not getattr(replied, "video", None):
        return await facade.reply_message(event, "Reply to a Telegram video with /preview.")
    work_dir = facade.os.path.join("temp", f"preview_{facade.uuid.uuid4().hex}")
    status = await facade.reply_message(event, "Preparing highlight preview…")
    download = None
    try:
        src, _, download, target = await facade._acquire_media_source(event, [], client, work_dir, status)
        if not src:
            return
        async with highlight_preview(src, work_dir) as path:
            await send_highlight(
                client, facade.extract_chat_id(event), path, getattr(target, "id", None),
                spoiler=bool(getattr(target, "has_media_spoiler", False)),
            )
        await facade.try_delete(status)
    except (ValueError, OSError, RuntimeError, TimeoutError, pyro_errors.RPCError):
        await facade.edit_message(status, "Preview unavailable. Check that the video is at least 6.4 seconds long and try again when the worker is idle.")
    finally:
        try:
            if download:
                await download.clean_download()
        finally:
            await facade.async_rmtree(work_dir)


async def qinfo_cmd(event, args, client=None):
    """Show estimated size, encode time and worker headroom for a queue position."""
    from itertools import islice

    from bot.utils.analytics_utils import queue_job_preflight
    from bot.utils.bot_utils import hbs, time_formatter
    from bot.web import ops

    from . import media_tools as facade

    if not facade.user_is_allowed(facade._get_sender_id(event)):
        return await facade.try_delete(event)
    raw = str(args or "1").strip()
    if not raw.isdecimal() or len(raw) > 8 or int(raw) < 1:
        return await facade.reply_message(event, "Usage /qinfo [queue position]")
    position = int(raw)
    async with facade.queue_lock:
        key = next(islice(facade.get_queue(), position - 1, position), None)
        meta = dict(facade._bot.queue_meta.get(key) or {})
    if key is None:
        return await facade.reply_message(event, "Queue position unavailable.")
    preset = meta.get("preset") or (await asyncio.to_thread(ops.active_preset_info))["name"]
    estimate = await asyncio.to_thread(queue_job_preflight, meta, preset)
    lo, hi = estimate["output_bytes_min"], estimate["output_bytes_max"]
    output = f"{hbs(lo)} to {hbs(hi)}" if hi is not None else "Source size or duration unavailable"
    seconds = estimate["encode_seconds"]
    eta = time_formatter(seconds) if seconds is not None else "Source duration unavailable"
    calibration = "preset history" if estimate["calibration"] == "preset_history" else "heuristic"
    readiness = {True: "Ready", False: "Low headroom", None: "Unknown"}[estimate["ready"]]
    ram, disk = estimate["ram_available_bytes"], estimate["disk_free_bytes"]
    return await facade.reply_message(event, (
        f"**Queue job {position} pre-flight**\n"
        f"Output size · {output}\nEncode time · {eta} ({calibration})\n"
        f"Worker · {readiness}\n"
        f"RAM · {hbs(ram) if ram is not None else 'Unknown'} available\n"
        f"Disk · {hbs(disk) if disk is not None else 'Unknown'} free"
    ))
