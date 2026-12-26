"""Route ready artifacts to overlapped or inline delivery and record outcomes."""
from __future__ import annotations

from . import transcode as tc


async def deliver(ctx: tc.TranscodeJob):
    """Route ready artifacts to overlapped or inline delivery and record outcomes."""
    from bot.utils.file_io import file_io
    from bot.web.media import remember_pair
    remember_pair(ctx)
    from bot.workers.auto.pipeline import (
        PipelineShuttingDownError,
        gather_post_work,
        run_post_tasks,
        UploadJobContext,
        is_pipeline_overlap_enabled,
        isolate_thumb_for_upload,
        upload_pipeline,
    )
    from bot.utils.journal_utils import record_checkpoint

    from bot.utils.content_classifier import classify
    from bot.utils.video_filters import is_hdr_profile

    if isinstance(ctx._src_meta, dict):
        ctx.decisions.setdefault("is_hdr", is_hdr_profile(ctx._src_meta))
    if not ctx.decisions.get("category"):
        ctx.decisions["category"] = classify(
            str(ctx.name or ""), ctx._src_meta or {}, overrides=getattr(tc._bot, "classifier_overrides", None)
        )[0]
    fname = tc.path_split(ctx.out)[1]
    _cap_in_bytes = await tc.asyncio.to_thread(tc.size_of, ctx.dl) if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else int((ctx._ckpt or {}).get("dl_size") or 0)
    _cap_out_bytes = await tc.asyncio.to_thread(tc.size_of, ctx.out) if (ctx.out and await tc.asyncio.to_thread(tc.file_exists, ctx.out)) else 0
    try:
        from bot.utils import alerts_hub

        if alerts_hub.is_enabled():
            disk = await tc.asyncio.to_thread(tc.shutil.disk_usage, ".")
            disk_pct = (disk.used / disk.total * 100.0) if disk.total else 0.0
            await alerts_hub.evaluate_and_notify(
                {"disk_pct": disk_pct, "queue_length": len(getattr(tc._bot, "queue", {}) or {})}
            )
    except Exception as _mos_post_exc:  # noqa: BLE001
        tc.LOGS.debug(f"[media_os] Post-delivery hooks skipped: {_mos_post_exc}")
    pcap, _cap_ctx, _cap_tmpl, _cap_out_profile = await tc._build_effective_job_caption(
        name=ctx.name,
        fname=fname,
        out=ctx.out,
        title=ctx.title,
        sn=ctx.sn,
        epi=ctx.epi,
        ani=ctx.ani,
        v=ctx.v,
        f=ctx.f,
        n=ctx.n,
        param_file=ctx.param_file,
        parse_extra=ctx._parse_extra,
        src_meta=ctx._src_meta,
        input_bytes=_cap_in_bytes,
        output_bytes=_cap_out_bytes,
        encode_seconds=max(0.0, ctx.eet - ctx._set),
        preset_name=ctx._job_preset_name,
        nani=ctx.nani,
        smart_remuxed=bool(ctx.smart_remuxed),
        decisions=ctx.decisions,
        return_out_profile=True,
    )
    if isinstance(_cap_out_profile, dict) and _cap_out_profile.get("fps"):
        ctx.decisions["fps"] = _cap_out_profile["fps"]
    if isinstance(ctx.decisions.get("auto_sub_attempt"), dict):
        from bot.utils.autosub_utils import record_softsub_output_tag

        await record_softsub_output_tag(ctx.decisions, ctx.out, _cap_out_profile)
    _cap_parse_mode = None
    if _cap_tmpl:
        from bot.utils.caption_template import template_uses_html

        _cap_parse_mode = "html" if template_uses_html(_cap_tmpl) else "disabled"
    if ctx.size_guard_note and pcap is not None:
        _sg_line = (
            f"\n<i>{tc.html_escape(ctx.size_guard_note)}</i>"
            if _cap_parse_mode == "html"
            else f"\n{ctx.size_guard_note}"
        )
        pcap = tc.clamp_telegram_caption(f"{pcap}{_sg_line}", 1024, parse_mode=_cap_parse_mode)
    if ctx.decisions.get("quality_below_threshold") and pcap is not None:
        _q_ssim = ctx.decisions.get("ssim")
        _q_min = float(ctx.policies.get("min_ssim_threshold", 0.93))
        _q_badge = (
            f"⚠️ Low SSIM ({float(_q_ssim):.3f} < {_q_min:.2f})"
            if _q_ssim is not None
            else f"⚠️ Low SSIM (< {_q_min:.2f})"
        )
        _q_line = (
            f"\n<i>{tc.html_escape(_q_badge)}</i>"
            if _cap_parse_mode == "html"
            else f"\n{_q_badge}"
        )
        pcap = tc.clamp_telegram_caption(f"{pcap}{_q_line}", 1024, parse_mode=_cap_parse_mode)

    # --- Stage 3 Overlapped Producer-Consumer Pipeline Handoff (opt-in, single-pass) ---
    if (
        is_pipeline_overlap_enabled()
        and tc.ejob.jobs() == 1
        and not ctx.is_batch
        and not getattr(tc._bot, "shutting_down", False)
    ):
        if ctx.dump_task is not None:
            if not ctx.dump_task.done():
                try:
                    await tc.asyncio.wait_for(tc.asyncio.shield(ctx.dump_task), timeout=30)
                except TimeoutError:
                    tc.LOGS.warning(
                        f"[thing] dump_task timed out after 30s before pipeline handoff (queue_id={ctx.queue_id})"
                    )
                    ctx.dump_task.cancel()
                except Exception:
                    pass
            try:
                await ctx.dump_task
            except (tc.asyncio.CancelledError, Exception):
                pass
            ctx.dump_task = None

        ctx.isolated_thumb = isolate_thumb_for_upload(tc.thumb2)
        if ctx.download and tc.conf.COMP_MODE:
            ctx.download.un_register(True)
            ctx.download_unregistered = True

        _op_cid_p = tc.extract_chat_id(ctx.op, fallback=None) if ctx.op is not None else None
        _op_mid_p = getattr(ctx.op, "id", None) if ctx.op is not None else None
        _pipe_log_enc_id = (
            f"{_op_cid_p}:{_op_mid_p}" if (_op_cid_p is not None and _op_mid_p is not None) else None
        )
        _org_sz_snap = await tc.asyncio.to_thread(tc.size_of, ctx.dl) if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else int((ctx._ckpt or {}).get("dl_size") or 0)
        _out_sz_snap = await tc.asyncio.to_thread(tc.size_of, ctx.out) if (ctx.out and await tc.asyncio.to_thread(tc.file_exists, ctx.out)) else 0
        _rec_h_snap = int(
            (ctx._src_meta or {}).get("height")
            or ((ctx._qmeta_job or {}).get("height") if isinstance(ctx._qmeta_job, dict) else 0)
            or 0
        )
        _rec_uid_snap = (
            str((ctx._qmeta_job or {}).get("file_unique_id") or "")
            if isinstance(ctx._qmeta_job, dict)
            else ""
        )
        _avg_fps_snap = 0.0
        try:
            _p_fps = getattr(getattr(ctx.encode, "_progress_state", None), "fps", None)
            if isinstance(_p_fps, (int, float)) and float(_p_fps) > 0:
                _avg_fps_snap = float(_p_fps)
            elif not ctx.smart_remuxed and (ctx.eet - ctx._set) > 0.1 and float(ctx.input_duration or 0.0) > 0:
                _src_fps_v = float((ctx._src_meta or {}).get("fps") or 0.0)
                if _src_fps_v > 0:
                    _avg_fps_snap = (float(ctx.input_duration) * _src_fps_v) / max(0.1, ctx.eet - ctx._set)
        except Exception:
            _avg_fps_snap = 0.0

        if ctx.policies.get("anilist_video_cover"):
            try:
                from .transcode_delivery import resolve_anilist_video_cover_for_job

                _pipe_cat = ctx.decisions.get("category") or (
                    ctx._qmeta_job.get("category") if isinstance(ctx._qmeta_job, dict) else None
                )
                ctx._pipe_anilist_cover = await resolve_anilist_video_cover_for_job(
                    name=ctx.name, title=ctx.title, category=_pipe_cat, enabled=True
                )
            except Exception:
                ctx._pipe_anilist_cover = None

        upload_ctx = UploadJobContext(
            variant_fp=ctx._variant_fp,
            video_cover_override=ctx._pipe_anilist_cover,
            visual_restore_note=ctx.visual_restore_note,
            quality_below_threshold=bool(ctx.decisions.get("quality_below_threshold", False)),
            content_category=ctx.decisions.get("category"),
            queue_id=ctx.queue_id,
            chat_id=ctx.chat_id,
            target_chat_id=tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id),
            target_c_id=ctx.target_c_id,
            enc_id=ctx._id,
            log_enc_id=_pipe_log_enc_id,
            name=ctx.name,
            fname=fname,
            out=ctx.out,
            dl_to_clean=ctx.dl,
            dl_client=ctx.download,
            used_prefetch=bool(ctx.used_prefetch),
            thumb_path=ctx.isolated_thumb,
            src_uri=(
                str(getattr(tc.einfo, "uri", None))
                if getattr(tc.einfo, "uri", None)
                and str(getattr(tc.einfo, "uri", None)).lower().startswith(("http://", "https://"))
                else None
            ),
            org_size=int(_org_sz_snap or 0),
            out_size=int(_out_sz_snap or 0),
            meta=ctx._qmeta_job if isinstance(ctx._qmeta_job, dict) else {},
            job_val=ctx.job_val,
            message=ctx.message,
            msg_p=ctx.msg_p,
            msg_t=ctx.msg_t,
            op=ctx.op,
            sender_id=ctx.sender_id,
            sender_id_num=ctx.sender_id_num,
            caption=pcap,
            caption_template=_cap_tmpl,
            caption_context=_cap_ctx,
            caption_parse_mode=_cap_parse_mode,
            spoiler=bool(ctx._job_spoiler),
            src_meta=ctx._src_meta if isinstance(ctx._src_meta, dict) else None,
            sminfo=tc.ejob.sminfo,
            input_duration=float(ctx.input_duration or 0.0),
            encode_s=max(0.0, ctx.eet - ctx._set),
            etime=ctx.etime,
            dl_s=max(0.0, ctx.edt - ctx.sdt),
            dtime=ctx.dtime,
            mux_msg=f"Muxed in {ctx.mtime}\n" if ctx.mux_args else "",
            pass_idx=int(ctx._pass_idx),
            param_file=ctx.param_file,
            pending_files=tuple(tc.ejob.get_pending()),
            remaining_jobs=int(tc.ejob.jobs()),
            template_hash=ctx._tpl_hash,
            nani=ctx.nani,
            checkpoint_stage="MUXED" if ctx.mux_args is not None else "ENCODED",
            resumed_stage=ctx.resume.stage,
            ckpt_uploaded_targets=frozenset(ctx.resume.delivered),
            upload_targets=tuple(getattr(tc.conf, "UPLOAD_TARGETS", ["telegram"]) or ["telegram"]),
            log_channel=ctx.log_channel,
            fchannel=ctx._job_fchannel if ctx._job_fchannel is not None else tc.conf.FCHANNEL,
            fbanner=bool(tc.conf.FBANNER),
            fsticker=tc.conf.FSTICKER,
            fcodec=tc.conf.FCODEC,
            v=ctx.v,
            f=ctx.f,
            n=ctx.n,
            ani=ctx.ani,
            rlsgrp=ctx.rlsgrp,
            select=tc.einfo.select,
            cached_dl=bool(tc.einfo.cached_dl),
            quiet_mode=bool(ctx.quiet_mode),
            job_preset_name=ctx._job_preset_name,
            target_size_note=ctx.target_size_note,
            watermark_note=ctx.watermark_note,
            hdr_note=ctx.hdr_note,
            vfr_guard_note=ctx.vfr_guard_note,
            container_guard_note=ctx.container_guard_note,
            size_guard_note=ctx.size_guard_note,
            autocrop_note=ctx.autocrop_note,
            hardsub_note=ctx.hardsub_note,
            loudnorm_note=ctx.loudnorm_note,
            smart_audio_note=ctx.smart_audio_note,
            acrf_note=ctx.acrf_note,
            track_policy_note=ctx.track_policy_note,
            autorule_note=ctx.autorule_note,
            smart_remuxed=bool(ctx.smart_remuxed),
            smart_remux_note=ctx.smart_remux_note,
            hw_fallback_used=bool(ctx.hw_fallback_used),
            oom_fallback_used=bool(getattr(ctx.encode, "_oom_fallback_used", False)),
            dup_info=ctx._dup_info if isinstance(ctx._dup_info, dict) else None,
            rec_height=_rec_h_snap,
            rec_uid=_rec_uid_snap,
            avg_fps=_avg_fps_snap,
            lineage=dict(ctx.decisions),
            out_profile=_cap_out_profile if isinstance(_cap_out_profile, dict) else None,
        )

        if ctx.msg_p and upload_pipeline.is_active:
            try:
                await tc.tg_gate.safe_edit_message(
                    ctx.msg_p,
                    f"`Encoding complete. Queued for upload: {ctx.name}…`",
                    buttons=[],
                    priority=tc.tg_gate.PRIORITY_LOW,
                    force=False,
                )
            except Exception:
                pass

        try:
            await upload_pipeline.enqueue(upload_ctx)
        except PipelineShuttingDownError:
            tc.LOGS.info(
                f"[thing] Pipeline shutting down during handoff for queue_id={ctx.queue_id}; "
                f"preserving ENCODED checkpoint & output for resume."
            )
            if ctx.isolated_thumb:
                await tc.asyncio.to_thread(tc.s_remove, ctx.isolated_thumb)
                ctx.isolated_thumb = None
            ctx.keep_cached_download = True
            ctx.keep_journal_ckpt = True
            ctx.keep_job_map = True
            ctx.keep_ejob_state = False
            return
        ctx.isolated_thumb = None
        ctx.handed_off_to_pipeline = True
        ctx.keep_cached_download = True
        ctx.keep_journal_ckpt = True
        ctx.keep_job_map = True
        ctx.keep_ejob_state = False
        tc.LOGS.info(
            f"[thing] Handed off queue_id={ctx.queue_id} ({ctx.name}) to Stage 3 upload pipeline; "
            f"advancing Stage 2 immediately."
        )
        return

    if ctx.msg_p:
        try:
            await tc.tg_gate.safe_edit_message(
                ctx.msg_p,
                f"`Encoding complete. Uploading {ctx.name}…`",
                buttons=[],
                priority=tc.tg_gate.PRIORITY_NORMAL,
                force=True,
            )
        except Exception:
            pass
    elif ctx.quiet_mode:
        await tc._update_quiet_dashboard(ctx.chat_id, active_name=ctx.name, stage="Uploading", force=False)
    await tc.edit_message(ctx.op, f"`Uploading…` `{ctx.out}`", force=True, min_interval=0.0) if ctx.op else None

    # --- Multi-destination upload via coordinator ---
    ctx.target_chat_id = tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id)

    async def _on_upload_target_done(dest_name: str, _res_obj):
        if ctx.queue_id is None:
            return
        try:
            _dest_low = str(dest_name).lower()
            ctx.resume.delivered.add(_dest_low)
            _stage_lbl = "UPLOADED_TG" if _dest_low == "telegram" else f"UPLOADED_{_dest_low.upper()}"
            await tc.asyncio.to_thread(record_checkpoint,
                ctx.queue_id,
                _stage_lbl,
                pass_index=ctx._pass_idx,
                dl_path=ctx.dl,
                out_path=ctx.out,
                template_hash=ctx._tpl_hash,
                uploaded_target=_dest_low,
                batch_select=tc.einfo.select,
                source_name=ctx.name,
            )
        except Exception:
            pass

    _up_extra = {}
    if ctx.decisions.get("category") == "nsfw":
        _up_extra["content_category"] = "nsfw"
    if ctx._job_spoiler:
        _up_extra["has_spoiler"] = True
    if ctx.resume.delivered:
        _up_extra["skip_targets"] = set(ctx.resume.delivered)
    if _cap_tmpl and tc._re.search(r"\{\??part_tag\}", _cap_tmpl, tc._re.IGNORECASE) and _cap_ctx:
        _up_extra["caption_template"] = _cap_tmpl
        _up_extra["caption_context"] = _cap_ctx
    if _cap_parse_mode is not None:
        _up_extra["caption_parse_mode"] = _cap_parse_mode
    _up_extra["on_target_done"] = _on_upload_target_done
    from . import job_control

    _up_extra["dashboard_slot_sink"] = lambda slot: job_control.bind_inline_upload_slot(ctx, slot)

    _anilist_cover = None
    if ctx.policies.get("anilist_video_cover"):
        from .transcode_delivery import resolve_anilist_video_cover_for_job

        _ani_cat = ctx.decisions.get("category") or (
            ctx._qmeta_job.get("category") if isinstance(ctx._qmeta_job, dict) else None
        )
        _anilist_cover = await resolve_anilist_video_cover_for_job(
            ctx.name, title=ctx.title, category=_ani_cat, enabled=True
        )
        if _anilist_cover:
            _up_extra["video_cover_override"] = _anilist_cover

    try:
        upload_stage = await tc.upload_to_all(
            filepath=ctx.out,
            chat_id=ctx.target_chat_id,
            reply_msg=ctx.msg_p,
            thumb=tc.thumb2,
            caption=pcap,
            message=ctx.message,
            sender_id=ctx.sender_id,
            _id=ctx._id,
            title=ctx.name,
            **_up_extra,
        )
    finally:
        if _anilist_cover:
            await tc.asyncio.to_thread(tc.s_remove, _anilist_cover)
    eut = tc.time.time()
    utime = tc.tf(eut - ctx.sut)

    # Check if upload stage was cancelled
    tg_result = upload_stage.telegram
    tr_result = upload_stage.turbo
    upload_was_cancelled = (
        (tg_result and not tg_result.success and tg_result.state == "CANCELLED")
        or (tr_result and not tr_result.success and tr_result.state == "CANCELLED" and not (tg_result and tg_result.success))
    )
    if upload_was_cancelled:
        await tc.cleanup_split_upload_state(ctx._id, ctx.out, ctx.target_chat_id)
        # Preserve original cancellation behavior
        ctx.m = f"`Upload of {ctx.out} was cancelled!`"
        if ctx.msg_p:
            await tc.edit_message(
                ctx.msg_p,
                ctx.m,
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
            )
        if ctx.op:
            await tc.edit_message(
                ctx.op,
                ctx.m,
                buttons=[],
                force=True,
                min_interval=0.0,
                priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
            )
        await tc.retire_job(ctx)
        await tc.asyncio.to_thread(tc.s_remove, tc.thumb2)
        if not ctx.kept_original_path and not (ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl)):
            await tc.asyncio.to_thread(tc.s_remove, ctx.out)
        return

    # Get the Telegram message object(s) for subsequent operations (copy, forward, reply)
    up = tg_result.message if tg_result and tg_result.success else None
    _tg_msgs = (
        list(tg_result.messages)
        if (tg_result and tg_result.success and getattr(tg_result, "messages", None))
        else ([up] if up else [])
    )

    # Log upload stage summary
    tc.LOGS.info(f"[thing] {upload_stage.summary}")

    # If no destination succeeded, check if retryable or fail cleanly
    retryable_delivery = any(
        result is not None and not result.success and getattr(result, "retryable", False)
        for result in (tg_result, tr_result)
    )
    if not upload_stage.overall_success or (
        retryable_delivery and ctx.queue_id in tc.get_queue()
        and tc.retry_attempts(ctx.queue_id) + 1 < tc.MAX_JOB_RETRIES
    ):
        _errors = []
        if tg_result and not tg_result.success:
            _errors.append(f"Telegram: {tg_result.error}")
        tr_result = upload_stage.turbo
        if tr_result and not tr_result.success:
            _errors.append(f"Turbo: {tr_result.error}")
        _err_detail = "; ".join(_errors) if _errors else "unknown"
        _active_results = [r for r in (tg_result, tr_result) if r is not None and not r.success]
        _can_retry_upload = (
            bool(_active_results)
            and any(getattr(r, "retryable", False) for r in _active_results)
            and ctx.queue_id is not None
            and await tc.schedule_retry(ctx.queue_id, _err_detail, scope=tc.upload_retry_scope(_active_results))
        )
        if _can_retry_upload:
            await tc.asyncio.to_thread(tc.s_remove, tc.thumb2)
            ctx.keep_journal_ckpt = True
            tc.LOGS.warning(
                f"[thing] Retryable upload failure (attempt {tc._job_attempts[ctx.queue_id]}/{tc.MAX_JOB_RETRIES}): {_err_detail}"
            )
            try:
                if ctx.msg_p:
                    await tc.edit_message(
                        ctx.msg_p,
                        f"`⚠️ Upload failed temporarily (attempt {tc._job_attempts[ctx.queue_id]}/{tc.MAX_JOB_RETRIES}). Retrying…`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                if ctx.op:
                    await tc.edit_message(
                        ctx.op,
                        f"`⚠️ Upload failed temporarily (attempt {tc._job_attempts[ctx.queue_id]}/{tc.MAX_JOB_RETRIES}). Retrying…`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                    )
            except Exception:
                pass
            ctx.keep_job_map = True
            ctx.keep_ejob_state, ctx.keep_cached_download = await tc._prepare_retry_state(
                ctx.queue_id,
                ctx.download,
                ctx.download_ready,
                ctx.dl,
                ctx.self_cached,
                ctx.using_cached_self,
                used_prefetch=ctx.used_prefetch,
            )
            if ctx.keep_journal_ckpt:
                ctx.keep_cached_download = True
            return
        await tc.cleanup_split_upload_state(ctx._id, ctx.out, ctx.target_chat_id)
        await tc.asyncio.to_thread(tc.s_remove, tc.thumb2)
        if not ctx.kept_original_path and not (ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl)):
            await tc.asyncio.to_thread(tc.s_remove, ctx.out)
        tc.LOGS.error(f"[thing] ALL UPLOADS FAILED | {_err_detail}")
        await tc.record_failure(
            ctx.queue_id,
            ctx.name,
            _err_detail or "Upload failed",
            job_val=ctx.job_val,
            timeline_job_id=ctx._id,
            err_type="UPLOAD",
        )
        tc._record_quiet_job_outcome(ok=False)
        try:
            if ctx.msg_p:
                await tc.edit_message(
                    ctx.msg_p,
                    f"`Upload failed: {_err_detail}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                )
            if ctx.op:
                await tc.edit_message(
                    ctx.op,
                    f"`Upload failed: {_err_detail}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                )
        except Exception:
            pass
        await tc.retire_job(ctx)
        if ctx._id:
            tc.e_cancel().pop(ctx._id, None)
        return

    if ctx.msg_p:
        try:
            await ctx.msg_p.delete()
        except Exception:
            pass
    if ctx.op:
        try:
            await ctx.op.delete()
        except Exception:
            pass
    if _tg_msgs and ctx.op:
        for _part_msg in _tg_msgs:
            if hasattr(_part_msg, "copy"):
                try:
                    await tc.tg_gate.execute(
                        _part_msg.copy,
                        chat_id=ctx.log_channel,
                        priority=tc.tg_gate.PRIORITY_NORMAL,
                        max_retries=2,
                    )
                except Exception:
                    pass

    org_s = await tc.asyncio.to_thread(tc.size_of, ctx.dl) if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else int((ctx._ckpt or {}).get("dl_size") or 0)
    out_s = await tc.asyncio.to_thread(tc.size_of, ctx.out) if (ctx.out and await tc.asyncio.to_thread(tc.file_exists, ctx.out)) else 0
    pe = (100 - ((out_s / org_s) * 100)) if org_s > 0 else 0.0
    per = f"{pe:.2f}%"
    mux_msg = f"Muxed in {ctx.mtime}\n" if ctx.mux_args else ""
    oom_fallback_used = bool(getattr(ctx.encode, "_oom_fallback_used", False))
    detail_notes: list[str] = []
    if ctx._job_preset_name:
        detail_notes.append(f"🎛 Preset: {ctx._job_preset_name}")
    if ctx.target_size_note:
        detail_notes.append(ctx.target_size_note)
    if ctx.watermark_note:
        detail_notes.append(f"💧 Watermark: {ctx.watermark_note}")
    if ctx.hdr_note:
        detail_notes.append(f"🌈 Tonemap: {ctx.hdr_note}")
    if ctx.visual_restore_note:
        detail_notes.append(f"✨ Visual Restore: {ctx.visual_restore_note}")
    if ctx.decisions.get("quality_below_threshold"):
        _q_ssim_n = ctx.decisions.get("ssim")
        _q_min_n = float(ctx.policies.get("min_ssim_threshold", 0.93))
        detail_notes.append(
            f"⚠️ Low SSIM: {float(_q_ssim_n):.3f} < {_q_min_n:.2f}"
            if _q_ssim_n is not None
            else f"⚠️ Low SSIM (< {_q_min_n:.2f})"
        )
    if ctx.vfr_guard_note:
        detail_notes.append(f"🎞 VFR Guard: {ctx.vfr_guard_note}")
    if ctx.container_guard_note:
        detail_notes.append(f"📦 Container Guard: {ctx.container_guard_note}")
    if ctx.size_guard_note:
        detail_notes.append(ctx.size_guard_note)
    if ctx.autocrop_note:
        detail_notes.append(f"✂️ Auto-Crop: {ctx.autocrop_note}")
    if ctx.hardsub_note:
        detail_notes.append(f"📝 Hardsub: {ctx.hardsub_note}")
    if ctx.loudnorm_note:
        detail_notes.append(f"🔊 Loudness: {ctx.loudnorm_note}")
    if ctx.smart_audio_note:
        detail_notes.append(f"🎵 {ctx.smart_audio_note}")
    if ctx.acrf_note:
        detail_notes.append(f"🎯 {ctx.acrf_note}")
    if ctx.track_policy_note:
        detail_notes.append(f"🎛 Tracks Rule: {ctx.track_policy_note}")
    if ctx.autorule_note:
        detail_notes.append(f"🧭 Auto-Rule: {ctx.autorule_note}")
    if ctx._job_spoiler:
        detail_notes.append("🫣 Privacy: Spoiler Mode")
    if ctx.resume.stage:
        detail_notes.append(f"♻️ Resumed: {ctx.resume.stage} checkpoint")
    if upload_stage.telegram and getattr(upload_stage.telegram, "part_count", 1) > 1:
        detail_notes.append(f"✂️ Telegram Auto-Split: {upload_stage.telegram.part_count} parts")
    if ctx._dup_info:
        detail_notes.append(f"♻️ History match: {ctx._dup_info['match_kind']}")
    if ctx.smart_remuxed:
        detail_notes.append(f"⚡ Mode: Smart Remuxed ({ctx.smart_remux_note})")
    if ctx.hw_fallback_used:
        detail_notes.append("🔄 Fallback: Software Encoder Retry")
    if oom_fallback_used:
        detail_notes.append("🧠 Fallback: Low-Memory OOM Retry")

    from bot.utils.webhook_utils import emit
    emit("encode_completed", name=ctx.name, input_bytes=org_s, output_bytes=out_s)
    try:
        _rec_height = int(
            (ctx._src_meta or {}).get("height")
            or ((ctx._qmeta_job or {}).get("height") if isinstance(ctx._qmeta_job, dict) else 0)
            or 0
        )
        _rec_uid = str((ctx._qmeta_job or {}).get("file_unique_id") or "") if isinstance(ctx._qmeta_job, dict) else ""
        _seq_avg_fps = 0.0
        try:
            _sp_fps = getattr(getattr(ctx.encode, "_progress_state", None), "fps", None)
            if isinstance(_sp_fps, (int, float)) and float(_sp_fps) > 0:
                _seq_avg_fps = float(_sp_fps)
            elif not ctx.smart_remuxed and (ctx.eet - ctx._set) > 0.1 and float(ctx.input_duration or 0.0) > 0:
                _seq_src_fps = float((ctx._src_meta or {}).get("fps") or 0.0)
                if _seq_src_fps > 0:
                    _seq_avg_fps = (float(ctx.input_duration) * _seq_src_fps) / max(0.1, ctx.eet - ctx._set)
        except Exception:
            _seq_avg_fps = 0.0
        from bot.utils.quarantine_utils import record_success
        from bot.workers.uploaders.coordinator import make_delivery_receipt

        await record_success(ctx.queue_id)
        await tc.record_encode_history(
            name=tc.path_split(ctx.out)[1] if ctx.out else ctx.name,
            input_bytes=org_s,
            output_bytes=out_s,
            elapsed_s=max(0.0, ctx.eet - ctx._set),
            codec=("copy" if ctx.kept_original_path else tc._extract_target_codec(ctx.nani, remuxed=ctx.smart_remuxed)),
            preset=ctx._job_preset_name or "",
            remuxed=ctx.smart_remuxed,
            fallback=bool(ctx.hw_fallback_used or oom_fallback_used),
            media_seconds=float(ctx.input_duration or 0.0),
            dl_seconds=max(0.0, ctx.edt - ctx.sdt),
            up_seconds=max(0.0, eut - ctx.sut),
            height=_rec_height,
            file_unique_id=_rec_uid,
            delivery_receipt=make_delivery_receipt(
                ctx._variant_fp, tg_result, ctx.chat_id, saved_bytes=org_s,
                encode_sec=max(0.0, ctx.eet - ctx._set), caption=pcap, parse_mode=_cap_parse_mode,
            ),
            avg_fps=_seq_avg_fps,
            lineage=tc.job_lineage(ctx.decisions, tg_result, ctx.chat_id),
            timeline_job_id=str(ctx._id or ctx.queue_id),
        )
    except Exception as _hist_exc:
        tc.LOGS.warning(f"[thing] Failed to record encode history: {_hist_exc}")

    tc._record_quiet_job_outcome(
        ok=True,
        saved_bytes=max(0, org_s - out_s),
        name=ctx.name,
        input_bytes=org_s,
        output_bytes=out_s,
        auto_healed=bool(oom_fallback_used),
        chat_id=ctx.chat_id,
    )

    _out_profile = dict(_cap_out_profile) if isinstance(_cap_out_profile, dict) else None
    mi = tc.ejob.sminfo
    _eff_fc_seq = tc.conf.FCHANNEL if ctx._job_fchannel is None else ctx._job_fchannel
    _need_mi = bool(up) and (not ctx.quiet_mode or bool(_eff_fc_seq))
    _want_dl_mi = bool(_need_mi and not mi and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl))
    _mi_fetched = bool(mi)
    ctx.forward_task = None
    if up:
        async def _fetch_dl_mi():
            nonlocal mi, _mi_fetched
            if _mi_fetched or not (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)):
                return
            _mi_fetched = True
            try:
                mi = tc.ejob.sminfo = await tc.info(ctx.dl)
            except Exception:
                mi = None

        try:
            from bot.utils.compare_utils import record_compare_pair

            _up_mid = getattr(up, "id", None)
            if isinstance(_up_mid, int) and not isinstance(_up_mid, bool):
                _raw_src_uri = getattr(tc.einfo, "uri", None)
                _http_src_uri = (
                    str(_raw_src_uri)
                    if _raw_src_uri and str(_raw_src_uri).lower().startswith(("http://", "https://"))
                    else None
                )
                record_compare_pair(
                    tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id),
                    _up_mid,
                    src_chat_id=ctx.chat_id,
                    src_msg_id=ctx.source_msg_id,
                    src_path=ctx.dl if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else None,
                    src_name=ctx.name,
                    enc_name=fname,
                    src_uri=_http_src_uri,
                )
        except Exception:
            pass
        # Generate and upload 10-screenshot gallery (and synced adaptive Auto-Sample when enabled)
        from bot.utils.preview_sources import resolve_preview_sources

        _shared_pool_dir = None
        _shared_pool_frames: list[tuple[float, str]] = []

        async def _run_gallery():
            ss_items = []
            gal_owned_dir = None
            try:
                import shutil as _shutil

                from bot.utils.screenshot_utils import (
                    cleanup_screenshots,
                    format_timestamp,
                    generate_screenshots,
                    overlay_timestamp_badge,
                )
                from bot.workers.uploaders.gallery import (
                    copy_gallery_to_log,
                    upload_screenshot_gallery,
                )

                if _shared_pool_frames:
                    # Reuse 10 evenly spaced raw frames from the shared 16-frame pool (zero extra FFmpeg!)
                    n_pool = len(_shared_pool_frames)
                    pick_count = min(10, n_pool)
                    if pick_count == n_pool:
                        chosen = list(_shared_pool_frames)
                    else:
                        chosen = [
                            _shared_pool_frames[int(round(i * (n_pool - 1) / max(1, pick_count - 1)))]
                            for i in range(pick_count)
                        ]
                    gal_owned_dir = await tc.asyncio.to_thread(tc.safe_join_under, "temp", f"gal_{tc.uuid.uuid4().hex[:10]}")
                    await file_io(tc.os.makedirs, gal_owned_dir, exist_ok=True)
                    dur_ref = preview_sources.screenshot_duration(_out_profile, ctx.input_duration)
                    _gal_sem = tc.asyncio.Semaphore(2)

                    async def _prep_gal_frame(idx: int, ts_v: float, src_p: str):
                        async with _gal_sem:
                            dst_p = tc.os.path.join(gal_owned_dir, f"screenshot_{idx:03d}.jpg")
                            await file_io(_shutil.copy2, src_p, dst_p)
                            ts_str = format_timestamp(ts_v, dur_ref or ts_v)
                            await file_io(overlay_timestamp_badge, dst_p, ts_str, title=ctx.name)
                            return (ts_v, dst_p)

                    ss_items = list(
                        await gather_post_work(
                            *(_prep_gal_frame(i, t, p) for i, (t, p) in enumerate(chosen, start=1))
                        )
                    )
                else:
                    tc.LOGS.info(f"[thing] Generating 10 screenshots from: {preview_sources.screenshot_path}")
                    ss_items = await generate_screenshots(
                        video_path=preview_sources.screenshot_path,
                        title=ctx.name,
                        count=10,
                    )
                if ss_items:
                    gallery_reply_id = up.id if hasattr(up, "id") else None
                    target_chat = tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id)
                    gallery_res = await upload_screenshot_gallery(
                        chat_id=target_chat,
                        screenshot_items=ss_items,
                        reply_to_message_id=gallery_reply_id,
                        title=ctx.name,
                        **({"screenshot_dir": gal_owned_dir} if gal_owned_dir else {}),
                        **({"has_spoiler": True} if ctx._job_spoiler else {}),
                        **({"content_category": "nsfw"} if ctx.decisions.get("category") == "nsfw" else {}),
                    )
                    if gallery_res and ctx.log_channel and ctx.op:
                        await copy_gallery_to_log(gallery_res, ctx.log_channel, source_chat_id=target_chat)
            except Exception as e:
                tc.LOGS.error(f"[thing] Screenshot gallery stage failed: {e}")
            finally:
                if gal_owned_dir:
                    await tc.asyncio.to_thread(tc.s_remove, gal_owned_dir, folders=True)
                elif ss_items:
                    try:
                        from bot.utils.screenshot_utils import cleanup_screenshots
                        cleanup_screenshots(ss_items)
                    except Exception:
                        pass

        async def _run_auto_sample():
            _sample_dir = None
            try:
                from bot.utils.sample_utils import (
                    _visual_sampling_interval,
                    build_auto_sample_options,
                    format_auto_sample_caption,
                    generate_sample_montage,
                    get_effective_auto_sample_min_duration,
                )
                from bot.workers.uploaders.upload import Uploader as _SampleUploader

                _valid_out_profile = (
                    _out_profile
                    if isinstance(_out_profile, dict) and float(_out_profile.get("duration") or 0.0) > 0.0
                    else None
                )
                _meta = _valid_out_profile or await tc.asyncio.wait_for(
                    tc.probe_media_details(ctx.out, timeout=20.0), timeout=25.0
                )
                _dur = _visual_sampling_interval(_meta)[1] if isinstance(_meta, dict) else None
                _min_dur = get_effective_auto_sample_min_duration()
                _s_opts, _plan = build_auto_sample_options(
                    _dur,
                    getattr(tc.conf, "AUTO_SAMPLE_ARGS", "-res 480 -q 32 -preset superfast -fps 24"),
                    min_duration=_min_dur,
                )
                if _s_opts is None or _plan is None:
                    _dur_s = f"{float(_dur):.1f}s" if _dur is not None else "unknown"
                    tc.LOGS.info(
                        f"[AutoSample] Skipped: duration {_dur_s} < min {_min_dur}s"
                    )
                    return

                _sample_dir = await tc.asyncio.to_thread(tc.safe_join_under, "temp", f"sample_{tc.uuid.uuid4().hex[:10]}")
                _sample_path, _s_segs, _ = await tc.asyncio.wait_for(
                    generate_sample_montage(
                        ctx.out,
                        _sample_dir,
                        _s_opts,
                        output_name=fname,
                        prefetched_meta=_meta,
                    ),
                    timeout=180.0,
                )
                _num_c, _clip_s = _plan
                _s_cap = format_auto_sample_caption(
                    fname,
                    _dur,
                    len(_s_segs) or _num_c,
                    _clip_s,
                    segments=_s_segs,
                )
                _s_up = _SampleUploader(ctx.sender_id_num, f"as:{ctx.target_c_id}:{getattr(up, 'id', 0)}")
                _s_msg = await tc.asyncio.wait_for(
                    _s_up.start(
                        tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id),
                        _sample_path,
                        None,
                        None,
                        _s_cap,
                        up,
                        force_video=True,
                        has_spoiler=ctx._job_spoiler,
                    ),
                    timeout=180.0,
                )
                if _s_msg and ctx.log_channel and ctx.op and hasattr(_s_msg, "copy"):
                    await tc.tg_gate.execute(
                        _s_msg.copy,
                        chat_id=ctx.log_channel,
                        priority=tc.tg_gate.PRIORITY_NORMAL,
                        max_retries=2,
                    )
            except TimeoutError:
                tc.LOGS.warning("[AutoSample] Timed out generating/uploading highlights (non-fatal)")
            except tc.asyncio.CancelledError:
                tc.LOGS.info("[AutoSample] Cancelled (non-fatal)")
                cur = tc.asyncio.current_task()
                if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                    raise
            except Exception as _as_exc:
                tc.LOGS.error(f"[AutoSample] Stage failed (non-fatal): {_as_exc}")
            finally:
                if _sample_dir:
                    await tc.asyncio.to_thread(tc.s_remove, _sample_dir, folders=True)

        async def _run_auto_sheet():
            _sheet_dir = None
            try:
                from bot.utils.sheet_utils import (
                    SheetOptions,
                    format_sheet_caption,
                    generate_contact_sheet,
                    upload_contact_sheet,
                )

                _sheet_opts = SheetOptions(rows=4, cols=4, as_doc=False)
                _sheet_dir = await tc.asyncio.to_thread(tc.safe_join_under, "temp", f"sheet_{tc.uuid.uuid4().hex[:10]}")
                _valid_sheet_meta = preview_sources.sheet_metadata(_out_profile)
                _sheet_path, _smeta = await tc.asyncio.wait_for(
                    generate_contact_sheet(
                        preview_sources.sheet_path,
                        _sheet_dir,
                        _sheet_opts,
                        display_name=fname,
                        prefetched_meta=_valid_sheet_meta,
                        prefetched_frames=_shared_pool_frames or None,
                    ),
                    timeout=120.0,
                )
                _sh_cap = format_sheet_caption(
                    fname, _sheet_opts, _smeta,
                    **({"content_category": "nsfw"} if ctx.decisions.get("category") == "nsfw" else {}),
                )
                _sh_msg = await tc.asyncio.wait_for(
                    upload_contact_sheet(
                        tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id),
                        _sheet_path,
                        _sh_cap,
                        reply_to_msg=up,
                        as_doc=False,
                        has_spoiler=ctx._job_spoiler,
                    ),
                    timeout=60.0,
                )
                if _sh_msg and ctx.log_channel and ctx.op and hasattr(_sh_msg, "copy"):
                    await tc.tg_gate.execute(
                        _sh_msg.copy,
                        chat_id=ctx.log_channel,
                        priority=tc.tg_gate.PRIORITY_NORMAL,
                        max_retries=2,
                    )
            except TimeoutError:
                tc.LOGS.warning("[AutoSheet] Timed out generating/uploading contact sheet (non-fatal)")
            except tc.asyncio.CancelledError:
                tc.LOGS.info("[AutoSheet] Cancelled (non-fatal)")
                cur = tc.asyncio.current_task()
                if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                    raise
            except Exception as _sh_exc:
                tc.LOGS.error(f"[AutoSheet] Stage failed (non-fatal): {_sh_exc}")
            finally:
                if _sheet_dir:
                    await tc.asyncio.to_thread(tc.s_remove, _sheet_dir, folders=True)

        if await tc.asyncio.to_thread(tc.file_exists, ctx.out) and not ctx.quiet_mode:
            want_sample = bool(getattr(tc._bot, "auto_sample", tc.conf.AUTO_SAMPLE))
            want_sheet = bool(getattr(tc._bot, "auto_sheet", getattr(tc.conf, "AUTO_SHEET", False)))
            if _out_profile is None:
                try:
                    from bot.utils.media_profile import probe_media_profile

                    _out_profile = await tc.asyncio.wait_for(probe_media_profile(ctx.out, timeout=20.0), timeout=25.0)
                except Exception:
                    _out_profile = None
            preview_sources = await resolve_preview_sources(
                tc._bot, ctx.dl, ctx.out, want_sheet=want_sheet
            )
            try:
                from bot.utils.telemetry import (
                    Stage3CacheAdvice,
                    should_serialize_stage3,
                    wait_for_stage3_ram_gate,
                )

                _serialize_s3 = should_serialize_stage3()
                cache_advice = Stage3CacheAdvice(ctx.out)
                if want_sheet and preview_sources.can_share_frames:
                    if await wait_for_stage3_ram_gate("shared_frame_pool", cache_advice=cache_advice):
                        # The gallery and sheet can only reuse frames from the same source.
                        try:
                            from bot.utils.screenshot_utils import generate_screenshots
                            from bot.utils.sheet_utils import get_sheet_frame_semaphore

                            _shared_pool_dir = await tc.asyncio.to_thread(tc.safe_join_under, "temp", f"fpool_{tc.uuid.uuid4().hex[:10]}")
                            await tc.asyncio.to_thread(tc.os.makedirs, _shared_pool_dir, exist_ok=True)
                            async with get_sheet_frame_semaphore():
                                _shared_pool_frames = await tc.asyncio.wait_for(
                                    generate_screenshots(
                                        video_path=preview_sources.screenshot_path,
                                        title=ctx.name,
                                        count=16,
                                        work_dir=_shared_pool_dir,
                                        overlay_timestamps=False,
                                    ),
                                    timeout=90.0,
                                )
                        except Exception as _pool_exc:
                            tc.LOGS.debug(f"[thing] Shared frame pool skipped: {_pool_exc}")
                            _shared_pool_frames = []

                gallery_deferred = False
                async def _gated_gallery():
                    nonlocal gallery_deferred
                    if _shared_pool_frames or await wait_for_stage3_ram_gate("gallery", cache_advice=cache_advice):
                        await _run_gallery()
                    else:
                        gallery_deferred = True

                async def _gated_sample():
                    # Preserve recovery opportunities for a deferred gallery or later sheet.
                    if _serialize_s3 and not gallery_deferred and not want_sheet:
                        from bot.utils.sample_utils import skip_known_short_auto_sample
                        if skip_known_short_auto_sample(
                            _out_profile,
                            getattr(tc.conf, "AUTO_SAMPLE_ARGS", "-res 480 -q 32 -preset superfast -fps 24"),
                        ):
                            return
                    if await wait_for_stage3_ram_gate("auto_sample", cache_advice=cache_advice):
                        await _run_auto_sample()

                async def _gated_sheet():
                    if _shared_pool_frames or await wait_for_stage3_ram_gate("auto_sheet", cache_advice=cache_advice):
                        await _run_auto_sheet()

                post_tasks = [_gated_gallery]
                if want_sample:
                    post_tasks.append(_gated_sample)
                if want_sheet:
                    post_tasks.append(_gated_sheet)
                if _want_dl_mi and not _mi_fetched:
                    post_tasks.append(_fetch_dl_mi)
                await run_post_tasks(post_tasks, _serialize_s3)
                # Other optional work may have released memory while the
                # output is still owned by this job. Recheck once, without
                # relaxing the safety gate or waiting another 20 seconds.
                if gallery_deferred and await wait_for_stage3_ram_gate("gallery_retry", max_wait_s=0.0):
                    tc.LOGS.info("[Stage3Gate] RAM recovered; running previously deferred gallery")
                    await _run_gallery()
            finally:
                if _shared_pool_dir:
                    await tc.asyncio.to_thread(tc.s_remove, _shared_pool_dir, folders=True)

        if _want_dl_mi and not _mi_fetched:
            await _fetch_dl_mi()

        ctx.forward_task = tc.track_background_task(
            tc.forward_(
                ctx.name,
                ctx.out,
                _tg_msgs if len(_tg_msgs) > 1 else up,
                mi,
                ctx.f,
                ctx.ani,
                ctx.n,
                ctx.param_file,
                queue_id=ctx.queue_id,
                fchannel=ctx._job_fchannel,
            ),
            name=f"forward:{ctx.queue_id}",
        )

    # Build upload stats (Turbo info if available)
    if upload_stage.turbo and upload_stage.turbo.success:
        _ti = upload_stage.turbo
        detail_notes.append(f"TurboViPlay Status: {_ti.state}")
        if _ti.video_id:
            detail_notes.append(f"TurboViPlay video_id: {_ti.video_id}")
    elif upload_stage.turbo and not upload_stage.turbo.success:
        _ti = upload_stage.turbo
        _err_txt = _ti.error or "Upload failed"
        detail_notes.append(f"TurboViPlay: ❌ {_ti.state} ({_err_txt})")

    dl_verb = "Cached" if tc.einfo.cached_dl else "Downloaded"
    phase_lines = [
        f"• {dl_verb} in {ctx.dtime}",
        f"• Encoded in {ctx.etime}",
    ]
    if mux_msg:
        phase_lines.append(f"• {mux_msg.strip()}")
    phase_lines.append(f"• Uploaded in {utime}")
    phase_lines.extend(detail_notes)

    # Build compact Before -> After /diff using already-probed MediaProfile dicts (zero extra ffprobe!)
    try:
        from bot.utils.media_profile import probe_media_profile
        from bot.utils.ui_utils import format_encode_diff

        if _out_profile is None and ctx.out and await tc.asyncio.to_thread(tc.file_exists, ctx.out):
            try:
                _out_profile = await tc.asyncio.wait_for(probe_media_profile(ctx.out, timeout=15.0), timeout=20.0)
            except Exception:
                _out_profile = None
        if ctx._src_meta is None and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
            try:
                ctx._src_meta = await tc.asyncio.wait_for(probe_media_profile(ctx.dl, timeout=15.0), timeout=20.0)
            except Exception:
                ctx._src_meta = None

        _diff_fname = tc.path_split(ctx.out)[1] if ctx.out else ctx.name
        _diff_mode_notes = " · ".join(
            x for x in (
                f"Preset: {ctx._job_preset_name}" if ctx._job_preset_name else "",
                ctx.smart_remux_note if ctx.smart_remuxed else "",
                ctx.hdr_note or "",
                ctx.autocrop_note or "",
                ctx.track_policy_note or "",
            )
            if x
        )
        _diff_inline = format_encode_diff(
            ctx._src_meta,
            _out_profile,
            input_bytes=org_s,
            output_bytes=out_s,
            elapsed_s=max(0.0, ctx.eet - ctx._set),
            filename=_diff_fname,
            mode_note=_diff_mode_notes,
            as_card=False,
        )
        _diff_card = format_encode_diff(
            ctx._src_meta,
            _out_profile,
            input_bytes=org_s,
            output_bytes=out_s,
            elapsed_s=max(0.0, ctx.eet - ctx._set),
            filename=_diff_fname,
            mode_note=_diff_mode_notes,
            as_card=True,
        )
        tc._bot.last_encode_diff = _diff_card
        if not isinstance(getattr(tc._bot, "recent_encode_diffs", None), list):
            tc._bot.recent_encode_diffs = []
        tc._bot.recent_encode_diffs.append(_diff_card)
        if len(tc._bot.recent_encode_diffs) > 10:
            del tc._bot.recent_encode_diffs[:-10]
        if _diff_inline:
            phase_lines.append("")
            phase_lines.extend(_diff_inline.splitlines())
    except Exception as _diff_exc:
        tc.LOGS.debug(f"[diff] Diff card generation skipped: {_diff_exc}")

    from bot.workers.auto.pipeline import build_encode_stats_html

    stats_html = build_encode_stats_html(
        tc.path_split(ctx.out)[1] if ctx.out else ctx.name,
        org_s,
        out_s,
        per,
        phase_lines,
    )

    _mi_parts = []
    if ctx.rlsgrp:
        _mi_parts.append(f"<b>🏷 Source:</b> <code>[{tc.html_escape(ctx.rlsgrp)}]</code>")
    if mi:
        _mi_parts.append(f'<b>📊 MediaInfo:</b> <a href="{tc.html_escape(mi, quote=True)}">View Report</a>')
    mi_html = "\n\n".join(_mi_parts)

    if up:
        if not ctx.quiet_mode:
            if mi_html:
                try:
                    mi_msg = await tc.tg_gate.execute(
                        up.reply,
                        mi_html,
                        parse_mode=tc.normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                        max_retries=2,
                    )
                    if mi_msg and ctx.op:
                        try:
                            await tc.tg_gate.execute(
                                mi_msg.copy,
                                chat_id=ctx.log_channel,
                                priority=tc.tg_gate.PRIORITY_NORMAL,
                                max_retries=2,
                            )
                        except Exception:
                            pass
                except Exception:
                    pass

            try:
                st_msg = await tc.tg_gate.execute(
                    up.reply,
                    stats_html,
                    parse_mode=tc.normalize_parse_mode("html", is_pyrogram=True),
                    disable_web_page_preview=True,
                    max_retries=2,
                )
                if st_msg and ctx.op:
                    try:
                        await tc.tg_gate.execute(
                            st_msg.copy,
                            chat_id=ctx.log_channel,
                            priority=tc.tg_gate.PRIORITY_NORMAL,
                            max_retries=2,
                        )
                    except Exception:
                        pass
            except Exception:
                pass
        elif ctx.op:
            try:
                await tc.reply_message(
                    ctx.op,
                    stats_html,
                    quote=True,
                    parse_mode="html",
                    disable_preview=True,
                    max_retries=2,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                pass
        if ctx.forward_task:
            await ctx.forward_task
    else:
        # Remote-only mode: log stats to LOG_CHANNEL via op if available
        if ctx.op:
            try:
                await tc.reply_message(
                    ctx.op,
                    stats_html,
                    quote=True,
                    parse_mode="html",
                    disable_preview=True,
                    max_retries=2,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                pass
        elif ctx.log_channel:
            try:
                await tc.pyro.send_message(
                    ctx.log_channel,
                    stats_html,
                    parse_mode=tc.normalize_parse_mode("html", is_pyrogram=True),
                    disable_web_page_preview=True,
                )
            except Exception:
                pass

    await tc.retire_job(ctx, force=False)
    remaining_pass = bool(tc.ejob.pending())
    if remaining_pass:
        ctx.keep_job_map = True
        ctx.keep_ejob_state = True
        ctx.keep_cached_download = bool(
            ctx.download_ready
            and ctx.dl
            and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)
            and (
                (
                    ctx.download is not None
                    and (ctx.self_cached or ctx.using_cached_self or getattr(tc.ejob, "prev_dl_client", None) is ctx.download)
                )
                or ctx.used_prefetch
                or ctx.resume.stage is not None
            )
        )
        if ctx.keep_cached_download:
            if ctx.queue_id is not None and ctx.dl:
                tc._prev_pass_dl_paths[ctx.queue_id] = ctx.dl
            await tc.cache_dl(cached=True, active_queue_id=ctx.queue_id)
        if ctx.queue_id is not None:
            try:
                await tc.asyncio.to_thread(record_checkpoint,
                    ctx.queue_id,
                    "DOWNLOADED" if (ctx.keep_cached_download and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else "PASS_DONE",
                    pass_index=ctx._pass_idx + 1,
                    dl_path=ctx.dl if (ctx.keep_cached_download and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else None,
                    batch_select=tc.einfo.select,
                    source_name=ctx.name,
                    completed_passes=[ctx._pass_idx],
                )
                ctx.keep_journal_ckpt = True
            except Exception:
                pass
    else:
        if ctx.queue_id is not None:
            tc._prev_pass_dl_paths.pop(ctx.queue_id, None)
            try:
                from bot.utils.journal_utils import (
                    clear_checkpoint as _clr_ckpt_done,
                )

                await tc.asyncio.to_thread(_clr_ckpt_done, ctx.queue_id)
            except Exception:
                pass
        ctx.keep_ejob_state = False
        ctx.keep_cached_download = False
        ctx.keep_journal_ckpt = False

    try:
        await tc.asyncio.to_thread(tc.s_remove, tc.thumb2)
        _out_is_dl = bool(ctx.kept_original_path or (ctx.dl and ctx.out and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl)))
        if not (_out_is_dl and ctx.keep_cached_download):
            await tc.asyncio.to_thread(tc.s_remove, ctx.out)
    except Exception as _cln_exc:
        tc.LOGS.debug(f"[thing] Post-complete cleanup warning: {_cln_exc}")



async def cleanup(ctx: tc.TranscodeJob):
    """Release resources owned by the worker after any exit path."""
    from bot.workers.auto.pipeline import (
        cleanup_video_cover,
        upload_pipeline,
    )

    if not ctx.handed_off_to_pipeline:
        await tc.asyncio.to_thread(cleanup_video_cover, ctx._pipe_anilist_cover)
    if ctx.queue_id not in tc._bot.queue and (ctx._qmeta_job or {}).get("web_subtitle"):
        from bot.utils.web_subs import discard
        await tc.asyncio.to_thread(discard, ctx._qmeta_job)
    if ctx._hardsub_tmp_dir:
        try:
            import shutil as _shutil_hs

            await tc.asyncio.to_thread(_shutil_hs.rmtree, ctx._hardsub_tmp_dir, ignore_errors=True)
        except Exception:
            pass
    if ctx.forward_task is not None:
        if not ctx.forward_task.done():
            try:
                await tc.asyncio.wait_for(tc.asyncio.shield(ctx.forward_task), timeout=15)
            except TimeoutError:
                ctx.forward_task.cancel()
            except Exception:
                pass
        try:
            await ctx.forward_task
        except (tc.asyncio.CancelledError, Exception):
            pass
    if ctx.dump_task is not None:
        if not ctx.dump_task.done():
            try:
                await tc.asyncio.wait_for(tc.asyncio.shield(ctx.dump_task), timeout=30)
            except TimeoutError:
                tc.LOGS.warning(f"[thing] dump_task timed out after 30s; cancelling before cleanup (queue_id={ctx.queue_id})")
                ctx.dump_task.cancel()
            except Exception:
                pass
        try:
            await ctx.dump_task
        except (tc.asyncio.CancelledError, Exception):
            pass
    tc.einfo.reset()
    if ctx.keep_journal_ckpt:
        ctx.keep_cached_download = True
    if not ctx.keep_cached_download:
        if ctx.download:
            if tc.conf.COMP_MODE and not ctx.download_unregistered:
                ctx.download.un_register(True)
            await ctx.download.clean_download()
            if ctx.queue_id is not None and (ctx.self_cached or ctx.using_cached_self or getattr(tc.ejob, "prev_dl_client", None) is ctx.download):
                tc.cancel_prefetch(target_qid=ctx.queue_id)
                tc.clear_self_cache(target_qid=ctx.queue_id)
        elif ctx.used_prefetch or ctx.resume.stage:
            if ctx.dl:
                await tc.asyncio.to_thread(tc.s_remove, ctx.dl, f"{ctx.dl}.temp")
            if ctx.queue_id is not None:
                tc.cancel_prefetch(target_qid=ctx.queue_id)
                tc.clear_self_cache(target_qid=ctx.queue_id)
    if getattr(ctx, "_autosub_tmp_dir", None):
        try:
            from bot.utils.autosub_utils import cleanup_autosub_dir

            await tc.asyncio.to_thread(cleanup_autosub_dir, ctx._autosub_tmp_dir)
        except Exception:
            pass
        ctx._autosub_tmp_dir = None
    if not ctx.keep_journal_ckpt and ctx.queue_id is not None:
        try:
            from bot.utils.journal_utils import clear_checkpoint as _clr_ckpt

            await tc.asyncio.to_thread(_clr_ckpt, ctx.queue_id)
        except Exception:
            pass
    if not ctx.handed_off_to_pipeline:
        if ctx._id:
            tc.e_cancel().pop(ctx._id, None)
            while ctx._id in tc.u_cancelled():
                tc.u_cancelled().remove(ctx._id)
        _op_cid = tc.extract_chat_id(ctx.op, fallback=None) if ctx.op is not None else None
        _op_mid = getattr(ctx.op, "id", None) if ctx.op is not None else None
        if _op_cid is not None and _op_mid is not None:
            ctx._log_enc_id = f"{_op_cid}:{_op_mid}"
        if ctx._log_enc_id:
            tc.e_cancel().pop(ctx._log_enc_id, None)
    if not ctx.keep_job_map and ctx.queue_id is not None:
        tc.clear_job_map_override(ctx.queue_id)
    if not ctx.keep_ejob_state:
        if ctx.queue_id is not None:
            tc._prev_pass_dl_paths.pop(ctx.queue_id, None)
        await tc.asyncio.to_thread(tc.ejob.reset, force=True)
    if (
        not ctx.handed_off_to_pipeline
        and not ctx.lookup_error
        and ctx.queue_id is not None
        and not getattr(tc._bot, "shutting_down", False)
    ):
        if not tc.get_queue() and not upload_pipeline.is_active and not ctx.handed_off_to_pipeline:
            from bot.utils.webhook_utils import emit
            emit("queue_drained")
        _digest_chat = ctx.queue_id[0] if isinstance(ctx.queue_id, tuple) and ctx.queue_id else None
        if _digest_chat is not None:
            if tc._is_quiet_mode():
                if tc.get_queue():
                    await tc._maybe_send_quiet_milestone_digest(_digest_chat)
                elif not upload_pipeline.is_active:
                    await tc._maybe_send_quiet_digest(_digest_chat)
            elif not tc.get_queue() and not upload_pipeline.is_active:
                await tc._maybe_send_run_recap(_digest_chat)
    if ctx.queue_id is not None or ctx.download_ready or ctx.encode is not None:
        try:
            from bot.utils.telemetry import reclaim_memory

            await tc.asyncio.to_thread(reclaim_memory, "post_encode")
        except Exception:
            pass
    if not getattr(tc._bot, "shutting_down", False):
        _base_sleep = 5.0 if tc.tg_gate.is_flooded() else (0.0 if ctx.handed_off_to_pipeline else 1.0)
        _cooldown_s = float(
            getattr(tc._bot, "inter_job_cooldown_sec", getattr(tc.conf, "INTER_JOB_COOLDOWN_SEC", 0.0)) or 0.0
        )
        if _cooldown_s > _base_sleep and (ctx.download_ready or ctx.encode is not None) and bool(tc.get_queue()):
            tc.LOGS.info(f"[thing] Polite inter-job cooldown: sleeping {_cooldown_s:.0f}s before next queued job…")
            await tc.asyncio.sleep(_cooldown_s)
        elif _base_sleep > 0:
            await tc.asyncio.sleep(_base_sleep)
        else:
            await tc.asyncio.sleep(0)
