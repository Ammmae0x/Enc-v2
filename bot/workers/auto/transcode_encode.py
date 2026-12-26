"""Prepare, encode and verify a local delivery artifact."""
from __future__ import annotations

import math
import re

from . import transcode as tc


def _picture_validation(ctx):
    duration = ctx.decisions.get("picture_duration")
    return {"picture_duration": duration} if duration is not None else {}


def _read_mux_args():
    with open(tc.mux_file, "r", encoding="utf-8", errors="replace") as file:
        return file.read().rstrip()


async def _finalize_media_policy(ctx, cmd, uploaded, _is_ladder_job):
    """Decide remux eligibility and track order before tuning or tagging."""
    from bot.utils import video_intel

    try:
        prepared = dict(ctx.decisions)
        effective = dict(ctx.policies)
        if uploaded or _is_ladder_job or ctx.target_size_note or ctx.hdr_note or ctx.watermark_note or ctx.hardsub_note:
            effective.update(smart_low_bitrate_bypass=False, sample_crf_tuner=False)
        if ctx.hdr_note:
            effective["preserve_color_tags"] = False
        if ctx.target_size_note:
            ctx.policies["auto_quality_retry"] = False
            ctx.policies["quality_guard_enabled"] = False
        cmd = await video_intel.prepare(cmd, ctx.dl, ctx.out, ctx.name, effective, prepared)
        ctx.decisions = prepared
        if ctx.decisions.get("bypass_reason"):
            ctx.smart_remuxed = True
            ctx.smart_remux_note = ctx.decisions["bypass_reason"]
        if ctx.decisions.get("trim"):
            ctx.input_duration -= sum(ctx.decisions["trim"])
            ctx.decisions["source_offset"] = ctx.decisions["trim"][0]
    except Exception as intel_err:  # noqa: BLE001 - isolate optional analysis from primary upload
        tc.LOGS.exception("Optional media policy skipped: %s", intel_err)
    if not ctx.smart_remuxed and getattr(tc._bot, "auto_cgroup_tune", getattr(tc.conf, "AUTO_CGROUP_TUNE", True)):
        try:
            if ctx._src_meta is None:
                ctx._src_meta = await tc.probe_media_details(ctx.dl)
            _sw = int((ctx._src_meta or {}).get("width") or 0)
            _sh = int((ctx._src_meta or {}).get("height") or 0)
            cmd, _cg_note = await tc.asyncio.to_thread(tc.apply_cgroup_tune, cmd, src_width=_sw, src_height=_sh)
            if _cg_note:
                tc.LOGS.info(f"[cgroup_tune] Applied proactive bounds: {_cg_note}")
        except Exception as _cg_exc:
            tc.LOGS.debug(f"[cgroup_tune] Skipped (non-fatal): {_cg_exc}")

    if getattr(tc._bot, "clean_metadata", getattr(tc.conf, "CLEAN_METADATA", False)):
        try:
            from bot.utils.caption_template import (
                clean_filename as _clean_meta_fn,
            )
            from bot.utils.video_filters import apply_clean_metadata_flags

            if ctx._src_meta is None:
                ctx._src_meta = await tc.probe_media_details(ctx.dl)
            _cm_title = tc.os.path.splitext(_clean_meta_fn(ctx.name or ctx.file_name or ""))[0].strip()
            cmd, _cm_note = apply_clean_metadata_flags(
                cmd, clean_title=_cm_title, src_meta=ctx._src_meta
            )
        except Exception as _cm_exc:
            tc.LOGS.debug(f"[clean_metadata] Skipped (non-fatal): {_cm_exc}")

    cmd = await _apply_media_os_encode_hooks(ctx, cmd, uploaded, _is_ladder_job)
    return cmd


def _studio_output_index(cmd: list[str], output_path: str) -> int | None:
    """Target the actual output token, not the final token (which may be -y)."""
    matches = [i for i, token in enumerate(cmd) if str(token) == str(output_path)]
    return matches[0] if output_path and len(matches) == 1 else None


def _studio_output_start(cmd: list[str], output_idx: int) -> int:
    return max((i + 2 for i, token in enumerate(cmd[:output_idx]) if token == "-i"), default=0)


def _merge_ffmpeg_filter_arg(
    cmd: list[str], flag: str, expr: str, output_path: str,
) -> list[str]:
    """Append an output filter without clobbering an existing simple filter."""
    output_idx = _studio_output_index(cmd, output_path)
    if not expr or output_idx is None:
        return cmd
    alias = "-filter:v" if flag == "-vf" else "-filter:a"
    out = list(cmd)
    for idx in range(_studio_output_start(cmd, output_idx), output_idx - 1):
        if str(out[idx]).strip().lower() in (flag, alias):
            existing = str(out[idx + 1] or "").strip()
            out[idx + 1] = f"{existing},{expr}" if existing else expr
            return out
    out[output_idx:output_idx] = [flag, expr]
    return out


def _studio_selected_track_metadata(cmd: list[str], output_path: str, profile: dict):
    """Return source track metadata in known output order, not original order."""
    output_idx = _studio_output_index(cmd, output_path)
    if output_idx is None:
        return None, None, False, ["Studio output mapping is unknown"]
    opts = cmd[_studio_output_start(cmd, output_idx):output_idx]
    specs = []
    for i, token in enumerate(opts):
        if token == "-map" and i + 1 < len(opts):
            specs.append(opts[i + 1])
        elif token.startswith("-map="):
            specs.append(token.split("=", 1)[1])
    audio = profile.get("audio_streams")
    subs = profile.get("subtitle_streams")
    audio = audio if isinstance(audio, list) and all(isinstance(s, dict) for s in audio) else None
    subs = subs if isinstance(subs, list) and all(isinstance(s, dict) for s in subs) else None
    if not specs:
        # FFmpeg's automatic selection may choose any of several tracks.
        # Only a single known source track can be labeled unambiguously.
        if any(token == "-i" for token in cmd[:_studio_output_start(cmd, output_idx) - 2]):
            return None, None, False, ["Studio track metadata skipped for automatic multi-input mapping"]
        warnings = []
        if (audio is not None and len(audio) > 1) or (subs is not None and len(subs) > 1):
            warnings.append("Studio track metadata skipped for ambiguous automatic track selection")
        return (
            [] if "-an" in opts else audio if audio is not None and len(audio) <= 1 else None,
            [] if "-sn" in opts else subs if subs is not None and len(subs) <= 1 else None,
            False, warnings,
        )
    if not all(re.fullmatch(r"-?0(?::(?:[avstd]|[avstd]:[0-9]+|[0-9]+))?\??", spec, flags=re.IGNORECASE)
               for spec in specs):
        return None, None, True, ["Studio track metadata skipped for unsupported explicit mapping"]

    # Match using the same selection routine as /tracks. Absolute stream
    # numbers, optional maps, exclusions and reordering have one meaning.
    def indexed(streams):
        return streams is not None and all(type(s.get("index")) is int for s in streams)

    valid_audio, valid_subs = indexed(audio), indexed(subs)
    match_profile = {"audio_streams": audio if valid_audio else [], "subtitle_streams": subs if valid_subs else []}
    map_args = [token for spec in specs for token in ("-map", spec)]
    kept_audio, kept_subs = tc._extract_map_kept_stream_indices(map_args, match_profile)

    def select(streams, kept, valid, disabled):
        if disabled:
            return []
        if not valid or kept is None:
            return None
        by_index = {s["index"]: s for s in streams}
        return [by_index[i] for i in kept if i in by_index]

    mapped_audio = select(audio, kept_audio, valid_audio, "-an" in opts)
    mapped_subs = select(subs, kept_subs, valid_subs, "-sn" in opts)
    return mapped_audio, mapped_subs, bool(mapped_subs) or mapped_subs is None, []


def _apply_studio_plan_to_command(cmd: list[str], plan, output_path: str) -> tuple[list[str], list[str]]:
    """Apply a Studio plan only within a known output's FFmpeg option group."""
    output_idx = _studio_output_index(cmd, output_path)
    if output_idx is None:
        return cmd, ["Studio skipped: output argument was not uniquely identified"]
    result = list(cmd)
    output_opts = result[_studio_output_start(result, output_idx):output_idx]
    complex_graph = any(
        token in ("-filter_complex", "-filter_complex_script", "-lavfi") for token in result
    )
    warnings = []
    vf = plan.preprocess.get("video_filters") or []
    af = plan.audio_filters
    extra = []
    # A simple filter cannot share an output stream with a complex graph.
    # Preserve the user's graph rather than replacing or guessing its topology.
    if complex_graph and (vf or af):
        warnings.append("Studio simple filters skipped for existing complex filter graph")
    else:
        if vf and "-vn" not in output_opts:
            video_codec = next((
                output_opts[i + 1] for i in range(len(output_opts) - 2, -1, -1)
                if output_opts[i] in ("-c:v", "-codec:v", "-vcodec", "-c", "-codec")
            ), None)
            if video_codec == "copy":
                warnings.append("Studio video filters skipped for video stream copy")
            elif any(t.startswith(("-filter:v:", "-c:v:", "-codec:v:")) for t in output_opts):
                warnings.append("Studio video filters skipped for stream-specific video options")
            else:
                result = _merge_ffmpeg_filter_arg(result, "-vf", ",".join(vf), output_path)
        if af and "-an" not in output_opts:
            if any(t.startswith("-filter:a:") for t in output_opts):
                warnings.append("Studio audio filters skipped for stream-specific audio filters")
            else:
                result = _merge_ffmpeg_filter_arg(result, "-af", ",".join(af), output_path)
                # A filtered audio stream must be encoded, even if the preset
                # previously selected copy. The last output-scoped codec wins.
                extra.extend(plan.audio_codec_args)
    disabled_audio = "-an" in output_opts
    disabled_subs = "-sn" in output_opts or "-sn" in plan.subtitle_args
    if "-sn" not in output_opts:
        extra.extend(plan.subtitle_args)
    for flag, value in zip(plan.metadata_args[::2], plan.metadata_args[1::2]):
        if (disabled_audio and ":a:" in flag) or (disabled_subs and ":s:s:" in flag):
            continue
        extra.extend([flag, value])
    for flag, value in zip(plan.disposition_args[::2], plan.disposition_args[1::2]):
        if (disabled_audio and ":a:" in flag) or (disabled_subs and ":s:" in flag):
            continue
        extra.extend([flag, value])
    output_idx = _studio_output_index(result, output_path)
    if output_idx is not None:
        result[output_idx:output_idx] = extra
    return result, warnings


def _early_autosub_profile(ctx):
    """Resolve only the explicit, not-yet-staged Low RAM Soft profile."""
    from bot.utils import autosub_utils

    if (ctx.resume.stage in ctx.post_encode_stages or getattr(ctx, "resume_without_message", False)
            or not ctx.dl or getattr(ctx, "_autosub_early_attempted", False)):
        return None
    meta = getattr(tc._bot, "queue_meta", {}).get(ctx.queue_id)
    model_profile = autosub_utils.resolve_auto_sub_profile(meta)
    if (not isinstance(meta, dict) or meta.get("auto_sub_mode") != "soft"
            or model_profile not in ("low_ram", "ultra_low_ram")):
        return None
    return model_profile


async def _prepare_low_ram_autosub(ctx):
    """Stage explicit Low RAM Soft subtitles before probes and lookahead."""
    from bot.utils import autosub_utils
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.downloaders.dl_helpers import hold_background_prefetch

    model_profile = _early_autosub_profile(ctx)
    if model_profile is None:
        return
    ctx._autosub_early_attempted = True
    ctx._autosub_early_profile = model_profile
    tc.LOGS.info("[autosub] Preparing explicit %s Soft subtitles before video analysis.", model_profile)
    try:
        async with hold_background_prefetch(ctx.queue_id):
            # Stage 3 may own Pillow/FFmpeg and cached media for the previous
            # job. Drain it instead of starting an STT worker in parallel.
            # The single foreground job owns new pipeline submissions.
            if upload_pipeline.is_active:
                tc.LOGS.info("[autosub] Waiting for prior delivery to release its stage resources.")
                await upload_pipeline.wait_until_idle()
            srt, directory = await autosub_utils.generate_auto_sub_srt(ctx.dl, model_profile=model_profile)
        ctx._autosub_srt_path = srt
        ctx._autosub_tmp_dir = directory
    except Exception as exc:  # noqa: BLE001
        tc.LOGS.warning("[autosub] Early preparation skipped gracefully: %s", exc)


async def _apply_media_os_encode_hooks(ctx, cmd, uploaded, _is_ladder_job):
    """Opt-in Media OS hooks (adaptive_brain, preprocess_studio, job_timeline). Zero-op when off."""
    from bot.utils import (
        adaptive_brain,
        job_timeline,
        media_studio_pipeline,
        preprocess_studio,
    )
    from bot.utils.target_size import _extract_numeric_crf, replace_crf_in_command

    jid = str(getattr(ctx, "_id", None) or getattr(ctx, "queue_id", "") or "")

    if job_timeline.is_enabled() and jid:
        try:
            await tc.asyncio.to_thread(
                job_timeline.record_event,
                jid,
                "probed",
                meta={
                    "name": str(getattr(ctx, "name", "") or ""),
                    "preset": getattr(ctx, "_job_preset_name", None),
                    "height": (ctx._src_meta or {}).get("height")
                    if isinstance(ctx._src_meta, dict)
                    else None,
                },
            )
        except Exception as exc:  # noqa: BLE001
            tc.LOGS.debug(f"[job_timeline] probed hook skipped: {exc}")

    # 1. Opt-in per-title adaptive brain + convex hull
    wf_adaptive = (ctx.decisions or {}).get("workflow_adaptive_mode")
    if (adaptive_brain.is_enabled() or wf_adaptive in ("recommend", "auto")) and not ctx.smart_remuxed:
        try:
            if ctx._src_meta is None and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
                ctx._src_meta = await tc.probe_media_details(ctx.dl)
            meta = ctx._src_meta if isinstance(ctx._src_meta, dict) else {}
            in_b = (
                await tc.asyncio.to_thread(tc.size_of, ctx.dl)
                if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl))
                else int((ctx._ckpt or {}).get("dl_size") or 0)
            )
            mode = wf_adaptive if wf_adaptive in ("recommend", "auto") else adaptive_brain.get_mode()
            decision = await tc.asyncio.to_thread(
                adaptive_brain.decide,
                name=str(ctx.name or "media.mkv"),
                input_bytes=in_b,
                duration_seconds=float(ctx.input_duration or meta.get("duration") or 60.0),
                height=int(meta.get("height") or 720),
                width=int(meta.get("width") or 0),
                codec=str(tc._extract_target_codec(cmd) or "libx265"),
                preset=str(ctx._job_preset_name or ""),
                content_class=str((ctx.decisions or {}).get("category") or "general"),
                is_hdr=bool((ctx.decisions or {}).get("is_hdr")),
                ssim_floor=float((ctx.policies or {}).get("adaptive_min_ssim_floor", 0.93)),
                mode=mode,
            )
            if decision is not None:
                ctx.decisions["adaptive_decision"] = decision.to_dict()
                ctx.decisions["adaptive_mode"] = decision.mode
                ctx.decisions["adaptive_applied"] = False
                if decision.mode == "auto" and not getattr(ctx, "target_size_note", None) and not _is_ladder_job:
                    requested_crf = int(round(decision.recommended_crf))
                    cmd = replace_crf_in_command(cmd, requested_crf)
                    actual_crf = _extract_numeric_crf(cmd)
                    ctx.decisions["adaptive_applied"] = bool(actual_crf and actual_crf[1] == requested_crf)
                if job_timeline.is_enabled() and jid:
                    await tc.asyncio.to_thread(
                        job_timeline.record_event,
                        jid,
                        "adaptive_decision",
                        detail=decision.reason_summary,
                        meta={"adaptive_mode": decision.mode, "crf": decision.recommended_crf},
                    )
        except Exception as exc:  # noqa: BLE001
            tc.LOGS.debug(f"[adaptive_brain] Hook skipped: {exc}")

    # 2. Opt-in preprocess studio + media studio audio/subtitle hygiene
    wf_pp = (ctx.decisions or {}).get("workflow_preprocess")
    if (preprocess_studio.is_enabled() or isinstance(wf_pp, dict)) and not ctx.smart_remuxed and isinstance(cmd, list):
        try:
            if ctx._src_meta is None and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
                ctx._src_meta = await tc.probe_media_details(ctx.dl)
            meta = ctx._src_meta if isinstance(ctx._src_meta, dict) else {}
            pol = ctx.policies or {}
            wf_overrides = wf_pp if isinstance(wf_pp, dict) else {}
            out_ext = tc.os.path.splitext(str(ctx.out or ".mkv"))[1].lstrip(".").lower() or "mkv"
            audio_streams, subtitle_streams, has_sub_map, mapping_warnings = _studio_selected_track_metadata(
                cmd, str(ctx.out or ""), meta,
            )
            loudness = str(wf_overrides.get("loudness_profile") or pol.get("studio_loudness_profile", "passthrough"))
            downmix = bool(wf_overrides.get("dialogue_boost_downmix", pol.get("studio_dialogue_boost_downmix", False)))
            if audio_streams == []:
                loudness = "passthrough"
                downmix = False
            elif downmix and audio_streams is not None and len(audio_streams) > 1:
                # One shared -af must be valid for every selected audio stream.
                if any(int(stream.get("channels") or 0) < 6 for stream in audio_streams):
                    downmix = False
                    mapping_warnings.append("Studio dialogue downmix skipped for mixed audio layouts")
            has_sub_burn = any(
                re.search(r"(?:^|[,;\]])(?:subtitles|ass)=", str(tok)) for tok in cmd
            ) or bool((ctx.decisions or {}).get("subtitle_burn_in"))
            plan = await tc.asyncio.to_thread(
                media_studio_pipeline.build_studio_plan,
                profile=meta,
                container=out_ext,
                hdr_mode="off" if getattr(ctx, "hdr_note", None) else str(wf_overrides.get("hdr_mode") or pol.get("studio_hdr_tonemap_mode", "off")),
                denoise_preset=str(wf_overrides.get("denoise_preset") or pol.get("studio_denoise_preset", "off")),
                auto_deinterlace=bool(wf_overrides.get("auto_deinterlace", pol.get("auto_deinterlace", False))),
                interlaced_detected=bool(ctx.decisions.get("interlaced", meta.get("interlaced", False))),
                loudness_profile=loudness,
                dialogue_boost_downmix=downmix,
                audio_streams=audio_streams,
                subtitle_streams=subtitle_streams,
                hygiene_tags=bool(wf_overrides.get("hygiene_tags", pol.get("studio_track_hygiene", False))),
                preserve_subtitles=has_sub_map,
                burn_subtitles=has_sub_burn,
            )
            cmd, application_warnings = _apply_studio_plan_to_command(cmd, plan, str(ctx.out or ""))
            plan_details = plan.to_dict()
            plan_details["warnings"].extend([*mapping_warnings, *application_warnings])
            ctx.decisions["studio_plan"] = plan_details
        except Exception as exc:  # noqa: BLE001
            tc.LOGS.debug(f"[studio_pipeline] Hook skipped: {exc}")

    # 3. Opt-in offline STT Auto-Sub (zero overhead when off)
    attempt = None
    try:
        from bot.utils import autosub_utils

        _qmeta_as = getattr(ctx, "_qmeta_job", None)
        _as_mode = autosub_utils.resolve_effective_auto_sub_mode(ctx.policies, _qmeta_as)
        if _as_mode in ("soft", "hard"):
            model_profile = autosub_utils.resolve_auto_sub_profile(_qmeta_as)
            attempt = {
                "mode": _as_mode,
                "profile": model_profile,
                "status": "not_eligible",
            }
            ctx.decisions["auto_sub_attempt"] = attempt
        if attempt is not None and isinstance(cmd, list) and ctx.dl and ctx.out:
            if ctx._src_meta is None and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
                ctx._src_meta = await tc.probe_media_details(ctx.dl)
            if not autosub_utils.has_audio_stream(ctx._src_meta):
                inventory_known = isinstance(ctx._src_meta, dict) and any(
                    isinstance(ctx._src_meta.get(key), list)
                    for key in ("audio_streams", "audio_tracks", "streams")
                )
                attempt["status"] = "no_audio" if inventory_known else "audio_unverified"
            elif _as_mode == "hard" and tc._stream_copy(cmd):
                attempt["status"] = "skipped_stream_copy"
            else:
                if (_as_mode == "soft" and model_profile in ("low_ram", "ultra_low_ram")
                        and getattr(ctx, "_autosub_early_attempted", False)
                        and getattr(ctx, "_autosub_early_profile", None) == model_profile):
                    _srt_p = ctx._autosub_srt_path
                    _tmp_d = ctx._autosub_tmp_dir
                else:
                    if getattr(ctx, "_autosub_early_attempted", False) and ctx._autosub_tmp_dir:
                        await tc.asyncio.to_thread(autosub_utils.cleanup_autosub_dir, ctx._autosub_tmp_dir)
                        ctx._autosub_tmp_dir = None
                        ctx._autosub_srt_path = None
                    _srt_p, _tmp_d = await autosub_utils.generate_auto_sub_srt(
                        ctx.dl, profile=ctx._src_meta, model_profile=model_profile,
                    )
                if not _srt_p:
                    # The worker may have skipped for resource limits, found no
                    # speech, or failed. Its two-value contract cannot distinguish
                    # these outcomes, so do not claim any specific cause.
                    attempt["status"] = "not_generated"
                else:
                    ctx._autosub_tmp_dir = _tmp_d
                    if _as_mode == "soft":
                        planned = autosub_utils.build_softsub_mux_args(
                            cmd, _srt_p, str(ctx.out), src_profile=ctx._src_meta
                        )
                    else:
                        _as_flt = autosub_utils.build_hardsub_burn_filter(_srt_p)
                        planned = _merge_ffmpeg_filter_arg(cmd, "-vf", _as_flt, str(ctx.out))
                    if planned == cmd:
                        # For example, an explicit -sn or unresolved output token.
                        # Do not record an applied subtitle if nothing changed.
                        attempt["status"] = "command_unchanged"
                    else:
                        cmd = planned
                        ctx.autosub_note = f"Auto-Sub (EN {_as_mode})"
                        ctx.decisions["auto_sub_mode"] = _as_mode
                        ctx.decisions["auto_sub_profile"] = model_profile
                        attempt["status"] = "planned"
    except Exception as exc:  # noqa: BLE001
        if attempt is not None:
            attempt["status"] = "error"
        tc.LOGS.warning(f"[autosub] Hook skipped gracefully: {exc}")
    if attempt is not None:
        # This describes the encode plan only. Successful muxing/burning is
        # not asserted until the actual encoded output is verified.
        tc.LOGS.info(
            "[autosub] Plan status=%s mode=%s profile=%s",
            attempt["status"], attempt["mode"], attempt["profile"],
        )

    return cmd


def _adaptive_calibration_decision(ctx):
    """Only calibrate against an encode that actually used the recommendation."""
    decisions = ctx.decisions
    decision = decisions.get("adaptive_decision")
    if not isinstance(decision, dict) or decision.get("mode") != "auto" or not decisions.get("adaptive_applied"):
        return None
    if any(getattr(ctx, key, None) for key in ("_ckpt", "kept_original_path", "smart_remuxed", "hw_fallback_used")):
        return None
    if decisions.get("quality_retry") or getattr(getattr(ctx, "encode", None), "_oom_fallback_used", False):
        return None
    if (getattr(ctx, "_qmeta_job", None) or {}).get("retry_crf") is not None:
        return None
    return decision


def _encode_duration_ms(ctx) -> float | None:
    """Do not invent an elapsed duration when either timestamp is unknown."""
    try:
        start, end = float(ctx._set), float(ctx.eet)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(start) and math.isfinite(end) and 0 < start <= end):
        return None
    return (end - start) * 1000.0


async def encode_media(ctx: tc.TranscodeJob):
    """Prepare, encode and verify a local delivery artifact."""
    from bot.workers.auto.pipeline import (
        upload_pipeline,
    )
    from bot.utils.journal_utils import make_template_hash, record_checkpoint, load_valid_checkpoint

    ctx.nani, ctx._job_preset_name, ctx._pre_cmd = await tc.asyncio.to_thread(tc._resolve_encode_template, ctx.queue_id, ctx.param_file)
    from bot.utils import intel_settings, quality_utils, video_intel
    from bot.utils.media_profile import probe_media_profile

    ctx.policies = intel_settings.snapshot(tc._bot)
    policy_hash = ""
    media_policy = intel_settings.media_output_policy(ctx.policies)
    if (
        media_policy
        or video_intel.enabled(ctx.policies)
        or ctx.policies["auto_quality_check"]
        or ctx.policies.get("quality_guard_enabled")
        or str(ctx.policies.get("visual_restore", "off") or "off").strip().lower() != "off"
        or str(ctx.policies.get("smart_audio_mode", "off") or "off").strip().lower() != "off"
        or not bool(ctx.policies.get("hd_video_cover", True))
        or bool(ctx.policies.get("anilist_video_cover"))
    ):
        policy_hash = tc.json.dumps(
            {
                k: value
                for k, value in ctx.policies.items()
                if k in video_intel.TRANSFORMS
                or k in media_policy
                or k in (
                    "visual_restore",
                    "smart_audio_mode",
                    "quality_guard_enabled",
                    "min_ssim_threshold",
                    "hd_video_cover",
                    "anilist_video_cover",
                )
                or k.startswith(
                    (
                        "classifier_",
                        "sample_",
                        "edge_",
                        "content_",
                        "smart_fps_",
                        "low_bitrate_",
                        "subtitle_",
                        "auto_quality_",
                        "quality_",
                    )
                )
            },
            sort_keys=True,
        )
    if ctx.policies.get("workflow_engine_enabled"):
        from bot.utils.workflow_engine import list_workflows

        try:
            rules = await tc.asyncio.to_thread(list_workflows, include_legacy=False)
            policy_hash += "\nworkflow_rules=" + tc.json.dumps(rules, sort_keys=True)
        except (TypeError, ValueError, RuntimeError, OSError) as exc:
            # Unknown policy identity cannot safely reuse an earlier artifact.
            tc.LOGS.warning("[workflow_engine] Could not fingerprint workflow rules: %s", exc)
            policy_hash += f"\nworkflow_rules_unavailable={tc.time.time()}"
    ctx._tpl_hash = make_template_hash(ctx.nani + policy_hash if policy_hash else ctx.nani)
    if ctx.resume_without_message:
        ctx._tpl_hash = ctx._ckpt.get("template_hash") or ctx._tpl_hash
    elif ctx.resume.stage in ctx.post_encode_stages:
        _recheck = await tc.asyncio.to_thread(load_valid_checkpoint,
            ctx.queue_id,
            pass_index=ctx._pass_idx,
            template_hash=ctx._tpl_hash,
            batch_select=tc.einfo.select,
            source_name=ctx.name,
        )
        if _recheck and _recheck.get("stage") in ctx.post_encode_stages and _recheck.get("out_path") and await tc.asyncio.to_thread(tc.file_exists, _recheck["out_path"]):
            ctx.resume.stage = _recheck["stage"]
            ctx.resume.output = _recheck["out_path"]
            ctx.resume.delivered = {
                str(t).lower() for t in (_recheck.get("uploaded_targets") or []) if t
            }
        else:
            ctx.resume.downgrade()

    d_folder, d_fname = tc.path_split(ctx.dl)
    d_ext = tc.split_ext(d_fname)[-1]
    _dir = "encode"
    ctx._parse_extra = {"cmd_override": ctx._pre_cmd} if ctx._pre_cmd else {}
    _parse_src_name = tc._resolve_effective_parse_name(ctx.name, ctx.nani, direct_override=ctx.n)
    ctx.file_name, metadata_name = await tc.parse(
        _parse_src_name,
        d_fname,
        d_ext,
        anilist=ctx.ani,
        v=ctx.v,
        folder=d_folder,
        _filter=ctx.f,
        direct=ctx.n,
        p_file=ctx.param_file,
        **ctx._parse_extra,
    )
    ctx.out = await tc.asyncio.to_thread(tc.safe_join_under, _dir, ctx.file_name)
    if upload_pipeline.is_active:
        await upload_pipeline.wait_if_path_conflicts(ctx.out, ctx.dl)
    ctx.title, ctx.epi, ctx.sn, ctx.rlsgrp = await tc.dynamicthumb(
        _parse_src_name, anilist=(not ctx.n or ctx.ani), _filter=ctx.f
    )

    c_n = f"{ctx.title} {ctx.sn or ''}".strip()
    if tc.einfo.previous and tc.einfo.previous == c_n:
        pass
    else:
        tc.einfo.previous = c_n
        if ctx.op:
            try:
                await tc.tg_gate.execute(ctx.op.reply, "#" + c_n, max_retries=1, max_wait=3.0, raise_on_flood=False)
            except Exception:
                pass
        if ctx.msg_p and ctx.log_channel == ctx.chat_id and not ctx.quiet_mode:
            try:
                await tc.tg_gate.execute(ctx.msg_p.reply, "#" + c_n, max_retries=1, max_wait=3.0, raise_on_flood=False)
            except Exception:
                pass
    if tc.einfo.uri and tc.conf.DUMP_LEECH is True:
        ctx.target_chat_id = tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id)
        ctx.dump_task = tc.track_background_task(
            tc.dumpdl(ctx.dl, ctx.name, tc.thumb2, ctx.target_chat_id, ctx.message),
            name=f"dumpdl:{ctx.queue_id}",
        )
    defer_prefetch = False
    if tc.ejob.jobs() > 1:
        await tc.cache_dl(cached=True, active_queue_id=ctx.queue_id)
        if ctx.download is not None:
            tc.ejob.prev_dl_client = ctx.download
        ctx.self_cached = True
    elif len(ctx.queue) > 1 and tc.conf.CACHE_DL and not tc.einfo.batch:
        defer_prefetch = _early_autosub_profile(ctx) is not None
        if not defer_prefetch:
            await tc.cache_dl(active_queue_id=ctx.queue_id)
    ffmpeg_tmpl, _ep_meta, _file_meta = await tc.another(
        ctx.nani, ctx.title, ctx.epi, ctx.sn, metadata_name, ctx.dl, keep_placeholders=True
    )

    ctx._set = tc.time.time()
    tc.einfo.current = ctx.file_name
    tc.einfo._current = ctx.name

    _resumed_post_encode_no_dl = bool(
        ctx.resume.stage in ctx.post_encode_stages
        and ctx.resume.output
        and await tc.asyncio.to_thread(tc.file_exists, ctx.resume.output)
        and (not ctx.dl or not await tc.asyncio.to_thread(tc.file_exists, ctx.dl))
    )
    if _resumed_post_encode_no_dl:
        is_valid, val_err = True, None
    else:
        # Validate input file before expensive encode
        is_valid, val_err = await tc.validate_input_file(ctx.dl)
    if not is_valid:
        tc.LOGS.error(f"[thing] Input validation failed: {val_err}")
        try:
            if ctx.op:
                await tc.edit_message(
                    ctx.op,
                    f"`Input validation failed: {val_err}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                )
            if ctx.msg_p:
                await tc.edit_message(
                    ctx.msg_p,
                    f"`Input validation failed: {val_err}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                )
        except Exception:
            pass
        await tc.record_failure(
            ctx.queue_id,
            ctx.name,
            val_err or "Input validation failed",
            job_val=ctx.job_val,
            timeline_job_id=ctx._id,
            err_type="INPUT_INVALID",
        )
        tc._record_quiet_job_outcome(ok=False)
        await tc.retire_job(ctx)
        return

    # Capture input duration for output validation later
    if _resumed_post_encode_no_dl:
        ctx.input_duration = 0.0
    else:
        ctx.input_duration = await tc.get_file_duration(ctx.dl)
    ctx._dup_info = tc.detect_already_encoded_duplicate(
        ctx.name,
        await tc.asyncio.to_thread(tc.size_of, ctx.dl) if await tc.asyncio.to_thread(tc.file_exists, ctx.dl) else 0,
        getattr(tc._bot, "encode_history", None),
    )
    if ctx._dup_info:
        tc.LOGS.warning(
            f"[thing] Duplicate history match ({ctx._dup_info['match_kind']}): "
            f"{ctx.name} -> previous={ctx._dup_info['prev_name']}"
        )
    if ctx.quiet_mode:
        await tc._update_quiet_dashboard(ctx.chat_id, active_name=ctx.name, stage="Encoding", force=False)

    ctx.smart_remuxed = False
    ctx.smart_remux_note = ""
    ctx.hw_fallback_used = False
    ctx.watermark_note = None
    ctx.hdr_note = None
    ctx.visual_restore_note = None
    ctx.vfr_guard_note = None
    ctx.container_guard_note = None
    ctx.size_guard_note = None
    ctx.kept_original_path = False
    ctx.autocrop_note = None
    ctx.hardsub_note = None
    ctx.loudnorm_note = None
    ctx.smart_audio_note = None
    ctx.acrf_note = None
    ctx.track_policy_note = None
    ctx.autorule_note = None
    ctx.decisions = dict((ctx._ckpt or {}).get("decisions") or {}) if ctx.resume.stage in ctx.post_encode_stages else {}
    ctx.decisions.update(title=ctx.name, source_chat=ctx.chat_id, source_msg=ctx.source_msg_id)
    if (ctx._ckpt or {}).get("decisions", {}).get("quality_retry"):
        ctx.decisions["quality_retry"] = True
        ctx.decisions.update(
            {
                k: value
                for k, value in ctx._ckpt["decisions"].items()
                if k == "quality_attempts" or k.startswith("retry_")
            }
        )
    ctx.input_duration = ctx.decisions.get("expected_duration", ctx.input_duration)
    _skip_encode = False
    ctx._src_meta = None
    await _prepare_low_ram_autosub(ctx)
    if defer_prefetch:
        await tc.cache_dl(active_queue_id=ctx.queue_id)
    (
        _ar_applied,
        ctx.autorule_note,
        ctx._src_meta,
        ctx._qmeta_job,
    ) = await tc._evaluate_post_probe_autorules(
        ctx.queue_id,
        chat_id=ctx.chat_id,
        name=ctx.name,
        dl=ctx.dl,
        src_meta=ctx._src_meta,
        policies=ctx.policies,
        decisions=ctx.decisions,
        input_duration=float(ctx.input_duration or 0.0),
    )
    if not ctx.resume_without_message and _ar_applied and ctx.param_file == tc.ffmpeg_file and "preset" in _ar_applied:
        _pp_pre_name, _pp_pre_cmd = tc.resolve_job_preset_command(ctx.queue_id)
        if _pp_pre_cmd and _pp_pre_cmd != ctx.nani:
            ctx.nani = _pp_pre_cmd
            ctx._job_preset_name = _pp_pre_name
            ctx._parse_extra = {"cmd_override": _pp_pre_cmd}
            ctx._tpl_hash = make_template_hash(ctx.nani + policy_hash if policy_hash else ctx.nani)
            _pp_parse_src_name = tc._resolve_effective_parse_name(ctx.name, ctx.nani, direct_override=ctx.n)
            _new_file_name, metadata_name = await tc.parse(
                _pp_parse_src_name,
                d_fname,
                d_ext,
                anilist=ctx.ani,
                v=ctx.v,
                folder=d_folder,
                _filter=ctx.f,
                direct=ctx.n,
                p_file=ctx.param_file,
                **ctx._parse_extra,
            )
            if _new_file_name and _new_file_name != ctx.file_name:
                ctx.file_name = _new_file_name
                ctx.out = await tc.asyncio.to_thread(tc.safe_join_under, _dir, ctx.file_name)
                tc.einfo.current = ctx.file_name
                if upload_pipeline.is_active:
                    await upload_pipeline.wait_if_path_conflicts(ctx.out, ctx.dl)
            ffmpeg_tmpl, _ep_meta, _file_meta = await tc.another(
                ctx.nani, ctx.title, ctx.epi, ctx.sn, metadata_name, ctx.dl, keep_placeholders=True
            )
            if ctx.resume.stage in ctx.post_encode_stages:
                _recheck = await tc.asyncio.to_thread(load_valid_checkpoint,
                    ctx.queue_id,
                    pass_index=ctx._pass_idx,
                    template_hash=ctx._tpl_hash,
                    batch_select=tc.einfo.select,
                    source_name=ctx.name,
                )
                if (
                    _recheck
                    and _recheck.get("stage") in ctx.post_encode_stages
                    and _recheck.get("out_path")
                    and await tc.asyncio.to_thread(tc.file_exists, _recheck["out_path"])
                ):
                    ctx.resume.stage = _recheck["stage"]
                    ctx.resume.output = _recheck["out_path"]
                else:
                    ctx.resume.downgrade()

    _per_job_spoiler = ctx._qmeta_job.get("spoiler") if isinstance(ctx._qmeta_job, dict) else None
    ctx._job_spoiler = bool(
        _per_job_spoiler
        if _per_job_spoiler is not None
        else getattr(tc._bot, "spoiler_mode", getattr(tc.conf, "UVS", False))
    )
    ctx._job_fchannel = (
        ctx._qmeta_job.get("fchannel")
        if isinstance(ctx._qmeta_job, dict) and ctx._qmeta_job.get("fchannel") is not None
        else None
    )
    if (ctx._qmeta_job or {}).get("web_subtitle"):
        ctx._qmeta_job = dict(ctx._qmeta_job, skip=None)
    _ar_skip_mode = (
        str(ctx._qmeta_job.get("skip") or "").strip().lower()
        if isinstance(ctx._qmeta_job, dict) and ctx._qmeta_job.get("skip")
        else ""
    )

    if ctx.resume.stage in ctx.post_encode_stages and ctx.resume.output and await tc.asyncio.to_thread(tc.file_exists, ctx.resume.output):
        ctx.out = ctx.resume.output
        ctx.file_name = tc.path_split(ctx.out)[1]
        tc.einfo.current = ctx.file_name
        if ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl):
            ctx.kept_original_path = True
        ctx.eet = ctx._set
        ctx.etime = "0s (Resumed)"
        tc.LOGS.info(f"[journal] Skipping encode; using checkpointed output: {ctx.out}")
    elif _ar_skip_mode in ("compact", "copy") and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
        _skip_encode = True
        ctx.smart_remuxed = _ar_skip_mode == "copy"
        ctx.out = ctx.dl
        ctx.file_name = tc.path_split(ctx.out)[1]
        tc.einfo.current = ctx.file_name
        ctx.kept_original_path = True
        ctx.eet = ctx._set
        ctx.etime = "0s (Skipped)"
        ctx.size_guard_note = f"⚡ Skipped encode (autorule skip={_ar_skip_mode}); kept original"
        tc.LOGS.info(f"[autorule] Bypassing encode (skip={_ar_skip_mode}) for {ctx.dl}")
        try:
            await tc.asyncio.to_thread(record_checkpoint,
                ctx.queue_id,
                "ENCODED",
                pass_index=ctx._pass_idx,
                dl_path=ctx.dl,
                out_path=ctx.out,
                template_hash=ctx._tpl_hash,
                batch_select=tc.einfo.select,
                source_name=ctx.name,
            )
        except Exception:
            pass
    else:
        _safe_out = tc._disambiguate_protected_out_path(
            ctx.out, queue_id=ctx.queue_id, upload_pipeline=upload_pipeline
        )
        if _safe_out != ctx.out:
            ctx._variant_fp = None
            ctx.out = _safe_out
            ctx.file_name = tc.path_split(ctx.out)[1]
            tc.einfo.current = ctx.file_name

        # Resolve /tracks or /tracks rule BEFORE -target CRF probing so audio budget is exact
        _resolved_map_args = tc.peek_effective_job_map(ctx.queue_id)
        if not _resolved_map_args:
            try:
                from bot.utils.track_utils import (
                    build_map_from_track_policy,
                    get_track_policy,
                )

                _tpol = get_track_policy()
                if _tpol.get("enabled"):
                    if ctx._src_meta is None:
                        ctx._src_meta = await tc.probe_media_details(ctx.dl)
                    _pol_args, _pol_note = build_map_from_track_policy(
                        ctx._src_meta, _tpol, out_ext=tc.split_ext(ctx.out)[-1], cmd=ffmpeg_tmpl or ctx.nani
                    )
                    if _pol_args:
                        _resolved_map_args = _pol_args
                        ctx.track_policy_note = _pol_note
                        tc.LOGS.info(f"[tracks_rule] Applied declarative policy: {_pol_note}")
            except Exception as _tp_exc:
                tc.LOGS.debug(f"[tracks_rule] Skipped (non-fatal): {_tp_exc}")

        if _resolved_map_args and not (ctx._src_meta or {}).get("streams") and any(
            opt in str(ffmpeg_tmpl or ctx.nani) for opt in ("-filter_complex", "-lavfi")
        ):
            try:
                ctx._src_meta = await tc.probe_media_details(ctx.dl)
            except Exception:
                pass

        # Optional E-05 Smart Target-Size 2-point CRF probe
        _qmeta_cur = ctx._qmeta_job
        _target_sz = _qmeta_cur.get("target_size_bytes") if isinstance(_qmeta_cur, dict) else None
        if _target_sz and int(_target_sz) > 0 and ctx.input_duration > 0:
            try:
                from bot.utils.sample_utils import build_crf_updated_template
                from bot.utils.target_size import estimate_crf_for_target_size

                if ctx.msg_p:
                    try:
                        await tc.tg_gate.safe_edit_message(
                            ctx.msg_p,
                            f"<b>🎯 Probing CRF for target <code>{tc.html_escape(tc.hbs(int(_target_sz)))}</code>…</b>",
                            force=True,
                            parse_mode="html",
                            priority=tc.tg_gate.PRIORITY_NORMAL,
                        )
                    except Exception:
                        pass
                _ts_template = (
                    tc.apply_map_override(
                        ctx.nani, _resolved_map_args, source_streams=(ctx._src_meta or {}).get("streams")
                    )
                    if _resolved_map_args
                    else ctx.nani
                )
                _ts_kwargs = {"meta": ctx._src_meta} if ctx._src_meta is not None else {}
                _chosen_crf, _est_b, _ts_note = await estimate_crf_for_target_size(
                    ctx.dl, _ts_template, int(_target_sz), ctx.input_duration, "temp", **_ts_kwargs
                )
                ctx.nani = build_crf_updated_template(ctx.nani, _chosen_crf)
                ffmpeg_tmpl, _ep_meta, _file_meta = await tc.another(
                    ctx.nani, ctx.title, ctx.epi, ctx.sn, metadata_name, ctx.dl, keep_placeholders=True
                )
                ctx.target_size_note = f"🎯 {_ts_note}"
            except Exception as _ts_exc:
                tc.LOGS.warning(f"[target_size] Probe failed (falling back to template CRF): {_ts_exc}")

        _allow_shell_fb = True
        try:
            from bot.utils import preset_utils as _pu_exec

            _raw_tmpl = str(ctx.nani or "").strip()
            _q_pname = _qmeta_cur.get("preset") if isinstance(_qmeta_cur, dict) else None
            if _q_pname:
                _p_entry = _pu_exec.get_preset(_q_pname)
                if _p_entry and _p_entry.get("custom"):
                    _allow_shell_fb = False
            if _allow_shell_fb and _raw_tmpl:
                _custom_map, _ = _pu_exec._read_raw_store()
                if any(
                    str((v.get("command") if isinstance(v, dict) else v) or "").strip() == _raw_tmpl
                    for v in _custom_map.values()
                ):
                    _allow_shell_fb = False
        except Exception:
            pass
        cmd = tc._build_ffmpeg_exec(
            ffmpeg_tmpl,
            ctx.dl,
            ctx.out,
            ep_info=_ep_meta,
            metadata=_file_meta,
            allow_shell_fallback=_allow_shell_fb,
        )
        if _resolved_map_args:
            if (
                any(str(t).lower().startswith(("-disposition:a", "-disposition:s")) for t in (cmd if isinstance(cmd, (list, tuple)) else str(cmd).split()))
                and ctx._src_meta is None
            ):
                try:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                except Exception:
                    pass
            cmd = tc._reconcile_track_dispositions_for_map(cmd, _resolved_map_args, ctx._src_meta)
            cmd = tc.apply_map_override(
                cmd, _resolved_map_args, source_streams=(ctx._src_meta or {}).get("streams")
            )

        # Canonical filter order: crop -> tonemap -> scale -> text hardsub -> image watermark -> bitmap hardsub
        # Optional P8 Multi-point consensus `-autocrop` (global or per-job `-autocrop`)
        try:
            _per_job_crop = _qmeta_cur.get("autocrop") if isinstance(_qmeta_cur, dict) else None
            _want_crop = bool(
                _per_job_crop is True
                or (_per_job_crop is None and getattr(tc._bot, "auto_crop", getattr(tc.conf, "AUTO_CROP", False)))
            )
            if _want_crop:
                from bot.utils.video_filters import (
                    detect_consensus_crop,
                    inject_vf_filter,
                )

                if tc._stream_copy(cmd):
                    tc.LOGS.info("[autocrop] Skipping consensus crop because video stream uses stream-copy.")
                else:
                    if ctx._src_meta is None:
                        ctx._src_meta = await tc.probe_media_details(ctx.dl)
                    _cw = int((ctx._src_meta or {}).get("width") or 0)
                    _ch = int((ctx._src_meta or {}).get("height") or 0)
                    _crop_flt = await detect_consensus_crop(
                        ctx.dl, float(ctx.input_duration or 0.0), width=_cw, height=_ch, meta=ctx._src_meta
                    )
                    if _crop_flt:
                        cmd = inject_vf_filter(cmd, _crop_flt, before_scale=True)
                        ctx.autocrop_note = _crop_flt
                        tc.LOGS.info(f"[autocrop] Applied consensus crop: {_crop_flt}")
        except Exception as _ac_exc:
            tc.LOGS.debug(f"[autocrop] Skipped (non-fatal): {_ac_exc}")

        # Optional P7 Auto HDR10/HLG -> SDR tonemapping guard (global `hdr_mode` or per-job `-tonemap`)
        try:
            from bot.utils.video_filters import maybe_apply_hdr_tonemap

            _eff_hdr_mode = (
                (_qmeta_cur.get("tonemap") if isinstance(_qmeta_cur, dict) else None)
                or getattr(tc._bot, "hdr_mode", getattr(tc.conf, "HDR_MODE", "auto"))
            )
            if str(_eff_hdr_mode or "auto").strip().lower() not in ("off", "preserve"):
                if ctx._src_meta is None:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                cmd, ctx.hdr_note = maybe_apply_hdr_tonemap(cmd, ctx._src_meta, hdr_mode=str(_eff_hdr_mode))
                if ctx.hdr_note:
                    tc.LOGS.info(f"[hdr_tonemap] Applied {ctx.hdr_note} to {ctx.dl}")
        except Exception as _hdr_exc:
            tc.LOGS.debug(f"[hdr_tonemap] Skipped (non-fatal): {_hdr_exc}")

        try:
            _vr_mode = str(ctx.policies.get("visual_restore", "off") or "off").strip().lower()
            if _vr_mode != "off":
                from bot.workers.encoders.encode import apply_visual_restore

                _vr_cat = ctx.decisions.get("category") or (
                    _qmeta_cur.get("category") if isinstance(_qmeta_cur, dict) else None
                )
                if not _vr_cat and _vr_mode == "auto":
                    try:
                        from bot.utils.content_classifier import classify

                        if ctx._src_meta is None:
                            ctx._src_meta = await tc.probe_media_details(ctx.dl)
                        _vr_cat, _ = classify(
                            ctx.name, ctx._src_meta, overrides=getattr(tc._bot, "classifier_overrides", None)
                        )
                        ctx.decisions["category"] = _vr_cat
                    except Exception:
                        pass
                from bot.utils.video_filters import preserve_source_depth

                if ctx._src_meta is None:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                cmd, ctx.visual_restore_note = apply_visual_restore(
                    cmd, mode=_vr_mode, category=_vr_cat, hdr_passthrough=(
                        (not ctx.hdr_note and str(_eff_hdr_mode or "").lower() == "preserve")
                        or preserve_source_depth(cmd, ctx._src_meta or {}, ctx.hdr_note)
                    )
                )
                if ctx.visual_restore_note:
                    tc.LOGS.info(f"[visual_restore] Applied {ctx.visual_restore_note} to {ctx.dl}")
        except Exception as _vr_exc:
            tc.LOGS.debug(f"[visual_restore] Skipped (non-fatal): {_vr_exc}")

        # Optional P12 per-job subtitle burn-in (`-hardsub [idx|lang]`):
        # Text hardsub runs BEFORE watermark (so `subtitles=` stays inside `-vf` after crop/scale before image watermark wraps `-filter_complex`).
        # Bitmap hardsub runs AFTER watermark (so overlay chains cleanly onto `[vout]` if image watermark is active).
        _hs_chosen_sub = None
        _hs_sub_p = None
        _hs_fonts_d = None
        _hs_vid_indices = None
        _hs_sub_indices = None
        try:
            _hs_sel = _qmeta_cur.get("hardsub") if isinstance(_qmeta_cur, dict) else None
            if _hs_sel:
                from bot.utils.sub_utils import (
                    extract_subtitle_and_fonts,
                    inject_hardsub_into_ffmpeg_cmd,
                    select_subtitle_stream,
                )

                if ctx._src_meta is None:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                _vid_streams = (ctx._src_meta or {}).get("video_streams") or []
                _sub_streams = (ctx._src_meta or {}).get("subtitle_streams") or []
                _hs_vid_indices = [
                    int(s["index"]) for s in _vid_streams if isinstance(s, dict) and s.get("index") is not None
                ] or None
                _hs_sub_indices = [
                    int(s["index"]) for s in _sub_streams if isinstance(s, dict) and s.get("index") is not None
                ] or None
                _hs_chosen_sub = select_subtitle_stream(_sub_streams, None if _hs_sel is True else str(_hs_sel))
                if _hs_chosen_sub is not None:
                    ctx._hardsub_tmp_dir = await tc.asyncio.to_thread(tc.safe_join_under, "temp", f"hs_job_{tc.uuid.uuid4().hex[:8]}")
                    _hs_sub_p, _hs_fonts_d = await extract_subtitle_and_fonts(ctx.dl, _hs_chosen_sub, ctx._hardsub_tmp_dir)
                    if not _hs_chosen_sub.get("is_bitmap"):
                        cmd, ctx.hardsub_note = inject_hardsub_into_ffmpeg_cmd(
                            cmd,
                            sub_path=_hs_sub_p,
                            fonts_dir=_hs_fonts_d,
                            video_stream_indices=_hs_vid_indices,
                            subtitle_stream_indices=_hs_sub_indices,
                        )
                        if ctx.hardsub_note:
                            tc.LOGS.info(f"[hardsub] Applied {ctx.hardsub_note} to {ctx.dl}")
                else:
                    tc.LOGS.warning(f"[hardsub] No matching subtitle track ({_hs_sel!r}) in {ctx.dl}; skipping.")
        except Exception as _hs_exc:
            tc.LOGS.warning(f"[hardsub] Skipped due to error: {_hs_exc}")

        # Burn before overlays. Mux only after single-input analysis and container selection.
        uploaded = bool((_qmeta_cur or {}).get("web_subtitle"))
        if uploaded and _qmeta_cur.get("subtitle_mode") == "hardsub":
            from bot.utils.web_subs import inject
            if ctx._src_meta is None:
                ctx._src_meta = await tc.probe_media_details(ctx.dl)
            cmd, ctx.hardsub_note = await tc.asyncio.to_thread(inject, cmd, _qmeta_cur, ctx._src_meta)

        # Optional E-16 Watermark overlay (applied after autocrop, tonemap & text hardsub so scaling aligns cleanly)
        _wm_requested = False
        try:
            from bot.utils.watermark_utils import (
                apply_watermark_to_ffmpeg_cmd,
                load_watermark_config,
            )

            _wm_cfg = await tc.asyncio.to_thread(load_watermark_config)
            _per_job_wm = _qmeta_cur.get("watermark") if isinstance(_qmeta_cur, dict) else None
            _wm_requested = bool(_per_job_wm is True or (_per_job_wm is None and _wm_cfg.get("enabled")))
            if _wm_requested:
                if ctx._src_meta is None:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                cmd, ctx.watermark_note = await tc.asyncio.to_thread(apply_watermark_to_ffmpeg_cmd, cmd, _wm_cfg, ctx._src_meta)
                if ctx.watermark_note:
                    tc.LOGS.info(f"[watermark] Applied {ctx.watermark_note} to {ctx.dl}")
        except Exception as _wm_exc:
            tc.LOGS.warning(f"[watermark] Skipped due to error: {_wm_exc}")

        if _hs_chosen_sub is not None and _hs_chosen_sub.get("is_bitmap"):
            try:
                from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd

                cmd, ctx.hardsub_note = inject_hardsub_into_ffmpeg_cmd(
                    cmd,
                    bitmap_sub_rel_idx=int(_hs_chosen_sub["sub_rel_index"]),
                    video_stream_indices=_hs_vid_indices,
                    subtitle_stream_indices=_hs_sub_indices,
                )
                if ctx.hardsub_note:
                    tc.LOGS.info(f"[hardsub] Applied {ctx.hardsub_note} to {ctx.dl}")
            except Exception as _hs_bmp_exc:
                tc.LOGS.warning(f"[hardsub] Bitmap overlay skipped due to error: {_hs_bmp_exc}")

        # Optional P10 per-job EBU R128 2-pass audio loudness normalization (`-norm`)
        try:
            _norm_raw = _qmeta_cur.get("norm") if isinstance(_qmeta_cur, dict) else None
            if _norm_raw:
                from bot.utils.audio_utils import (
                    _detect_audio_cmd_state,
                    analyze_loudness,
                    apply_loudnorm_to_ffmpeg_cmd,
                    parse_norm_flag,
                    single_direct_audio_map,
                )
                from bot.workers.encoders.encode import _cmd_tokens

                _norm_cfg = parse_norm_flag(_norm_raw)
                if _norm_cfg:
                    _norm_tokens = _cmd_tokens(cmd)
                    _a_state = _detect_audio_cmd_state(_norm_tokens)
                    _can_norm = (
                        not _a_state["has_an"]
                        and "loudnorm=" not in _a_state["existing_filters"]
                        and (not _a_state["is_copy"] or bool(_norm_cfg.get("force_reencode_audio")))
                    )
                    if _can_norm:
                        from bot.utils.audio_utils import DEFAULT_TARGET_I

                        _ln_target_i = float(_norm_cfg.get("target_i") or DEFAULT_TARGET_I)
                        _ln_source = ctx._src_meta or {}
                        if not (_ln_source.get("audio_streams") or _ln_source.get("audio_tracks")) and any(
                            token == "-map" or token.startswith("-map=") for token in _norm_tokens
                        ):
                            try:
                                ctx._src_meta = await tc.probe_media_details(ctx.dl)
                                _ln_source = ctx._src_meta or {}
                            except Exception:
                                pass
                        _ln_audio_indices = [
                            int(s["index"])
                            for s in (_ln_source.get("audio_streams") or _ln_source.get("audio_tracks") or [])
                            if isinstance(s, dict) and s.get("index") is not None
                        ] or None
                        _ln_spec = single_direct_audio_map(_norm_tokens, _ln_audio_indices)
                        _ln_stats = await analyze_loudness(
                            ctx.dl, target_i=_ln_target_i,
                            **({"stream_spec": _ln_spec} if _ln_spec else {}),
                        )
                        if _ln_stats:
                            cmd, ctx.loudnorm_note = apply_loudnorm_to_ffmpeg_cmd(
                                cmd,
                                _ln_stats,
                                target_i=_ln_target_i,
                                force_reencode_audio=bool(_norm_cfg.get("force_reencode_audio")),
                                fallback_codec=str(_norm_cfg.get("codec") or "aac"),
                                fallback_bitrate=str(_norm_cfg.get("bitrate") or "192k"),
                                audio_stream_indices=_ln_audio_indices,
                            )
                            if ctx.loudnorm_note:
                                tc.LOGS.info(f"[loudnorm] Applied {ctx.loudnorm_note} to {ctx.dl}")
        except Exception as _ln_exc:
            tc.LOGS.warning(f"[loudnorm] Skipped due to error: {_ln_exc}")

        if (ctx.policies["audio_lang_filter"] and isinstance(cmd, list) and ctx.out in cmd
                and cmd.count("-i") == 1 and "-filter_complex" not in cmd):
            profile = await probe_media_profile(ctx.dl)
            if profile.get("audio_streams"):
                pos = cmd.index(ctx.out)
                cmd = video_intel.tracks(
                    cmd[:pos], profile, dict(ctx.policies, subtitle_hygiene=False),
                    tc.split_ext(ctx.out)[1],
                    preserve_implicit_subtitles=not (
                        uploaded or ctx.hardsub_note or ctx.policies["subtitle_hygiene"]
                    ),
                ) + cmd[pos:]
                ctx.decisions["audio_selected"] = True

        _is_ladder_job = bool((ctx._qmeta_job or {}).get("ladder"))
        if (
            not _is_ladder_job and not uploaded
            and not any(ctx.policies[k] for k in ("auto_deinterlace", "auto_edge_trim", "auto_rotation_fix", "smart_fps_cap", "sample_crf_tuner"))
            and tc._allow_smart_remux(ctx.target_size_note, ctx.watermark_note, ctx.autocrop_note, ctx.hdr_note, ctx.hardsub_note)
        ):
            try:
                if ctx._src_meta is None:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                cmd, ctx.smart_remuxed, ctx.smart_remux_note = tc.maybe_prepare_smart_remux(cmd, ctx._src_meta)
                if ctx.smart_remuxed:
                    tc.LOGS.info(f"[thing] SMART REMUX active for {ctx.dl}: {ctx.smart_remux_note}")
            except Exception as _sr_exc:
                tc.LOGS.warning(f"[thing] Smart remux preflight skipped: {_sr_exc}")

        if not ctx.smart_remuxed:
            try:
                from bot.utils.video_filters import apply_vfr_oom_guard

                if ctx._src_meta is None:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                cmd, ctx.vfr_guard_note = apply_vfr_oom_guard(cmd, ctx._src_meta)
            except Exception as _vfr_exc:
                tc.LOGS.debug(f"[vfr_guard] Skipped (non-fatal): {_vfr_exc}")

        if not ctx.smart_remuxed:
            try:
                from bot.utils.audio_utils import (
                    apply_smart_audio_policy,
                    normalize_smart_audio_policy,
                )

                _sa_raw = _qmeta_cur.get("smart_audio") if isinstance(_qmeta_cur, dict) else None
                _sa_pol = normalize_smart_audio_policy(
                    _sa_raw
                    if _sa_raw is not None
                    else getattr(tc._bot, "smart_audio_policy", getattr(tc.conf, "SMART_AUDIO_POLICY", "off"))
                )
                if _sa_pol != "off":
                    if ctx._src_meta is None:
                        ctx._src_meta = await tc.probe_media_details(ctx.dl)
                    cmd, ctx.smart_audio_note = apply_smart_audio_policy(
                        cmd,
                        ctx._src_meta,
                        policy=_sa_pol,
                        norm_active=bool(ctx.loudnorm_note),
                    )
                else:
                    _sa_mode = str(ctx.policies.get("smart_audio_mode", "off") or "off").strip().lower()
                    if _sa_mode != "off" and _sa_raw is None and not ctx.loudnorm_note:
                        from bot.workers.encoders.encode import apply_smart_audio_mode

                        if ctx._src_meta is None:
                            ctx._src_meta = await tc.probe_media_details(ctx.dl)
                        _aud_streams = (
                            (ctx._src_meta or {}).get("audio_streams")
                            or (ctx._src_meta or {}).get("audio_tracks")
                            or []
                        )
                        cmd, ctx.smart_audio_note = apply_smart_audio_mode(
                            cmd,
                            _aud_streams,
                            mode=_sa_mode,
                            explicit_audio_override=bool(_sa_raw is not None or ctx.loudnorm_note),
                        )
            except Exception as _sa_exc:
                tc.LOGS.debug(f"[smart_audio] Skipped (non-fatal): {_sa_exc}")

        try:
            from bot.utils.video_filters import (
                _replace_ffmpeg_output_path,
                ensure_compatible_output_container,
            )

            cmd, _guarded_out, ctx.container_guard_note = ensure_compatible_output_container(
                cmd, ctx.out, src_meta=ctx._src_meta
            )
            if _guarded_out and _guarded_out != ctx.out:
                _dis_out = tc._disambiguate_protected_out_path(
                    _guarded_out, queue_id=ctx.queue_id, upload_pipeline=upload_pipeline
                )
                if _dis_out != _guarded_out:
                    cmd = _replace_ffmpeg_output_path(cmd, _guarded_out, _dis_out)
                ctx.out = _dis_out
                ctx.file_name = tc.path_split(ctx.out)[1]
                tc.einfo.current = ctx.file_name
        except Exception as _cg_cnt_exc:
            tc.LOGS.debug(f"[container_guard] Skipped (non-fatal): {_cg_cnt_exc}")

        if not ctx.smart_remuxed and not (_target_sz and int(_target_sz) > 0):
            try:
                from bot.utils.target_size import (
                    evaluate_adaptive_crf,
                    normalize_adaptive_crf_mode,
                    replace_crf_in_command,
                )

                _acrf_raw = _qmeta_cur.get("adaptive_crf") if isinstance(_qmeta_cur, dict) else None
                _acrf_mode = normalize_adaptive_crf_mode(
                    _acrf_raw
                    if _acrf_raw is not None
                    else getattr(tc._bot, "adaptive_crf_mode", getattr(tc.conf, "ADAPTIVE_CRF_MODE", "off"))
                )
                if _acrf_mode != "off":
                    if ctx._src_meta is None:
                        ctx._src_meta = await tc.probe_media_details(ctx.dl)
                    _acrf_in_b = await tc.asyncio.to_thread(tc.size_of, ctx.dl) if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else int((ctx._ckpt or {}).get("dl_size") or 0)
                    _acrf_max_ratio = float(
                        getattr(tc._bot, "max_output_ratio", getattr(tc.conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98
                    )
                    _acrf_lop = getattr(
                        tc._bot, "larger_output_policy", getattr(tc.conf, "LARGER_OUTPUT_POLICY", "warn")
                    )
                    tc.LOGS.info("[preflight] Adaptive CRF analysis started")
                    _acrf_res = await evaluate_adaptive_crf(
                        ctx.dl,
                        cmd,
                        _acrf_in_b,
                        float(ctx.input_duration or 0.0),
                        "temp",
                        mode=_acrf_mode,
                        max_output_ratio=_acrf_max_ratio,
                        larger_output_policy=str(_acrf_lop),
                        meta=ctx._src_meta,
                        target_bytes=_target_sz,
                    )
                    if not _is_ladder_job and not uploaded and _acrf_res.get("action") == "skip_original" and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
                        _skip_encode = True
                        ctx.out = ctx.dl
                        ctx.file_name = tc.path_split(ctx.out)[1]
                        tc.einfo.current = ctx.file_name
                        ctx.kept_original_path = True
                        ctx.eet = ctx._set
                        ctx.etime = "0s (Pre-Check Skip)"
                        ctx.acrf_note = _acrf_res.get("note")
                        ctx.size_guard_note = ctx.acrf_note
                        try:
                            await tc.asyncio.to_thread(record_checkpoint,
                                ctx.queue_id,
                                "ENCODED",
                                pass_index=ctx._pass_idx,
                                dl_path=ctx.dl,
                                out_path=ctx.out,
                                template_hash=ctx._tpl_hash,
                                batch_select=tc.einfo.select,
                                source_name=ctx.name,
                            )
                        except Exception:
                            pass
                    elif _acrf_res.get("action") == "nudge" and _acrf_res.get("new_crf") is not None:
                        cmd = replace_crf_in_command(cmd, _acrf_res["new_crf"])
                        ctx.nani = replace_crf_in_command(ctx.nani, _acrf_res["new_crf"])
                        ctx.acrf_note = _acrf_res.get("note")
            except Exception as _acrf_exc:
                tc.LOGS.debug(f"[acrf] Pre-check skipped (non-fatal): {_acrf_exc}")

        if not _skip_encode:
            await tc._wait_if_paused_for_encode(ctx.msg_p or ctx.op)

            cmd = await _finalize_media_policy(ctx, cmd, uploaded, _is_ladder_job)
            if uploaded and _qmeta_cur.get("subtitle_mode") != "hardsub":
                from bot.utils.web_subs import inject

                cmd, _ = await tc.asyncio.to_thread(inject, cmd, _qmeta_cur, ctx._src_meta)
            if isinstance(cmd, list):
                low_cmd = [str(x).strip().lower() for x in cmd]
                ctx.decisions["strip_audio"] = "-an" in low_cmd
                if not ctx.decisions.get("trim") and any(x in low_cmd for x in ("-ss", "-t", "-to")):
                    from bot.utils.media_profile import _parse_duration_any

                    in_ss = 0.0
                    out_ss = 0.0
                    out_t = 0.0
                    out_to = 0.0
                    saw_to = False
                    seen_input = False
                    for idx_c, tok_c in enumerate(low_cmd):
                        if tok_c == "-i" and idx_c + 1 < len(cmd):
                            seen_input = True
                        elif tok_c == "-ss" and idx_c + 1 < len(cmd):
                            val = _parse_duration_any(cmd[idx_c + 1])
                            if seen_input:
                                out_ss = val
                            else:
                                in_ss = val
                        elif tok_c == "-t" and idx_c + 1 < len(cmd) and seen_input:
                            out_t = _parse_duration_any(cmd[idx_c + 1])
                        elif tok_c == "-to" and idx_c + 1 < len(cmd) and seen_input:
                            saw_to = True
                            out_to = _parse_duration_any(cmd[idx_c + 1])
                    offset = in_ss + out_ss
                    ctx.decisions["source_offset"] = offset
                    ctx.input_duration = max(0, ctx.input_duration - offset)
                    clipped = out_t
                    if saw_to:
                        clipped = max(0, out_to - out_ss)
                    if clipped:
                        ctx.input_duration = min(ctx.input_duration, clipped) if ctx.input_duration else clipped
            ctx.decisions["expected_duration"] = ctx.input_duration
            from bot.utils.audio_utils import output_needs_audio

            # Only override the sanity gate's source check with a known stream map.
            profile = ctx._src_meta or await probe_media_profile(ctx.dl)
            if profile and (profile.get("streams") or profile.get("audio_streams")):
                ctx.decisions["need_audio"] = output_needs_audio(cmd, profile)
                from bot.utils.media_timing import expected_picture_duration

                picture = expected_picture_duration(
                    profile, cmd, ctx.decisions.get("source_offset", 0), ctx.input_duration
                )
                if picture is not None:
                    ctx.decisions["picture_duration"] = picture
            if isinstance(tc._bot.queue_meta.get(ctx.queue_id), dict):
                await tc.update_metadata(ctx.queue_id, **{k: ctx.decisions[k] for k in ("category", "bypass_reason", "crf") if k in ctx.decisions})
            if isinstance(ctx._qmeta_job, dict) and ctx._qmeta_job.get("retry_crf") is not None:
                from bot.utils.target_size import replace_crf_in_command
                cmd = replace_crf_in_command(cmd, ctx._qmeta_job["retry_crf"])

            if isinstance(ctx._qmeta_job, dict) and ctx._qmeta_job.get("ladder"):
                from bot.workers.auto.transcode_ladder import ladder_delivery_status, run_ladder_job

                if ctx._src_meta is None:
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                _lad_src = ctx._src_meta or {}
                _lad_src_h = int(_lad_src.get("height") or 0)
                _lad_video_indices = [
                    stream["index"]
                    for stream in (_lad_src.get("video_streams") or [])
                    if isinstance(stream, dict) and type(stream.get("index")) is int
                ] or None
                _lad_ckpt = ctx._ckpt or {}
                if _lad_ckpt.get("template_hash") != ctx._tpl_hash:
                    _lad_ckpt = {}
                _lad_chat = tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id)

                async def _lad_caption_for_rung(rung_out, _rung_h):
                    nonlocal _lad_pm
                    cap_s, _, cap_tmpl, _ = await tc._build_effective_job_caption(
                        name=ctx.name,
                        fname=tc.path_split(rung_out)[1],
                        out=rung_out,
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
                        input_bytes=await tc.asyncio.to_thread(tc.size_of, ctx.dl) if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else 0,
                        output_bytes=await tc.asyncio.to_thread(tc.size_of, rung_out) if (rung_out and await tc.asyncio.to_thread(tc.file_exists, rung_out)) else 0,
                        encode_seconds=max(0.0, tc.time.time() - ctx._set),
                        preset_name=ctx._job_preset_name,
                        nani=ctx.nani,
                        smart_remuxed=False,
                        decisions=ctx.decisions,
                        return_out_profile=True,
                    )
                    if cap_tmpl:
                        from bot.utils.caption_template import template_uses_html

                        _lad_pm = "html" if template_uses_html(cap_tmpl) else "disabled"
                    else:
                        _lad_pm = None
                    return cap_s, _lad_pm

                _lad_pm = None
                _lad_base_cap = ""

                async def _lad_encode(rung_cmd, rung_out, rung_h):
                    r_enc, *_ = await tc.execute_encode_with_fallback(
                        cmd=rung_cmd,
                        dl=ctx.dl,
                        out=rung_out,
                        enc_id=ctx._id,
                        sender=ctx.sender,
                        sender_id=ctx.sender_id,
                        msg_t=ctx.msg_t,
                        op=ctx.op,
                        input_duration=ctx.input_duration,
                        stime=tc.time.time(),
                        **({"content_category": "nsfw"} if ctx.decisions.get("category") == "nsfw" else {}),
                    )
                    if getattr(tc._bot, "shutting_down", False):
                        return "shutdown"
                    if r_enc.is_cancelled:
                        return "cancelled"
                    if r_enc.process and r_enc.process.returncode == 0 and await tc.asyncio.to_thread(tc.file_exists, rung_out):
                        val_ok, val_err = await tc.validate_output_file(
                            rung_out, input_duration=ctx.input_duration,
                            **_picture_validation(ctx)
                        )
                        if not val_ok:
                            tc.LOGS.warning(f"[ladder] Rung {rung_h}p output validation failed: {val_err}")
                            return "failed"
                        return "ok"
                    return "failed"

                async def _lad_deliver(rung_out, rung_cap, rung_h):
                    up_kw = {}
                    if ctx.decisions.get("category") == "nsfw":
                        up_kw["content_category"] = "nsfw"
                    if ctx._job_spoiler:
                        up_kw["has_spoiler"] = True
                    if _lad_pm is not None:
                        up_kw["caption_parse_mode"] = _lad_pm
                    st = await tc.upload_to_all(
                        filepath=rung_out,
                        chat_id=_lad_chat,
                        reply_msg=ctx.msg_p,
                        thumb=tc.thumb2,
                        caption=rung_cap,
                        message=ctx.message,
                        sender_id=ctx.sender_id,
                        _id=ctx._id,
                        title=f"[{rung_h}p] {ctx.name}",
                        **up_kw,
                    )
                    if getattr(tc._bot, "shutting_down", False):
                        return "shutdown"
                    status = ladder_delivery_status(st)
                    if status != "ok":
                        await tc.cleanup_split_upload_state(ctx._id, rung_out, _lad_chat)
                    return status

                def _lad_checkpoint(done_list, _rung_idx, rung_bytes):
                    try:
                        record_checkpoint(
                            ctx.queue_id,
                            "DOWNLOADED",
                            pass_index=ctx._pass_idx,
                            dl_path=ctx.dl,
                            template_hash=ctx._tpl_hash,
                            batch_select=tc.einfo.select,
                            source_name=ctx.name,
                            extra={"ladder_completed": list(done_list), "ladder_rung_bytes": rung_bytes},
                        )
                    except Exception:
                        pass

                lad_res = await run_ladder_job(
                    dl_path=ctx.dl,
                    requested_rungs=list(ctx._qmeta_job["ladder"]),
                    src_height=_lad_src_h,
                    base_cmd=cmd,
                    base_out=ctx.out,
                    base_caption=_lad_base_cap,
                    encode_fn=_lad_encode,
                    deliver_fn=_lad_deliver,
                    checkpoint_fn=_lad_checkpoint,
                    completed_rungs=_lad_ckpt.get("ladder_completed"),
                    completed_rung_bytes=_lad_ckpt.get("ladder_rung_bytes"),
                    video_stream_indices=_lad_video_indices,
                    caption_fn=_lad_caption_for_rung,
                )
                # Preserve shutdown checkpoints and the retry policy for incomplete deliveries.
                lad_status = lad_res.get("delivery_status") or lad_res.get("status")
                if lad_status == "shutdown":
                    ctx.keep_cached_download = True
                    ctx.keep_journal_ckpt = True
                    ctx.keep_job_map = True
                    return
                if lad_status == "upload_retryable":
                    if await tc.schedule_retry(ctx.queue_id, f"Ladder rung {lad_res.get('failed_rung')}p upload retryable", scope="job"):
                        ctx.keep_cached_download = True
                        ctx.keep_journal_ckpt = True
                        ctx.keep_job_map = True
                        return
                if lad_status == "cancelled":
                    if ctx.msg_p:
                        await tc.edit_message(ctx.msg_p, f"`Ladder job {ctx.name} was cancelled.`", buttons=[], force=True, min_interval=0.0)
                elif lad_res.get("all_done"):
                    from bot.utils.webhook_utils import emit
                    from bot.utils.quarantine_utils import record_success
                    emit("encode_completed", name=ctx.name, ladder=lad_res["effective_rungs"])
                    try:
                        await record_success(ctx.queue_id)
                    except Exception:
                        pass
                    _lad_out_b = lad_res.get("total_output_bytes")
                    if _lad_out_b is not None:
                        try:
                            _lad_in_b = int(lad_res.get("input_bytes") or 0)
                            if _lad_in_b <= 0 and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
                                _lad_in_b = int(await tc.asyncio.to_thread(tc.size_of, ctx.dl))
                            _lad_dur = max(0.0, tc.time.time() - float(getattr(ctx, "st", tc.time.time()) or tc.time.time()))
                            await tc.record_encode_history(
                                name=ctx.name,
                                input_bytes=_lad_in_b,
                                output_bytes=_lad_out_b,
                                elapsed_s=_lad_dur,
                                codec="ladder",
                                preset=f"ladder:{len(lad_res['effective_rungs'])}",
                                height=max(lad_res["effective_rungs"]) if lad_res.get("effective_rungs") else 0,
                            )
                        except Exception:
                            pass
                    else:
                        tc.LOGS.info("[ladder] Skipping history entry with unknown completed rung sizes")
                    tc._record_quiet_job_outcome(ok=True)
                    rungs_done_lbl = ", ".join(f"{h}p" for h in lad_res["effective_rungs"])
                    if ctx.msg_p:
                        await tc.edit_message(
                            ctx.msg_p,
                            f"<b>✅ Ladder Complete</b> (<code>{tc.html_escape(rungs_done_lbl)}</code>)\n<code>{tc.html_escape(ctx.name)}</code>",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            parse_mode="html",
                        )
                else:
                    _fr = lad_res.get("failed_rung")
                    await tc.record_failure(
                        ctx.queue_id,
                        ctx.name,
                        f"Ladder rung {_fr}p failed ({lad_res.get('status')})",
                        job_val=ctx.job_val,
                        timeline_job_id=ctx._id,
                        err_type="ENCODE_ERR",
                    )
                    tc._record_quiet_job_outcome(ok=False)
                await tc.retire_job(ctx)
                return

            exe_prefix = cmd[0] if isinstance(cmd, list) and cmd else str(ffmpeg_tmpl).split(maxsplit=1)[0]
            _ram_stats = {
                "peak_cgroup_mb": 0.0,
                "peak_anon_mb": 0.0,
                "peak_ffmpeg_rss_mb": 0.0,
                "oom_events_delta": 0,
            }
            _stop_ram_sample = tc.asyncio.Event()

            async def _sample_encode_ram() -> None:
                from bot.utils.memory_forensics import record_blackbox_sample
                from bot.utils.telemetry import (
                    _read_proc_smaps_rollup,
                    read_container_memory,
                )

                base_oom: int | None = None

                def _tick(stages, lag_ms) -> None:
                    nonlocal base_oom
                    mem = read_container_memory()
                    used_mb = round(float(mem.get("used_bytes", 0) or 0) / 1048576.0, 1)
                    stat = mem.get("stat") if isinstance(mem.get("stat"), dict) else {}
                    anon_mb = round(float(stat.get("anon", 0) or 0) / 1048576.0, 1)
                    ev = mem.get("events") if isinstance(mem.get("events"), dict) else {}
                    oom_total = int(ev.get("oom", 0) or 0) + int(ev.get("oom_kill", 0) or 0)
                    if base_oom is None:
                        base_oom = oom_total
                    _ram_stats["peak_cgroup_mb"] = max(_ram_stats["peak_cgroup_mb"], used_mb)
                    _ram_stats["peak_anon_mb"] = max(_ram_stats["peak_anon_mb"], anon_mb)
                    _ram_stats["oom_events_delta"] = max(
                        _ram_stats["oom_events_delta"],
                        max(0, oom_total - base_oom),
                    )
                    try:
                        from bot.workers.encoders.encode import get_all_active_encoders

                        ff_rss = 0
                        for enc in get_all_active_encoders():
                            proc = getattr(enc, "process", None)
                            pid = getattr(proc, "pid", None)
                            if isinstance(pid, int) and pid > 0:
                                ff_rss += int(_read_proc_smaps_rollup(pid).get("Rss", 0))
                        ff_mb = round(ff_rss / 1048576.0, 1)
                        _ram_stats["peak_ffmpeg_rss_mb"] = max(_ram_stats["peak_ffmpeg_rss_mb"], ff_mb)
                    except Exception:
                        pass
                    record_blackbox_sample(mem, active_stages=stages, loop_lag_ms=lag_ms)

                from bot.workers.auto.pipeline import upload_pipeline
                from bot.workers.downloaders.dl_helpers import prefetch_manager

                loop = tc.asyncio.get_running_loop()
                expected_wake = None
                while not _stop_ram_sample.is_set():
                    lag_ms = None if expected_wake is None else max(0.0, (loop.time() - expected_wake) * 1000)
                    stages = ("encode",)
                    if prefetch_manager.in_flight:
                        stages += ("prefetch",)
                    if upload_pipeline.active_context is not None:
                        stages += ("upload",)
                    try:
                        await tc.asyncio.to_thread(_tick, stages, lag_ms)
                    except Exception:
                        pass
                    try:
                        expected_wake = loop.time() + 2.0
                        await tc.asyncio.wait_for(_stop_ram_sample.wait(), timeout=2.0)
                    except TimeoutError:
                        continue

            _ram_task = tc.asyncio.create_task(_sample_encode_ram())
            try:
                ctx.encode, stdout, stderr, cmd, ctx.hw_fallback_used = await tc.execute_encode_with_fallback(
                    cmd=cmd,
                    dl=ctx.dl,
                    out=ctx.out,
                    enc_id=ctx._id,
                    sender=ctx.sender,
                    sender_id=ctx.sender_id,
                    msg_t=ctx.msg_t,
                    op=ctx.op,
                    input_duration=ctx.input_duration,
                    stime=ctx._set,
                    **({"content_category": "nsfw"} if ctx.decisions.get("category") == "nsfw" else {}),
                )
            finally:
                _stop_ram_sample.set()
                try:
                    await _ram_task
                except (tc.asyncio.CancelledError, Exception):
                    _ram_task.cancel()
                    await tc.asyncio.gather(_ram_task, return_exceptions=True)
                if isinstance(ctx.decisions, dict):
                    ctx.decisions.update(_ram_stats)
            from bot.utils.target_size import _extract_numeric_crf

            if getattr(ctx.encode, "oom_codec_changed", False) is True:
                ctx.decisions["oom_codec_fallback"] = "libsvtav1 to libx265"
                ctx.nani = cmd
            rate = _extract_numeric_crf(cmd)
            if rate:
                ctx.decisions["crf"] = rate[1]
                await tc.update_metadata(ctx.queue_id, crf=rate[1], retry_codec=tc._extract_target_codec(cmd))
            exe_prefix = cmd[0] if isinstance(cmd, list) and cmd else exe_prefix
            if getattr(tc._bot, "shutting_down", False):
                tc.LOGS.info(
                    f"[thing] Shutdown in progress after encode; preserving job {ctx.queue_id}, source, and checkpoint."
                )
                if ctx.encode.process and ctx.encode.process.returncode == 0 and ctx.out and await tc.asyncio.to_thread(tc.file_exists, ctx.out):
                    _sd_valid, _ = await tc.validate_output_file(ctx.out, ctx.dl, ctx.input_duration, **_picture_validation(ctx))
                    if _sd_valid:
                        try:
                            await tc.asyncio.to_thread(record_checkpoint,
                                ctx.queue_id,
                                "ENCODED",
                                pass_index=ctx._pass_idx,
                                dl_path=ctx.dl,
                                out_path=ctx.out,
                                template_hash=ctx._tpl_hash,
                                batch_select=tc.einfo.select,
                                source_name=ctx.name,
                                extra={"decisions": ctx.decisions},
                            )
                        except Exception:
                            pass
                    else:
                        await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                else:
                    await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                ctx.keep_cached_download = True
                ctx.keep_journal_ckpt = True
                ctx.keep_job_map = True
                return
            if ctx.msg_t or ctx.op:
                await tc.report_encode_status(
                    ctx.encode.process,
                    ctx._id,
                    stderr,
                    ctx.msg_t,
                    ctx.sender_id,
                    ctx.out,
                    log_msg=ctx.op,
                    stdout=stdout,
                    exe_prefix=exe_prefix,
                )
            if ctx.encode.process.returncode != 0:
                # Classify the FFmpeg error for diagnostics
                stderr_text = ctx.encode.get_stderr_text() if hasattr(ctx.encode, 'get_stderr_text') else stderr.decode('utf-8', errors='replace')
                _stall_act = getattr(ctx.encode, "_stall_action", None)
                err_type, err_detail = tc._classify_stderr(
                    stderr_text,
                    returncode=ctx.encode.process.returncode,
                    is_cancelled=(getattr(ctx.encode, "is_cancelled", False) is True),
                    killed_by_watchdog=(getattr(ctx.encode, "_killed_by_watchdog", False) is True),
                    stall_action=_stall_act if isinstance(_stall_act, str) else None,
                    shutting_down=bool(getattr(tc._bot, "shutting_down", False)),
                )
                from bot.utils.ffmpeg_errors import diagnose
                if err_type not in ("CANCELLED", "SHUTDOWN", "STALL"):
                    err_detail = diagnose(stderr_text, ctx.encode.process.returncode) or err_detail
                elif err_type == "STALL":
                    err_detail = diagnose("stall", None)
                tc.LOGS.error(
                    f"[thing] ENCODE FAILED | rc={ctx.encode.process.returncode} | "
                    f"type={err_type} | detail={err_detail} | "
                    f"input={ctx.dl} | output={ctx.out} | cmd_prefix={exe_prefix}"
                )
                await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                if not ctx.encode.is_cancelled:
                    await tc.record_failure(
                        ctx.queue_id,
                        ctx.name,
                        err_detail or f"FFmpeg exited with code {ctx.encode.process.returncode}",
                        job_val=ctx.job_val,
                        timeline_job_id=ctx._id,
                        err_type=err_type or "ENCODE",
                        notices=(ctx.msg_t, ctx.op),
                    )
                    tc._record_quiet_job_outcome(
                        ok=False,
                        auto_healed=bool(getattr(ctx.encode, "_oom_fallback_used", False)),
                        chat_id=ctx.chat_id,
                    )
                await tc.retire_job(ctx)
                tc.e_cancel().pop(ctx._id) if tc.e_cancel().get(ctx._id) else None
                return
            ctx.eet = tc.time.time()
            ctx.etime = tc.tf(ctx.eet - ctx._set)

            # Validate output file before proceeding to mux/upload
            out_valid, out_err = await tc.validate_output_file(ctx.out, ctx.dl, ctx.input_duration, **_picture_validation(ctx))
            if not out_valid:
                tc.LOGS.error(f"[thing] Output validation failed: {out_err}")
                stderr_summary = ctx.encode.get_stderr_text()[-500:] if hasattr(ctx.encode, 'get_stderr_text') else ''
                if stderr_summary:
                    tc.LOGS.error(f"[thing] FFmpeg stderr tail: {stderr_summary}")
                try:
                    if ctx.op:
                        await tc.edit_message(
                            ctx.op,
                            f"`Output validation failed: {out_err}`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    if ctx.msg_p:
                        await tc.edit_message(
                            ctx.msg_p,
                            f"`Output validation failed: {out_err}`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                except Exception:
                    pass
                await tc.record_failure(
                    ctx.queue_id,
                    ctx.name,
                    out_err or "Output validation failed",
                    job_val=ctx.job_val,
                    timeline_job_id=ctx._id,
                    err_type="OUTPUT_INVALID",
                )
                tc._record_quiet_job_outcome(ok=False)
                await tc.retire_job(ctx)
                if (
                    ctx.out
                    and not ctx.kept_original_path
                    and (not ctx.dl or tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl))
                ):
                    await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                return

            if (ctx.policies["auto_quality_check"] or ctx.policies.get("quality_guard_enabled")) and not ctx.smart_remuxed:
                async def retry_quality(args, candidate):
                    await tc.asyncio.to_thread(record_checkpoint, ctx.queue_id, "ENCODED", pass_index=ctx._pass_idx, out_path=ctx.out,
                                      dl_path=ctx.dl, template_hash=ctx._tpl_hash, batch_select=tc.einfo.select,
                                      source_name=ctx.name, extra={"decisions": ctx.decisions})
                    retried, *_ = await tc.execute_encode_with_fallback(
                        cmd=args, dl=ctx.dl, out=candidate, enc_id=ctx._id, sender=ctx.sender,
                        sender_id=ctx.sender_id, msg_t=ctx.msg_t, op=ctx.op,
                        input_duration=ctx.input_duration, stime=tc.time.time(),
                        **({"content_category": "nsfw"} if ctx.decisions.get("category") == "nsfw" else {}),
                    )
                    if tc._bot.shutting_down:
                        raise tc.asyncio.CancelledError
                    if retried.is_cancelled:
                        ctx.decisions["retry_cancelled"] = True
                        return
                    if retried.process is None or retried.process.returncode:
                        raise RuntimeError("Quality retry failed")
                try:
                    if ctx.autocrop_note:
                        ctx.decisions["autocrop_filter"] = ctx.autocrop_note
                    if ctx.hdr_note:
                        ctx.decisions["hdr_tonemap"] = ctx.hdr_note
                    if "need_audio" not in ctx.decisions:
                        ctx.decisions["need_audio"] = output_needs_audio(cmd, await probe_media_profile(ctx.dl))
                    if ctx.policies["auto_quality_check"]:
                        await quality_utils.measure_and_retry(ctx.dl, ctx.out, ctx.input_duration, ctx.decisions, ctx.policies, cmd, retry_quality)
                    if (
                        ctx.policies.get("quality_guard_enabled")
                        and not ctx.decisions.get("retry_cancelled")
                        and not ctx.decisions.get("quality_retry")
                    ):
                        await quality_utils.min_ssim_guard(
                            ctx.dl,
                            ctx.out,
                            ctx.input_duration,
                            ctx.decisions,
                            ctx.policies,
                            cmd,
                            retry_quality,
                            remuxed=bool(ctx.smart_remuxed),
                            cancelled=bool(getattr(ctx.encode, "is_cancelled", False)),
                        )
                    if ctx.decisions.pop("retry_cancelled", False):
                        await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                        await tc.retire_job(ctx)
                        return
                    if ctx.decisions.get("quality_retry"):
                        ctx.eet = tc.time.time()
                        ctx.etime = tc.tf(ctx.eet - ctx._set)
                except Exception as quality_err:  # noqa: BLE001 - isolate optional analysis from primary upload
                    tc.LOGS.exception("Optional quality analysis skipped: %s", quality_err)

            try:
                await tc.asyncio.to_thread(record_checkpoint,
                    ctx.queue_id,
                    "ENCODED",
                    pass_index=ctx._pass_idx,
                    dl_path=ctx.dl,
                    out_path=ctx.out,
                    extra={"decisions": ctx.decisions},
                    template_hash=ctx._tpl_hash,
                    batch_select=tc.einfo.select,
                    source_name=ctx.name,
                )
            except Exception:
                pass

    _POST_MUX_STAGES = ("MUXED", "UPLOADED_TG", "UPLOADED_TURBO")
    _raw_mux_args = ""
    if not _skip_encode and await tc.asyncio.to_thread(tc.file_exists, tc.mux_file) and ctx.resume.stage not in _POST_MUX_STAGES:
        try:
            _raw_mux_args = await tc.asyncio.to_thread(_read_mux_args)
        except OSError:
            _raw_mux_args = ""
    if _raw_mux_args and ctx.resume.stage not in _POST_MUX_STAGES:
        await tc.asyncio.sleep(1)
    await tc._wait_if_paused_for_encode(ctx.msg_p or ctx.op)

    ctx.mux_args = None
    if _raw_mux_args and ctx.resume.stage not in _POST_MUX_STAGES:
        ctx.mux_args = _raw_mux_args
        ctx.o_out = ctx.out
        o_fold, o_fname = tc.path_split(ctx.out)
        o_ext = tc.split_ext(o_fname)[-1]
        _mux_parse_name = tc._resolve_effective_parse_name(ctx.name, ctx.nani, direct_override=ctx.n)
        ctx.file_name, metadata_name = await tc.parse(
            _mux_parse_name,
            o_fname,
            o_ext,
            anilist=ctx.ani,
            v=ctx.v,
            folder=o_fold,
            _filter=ctx.f,
            direct=ctx.n,
            p_file=ctx.param_file,
            **ctx._parse_extra,
        )
        ctx.out = await tc.asyncio.to_thread(tc.safe_join_under, _dir, ctx.file_name)
        _safe_mux_out = tc._disambiguate_protected_out_path(
            ctx.out, queue_id=ctx.queue_id, upload_pipeline=upload_pipeline
        )
        if _safe_mux_out != ctx.out:
            ctx.out = _safe_mux_out
            ctx.file_name = tc.path_split(ctx.out)[1]
            tc.einfo.current = ctx.file_name
        smt = tc.time.time()
        mux_tmpl, _mux_ep, _mux_meta = await tc.another(
            ctx.mux_args, ctx.title, ctx.epi, ctx.sn, metadata_name, ctx.o_out, keep_placeholders=True
        )
        ffmpeg_mux = 'ffmpeg -i {} ' f"{mux_tmpl} -codec copy" ' {} -y'
        ctx._out = tc.split_ext(ctx.out)[0] + " [Muxing]" + tc.split_ext(ctx.out)[1]
        if upload_pipeline.is_active:
            await upload_pipeline.wait_if_path_conflicts(ctx.out, ctx._out)
        cmd = tc._build_ffmpeg_exec(ffmpeg_mux, ctx.o_out, ctx._out, ep_info=_mux_ep, metadata=_mux_meta)
        if isinstance(cmd, list) and "-an" in cmd:
            ctx.decisions["strip_audio"] = True
            ctx.decisions["need_audio"] = False
        ctx.encode = tc.encoder(
            ctx._id,
            sender=ctx.sender,
            event=ctx.msg_t,
            log=ctx.op,
            sjob=True,
            duration=ctx.input_duration,
            operation="Muxing",
            client=tc.pyro,
        )
        ctx.encode.content_category = (ctx.decisions or {}).get("category")
        await ctx.encode.start(cmd)
        try:
            await ctx.encode.callback(ctx.o_out, ctx._out, ctx.msg_t, ctx.sender_id, stime=smt, text="Muxing…")
        except Exception as _mux_cb_err:
            tc.LOGS.debug(f"[thing] Muxing callback UI error (non-fatal): {_mux_cb_err}")
        stderr = (await ctx.encode.await_completion())[1]
        if getattr(tc._bot, "shutting_down", False):
            tc.LOGS.info(
                f"[thing] Shutdown in progress during mux; preserving job {ctx.queue_id}, encoded output, and checkpoint."
            )
            await tc.asyncio.to_thread(tc.s_remove, ctx._out)
            ctx.keep_cached_download = True
            ctx.keep_journal_ckpt = True
            ctx.keep_job_map = True
            return
        if ctx.msg_t or ctx.op:
            await tc.report_encode_status(
                ctx.encode.process,
                ctx._id,
                stderr,
                ctx.msg_t,
                ctx.sender_id,
                ctx.out,
                _is="Muxing",
                log_msg=ctx.op,
            )
        if ctx.encode.process.returncode != 0:
            mux_stderr_text = ctx.encode.get_stderr_text() if hasattr(ctx.encode, 'get_stderr_text') else stderr.decode('utf-8', errors='replace')
            _mux_stall_act = getattr(ctx.encode, "_stall_action", None)
            mux_err_type, mux_err_detail = tc._classify_stderr(
                mux_stderr_text,
                returncode=ctx.encode.process.returncode,
                is_cancelled=(getattr(ctx.encode, "is_cancelled", False) is True),
                killed_by_watchdog=(getattr(ctx.encode, "_killed_by_watchdog", False) is True),
                stall_action=_mux_stall_act if isinstance(_mux_stall_act, str) else None,
                shutting_down=bool(getattr(tc._bot, "shutting_down", False)),
            )
            from bot.utils.ffmpeg_errors import diagnose

            if mux_err_type not in ("CANCELLED", "SHUTDOWN", "STALL"):
                mux_err_detail = diagnose(mux_stderr_text, ctx.encode.process.returncode) or mux_err_detail
            tc.LOGS.error(
                f"[thing] MUX FAILED | rc={ctx.encode.process.returncode} | "
                f"type={mux_err_type} | detail={mux_err_detail} | "
                f"input={ctx.o_out} | output={ctx._out}"
            )
            await tc.asyncio.to_thread(tc.s_remove, ctx.o_out, ctx.out, ctx._out)
            if not ctx.encode.is_cancelled:
                await tc.record_failure(
                    ctx.queue_id,
                    ctx.name,
                    mux_err_detail or f"FFmpeg mux exited with code {ctx.encode.process.returncode}",
                    job_val=ctx.job_val,
                    timeline_job_id=ctx._id,
                    err_type=mux_err_type or "MUX_ERROR",
                )
                tc._record_quiet_job_outcome(ok=False)
            await tc.retire_job(ctx)
            tc.e_cancel().pop(ctx._id) if tc.e_cancel().get(ctx._id) else None
            return
        await tc.asyncio.to_thread(tc.s_remove, ctx.o_out)

        def _move_or_copy(src_p: str, dst_p: str) -> None:
            try:
                tc.os.replace(src_p, dst_p)
            except OSError:
                tc.copy_file(src_p, dst_p)
                tc.s_remove(src_p)

        await tc.sync_to_async(_move_or_copy, ctx._out, ctx.out)
        emt = tc.time.time()
        ctx.mtime = tc.tf(emt - smt)

    # Validate muxed outputs, then enforce the upload contract on both delivery paths.
    if ctx.mux_args is not None:
        final_valid, final_err = await tc.validate_output_file(ctx.out, ctx.dl, ctx.input_duration, **_picture_validation(ctx))
    elif _picture_validation(ctx):
        final_valid, final_err = await tc.validate_output_file(
            ctx.out, ctx.dl, ctx.input_duration, **_picture_validation(ctx)
        )
    else:
        final_valid, final_err = True, None
    if final_valid and ctx.policies["post_encode_sanity_gate"]:
        # Legacy checkpoints predate the output contract. Treat their file
        # as a new upload input, just like an intentional passthrough.
        if ctx.kept_original_path or (ctx.resume.stage in ctx.post_encode_stages and not (ctx._ckpt or {}).get("decisions")):
            try:
                await tc.validate_input_file(ctx.out, upload_contract=(ctx.dl, ctx.input_duration, ctx.decisions))
            except ValueError as error:
                final_valid, final_err = False, str(error)
        else:
            final_valid, final_err = await tc.validate_output_file(ctx.out, ctx.dl, ctx.input_duration, contract=ctx.decisions)
    if not final_valid:
        tc.LOGS.error(f"[thing] FINAL OUTPUT VALIDATION FAILED: {final_err}")
        try:
            if ctx.op:
                await tc.edit_message(
                    ctx.op,
                    f"`Final output validation failed: {final_err}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                )
            if ctx.msg_p:
                await tc.edit_message(
                    ctx.msg_p,
                    f"`Final output validation failed: {final_err}`",
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                )
        except Exception:
            pass
        await tc.record_failure(
            ctx.queue_id,
            ctx.name,
            final_err or "Output validation failed",
            job_val=ctx.job_val,
            timeline_job_id=ctx._id,
            err_type="OUTPUT_INVALID",
        )
        tc._record_quiet_job_outcome(ok=False)
        await tc.retire_job(ctx)
        if (
            ctx.out
            and not ctx.kept_original_path
            and (not ctx.dl or tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl))
        ):
            await tc.asyncio.to_thread(tc.s_remove, ctx.out)
        return

    if ctx.mux_args is not None:
        try:
            await tc.asyncio.to_thread(record_checkpoint,
                ctx.queue_id,
                "MUXED",
                pass_index=ctx._pass_idx,
                dl_path=ctx.dl,
                out_path=ctx.out,
                extra={"decisions": ctx.decisions},
                template_hash=ctx._tpl_hash,
                batch_select=tc.einfo.select,
                source_name=ctx.name,
            )
        except Exception:
            pass

    if getattr(tc._bot, "bloat_guard", getattr(tc.conf, "BLOAT_GUARD", False)) and not (
        ctx.kept_original_path and ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl)
    ):
        _in_b = await tc.asyncio.to_thread(tc.size_of, ctx.dl) if await tc.asyncio.to_thread(tc.file_exists, ctx.dl) else 0
        _out_b = await tc.asyncio.to_thread(tc.size_of, ctx.out) if await tc.asyncio.to_thread(tc.file_exists, ctx.out) else 0
        _max_ratio = float(
            getattr(tc._bot, "max_output_ratio", getattr(tc.conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98
        )
        _bloated, _out_ratio = tc.evaluate_output_bloat(_in_b, _out_b, _max_ratio)
        if _bloated:
            _bloat_reason = (
                f"Output ({tc.hbs(_out_b)}) >= {_max_ratio:.2f}x input ({tc.hbs(_in_b)}, actual {_out_ratio:.2f}x)"
            )
            tc.LOGS.warning(f"[thing] BLOAT_GUARD triggered for {ctx.name}: {_bloat_reason}")
            _bloat_html = (
                f"<b>🛡️ Size-Bloat Guard Triggered</b>\n"
                f"<code>{tc.html_escape(ctx.name)}</code>\n"
                f"• <code>{tc.html_escape(_bloat_reason)}</code>\n"
                f"<i>Upload skipped. Adjust CRF/preset or disable via <code>/parse bloat_guard off</code>.</i>"
            )
            from bot.workers.handlers.e_callbacks import retry_buttons

            if "crf" in ctx.decisions:
                await tc.update_metadata(ctx.queue_id, crf=ctx.decisions["crf"])
            failure = await tc.record_failure(
                ctx.queue_id,
                ctx.name,
                _bloat_reason,
                job_val=ctx.job_val,
                timeline_job_id=ctx._id,
                err_type="BLOAT_GUARD",
            )
            if failure and not (ctx.op or ctx.msg_p):
                from bot.workers.handlers.e_callbacks import retry_notice
                await retry_notice(failure)
            for _t_msg in (ctx.op, ctx.msg_p):
                if _t_msg:
                    try:
                        await tc.edit_message(
                            _t_msg,
                            _bloat_html,
                            buttons=retry_buttons(failure, _t_msg) if failure else [],
                            force=True,
                            min_interval=0.0,
                            priority=tc.tg_gate.PRIORITY_P1_IMPORTANT,
                            parse_mode="html",
                        )
                    except Exception:
                        pass
            if not ctx.kept_original_path and not (ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl)):
                await tc.asyncio.to_thread(tc.s_remove, ctx.out)
            tc._record_quiet_job_outcome(ok=False)
            await tc.retire_job(ctx, force=False)
            if tc.ejob.pending():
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
                        _dl_ok = bool(ctx.keep_cached_download and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl))
                        await tc.asyncio.to_thread(
                            record_checkpoint,
                            ctx.queue_id,
                            "DOWNLOADED" if _dl_ok else "PASS_DONE",
                            pass_index=ctx._pass_idx + 1,
                            dl_path=ctx.dl if _dl_ok else None,
                            batch_select=tc.einfo.select,
                            source_name=ctx.name,
                            completed_passes=[ctx._pass_idx],
                        )
                        ctx.keep_journal_ckpt = True
                    except Exception:
                        pass
            else:
                ctx.keep_ejob_state = False
                ctx.keep_cached_download = False

            return

    ctx.sut = tc.time.time()
    _sg_in_b = await tc.asyncio.to_thread(tc.size_of, ctx.dl) if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)) else int((ctx._ckpt or {}).get("dl_size") or 0)
    _sg_out_b = await tc.asyncio.to_thread(tc.size_of, ctx.out) if (ctx.out and await tc.asyncio.to_thread(tc.file_exists, ctx.out)) else 0
    if ctx.kept_original_path and ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl):
        if not ctx.size_guard_note:
            ctx.size_guard_note = "♻️ Kept original (resumed)"
    else:
        _sg_pol = getattr(tc._bot, "larger_output_policy", getattr(tc.conf, "LARGER_OUTPUT_POLICY", "warn"))
        if (ctx._qmeta_job or {}).get("web_subtitle") and _sg_pol == "upload_original":
            _sg_pol = "warn"
        _sg_res = await tc.asyncio.to_thread(
            tc.evaluate_larger_output_policy,
            _sg_in_b,
            _sg_out_b,
            policy=_sg_pol,
            dl_path=ctx.dl,
            out_path=ctx.out,
        )
        ctx.size_guard_note = _sg_res.get("note")
        if _sg_res.get("use_original") and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
            if ctx.out and tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl):
                await tc.asyncio.to_thread(tc.s_remove, ctx.out)
            ctx.out = ctx.dl
            ctx.file_name = tc.path_split(ctx.out)[1]
            ctx.kept_original_path = True
            _kept_stage = (
                ctx.resume.stage
                if ctx.resume.stage in _POST_MUX_STAGES
                else ("MUXED" if ctx.mux_args is not None else "ENCODED")
            )
            try:
                await tc.asyncio.to_thread(record_checkpoint,
                    ctx.queue_id,
                    _kept_stage,
                    pass_index=ctx._pass_idx,
                    dl_path=ctx.dl,
                    out_path=ctx.out,
                    template_hash=ctx._tpl_hash,
                    batch_select=tc.einfo.select,
                    source_name=ctx.name,
                )
            except Exception:
                pass

    if ctx.policies["auto_visual_diff"] and not ctx.kept_original_path and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
        try:
            ctx.decisions.update(
                preset=ctx._job_preset_name or "", spoiler=bool(ctx._job_spoiler)
            )
            await tc.asyncio.wait_for(quality_utils.visual(ctx.dl, ctx.out, ctx.input_duration, ctx.decisions, tc.pyro, ctx.sender_id, tc.conf, ctx.policies), 60)
        except Exception as visual_err:  # noqa: BLE001 - isolate optional analysis from primary upload
            tc.LOGS.exception("Optional diff failed: %s", visual_err)
    if (
        ctx._variant_fp and (ctx._ckpt or ctx.kept_original_path or ctx.smart_remuxed or ctx.hw_fallback_used
                         or getattr(ctx.encode, "_oom_fallback_used", False)
                         or ctx._variant_fp != tc.exact_variant_recipe(ctx.queue_id, ctx.job_val, ctx.nani, ctx._job_preset_name, ctx.message))
    ):
        ctx._variant_fp = None

    try:
        from bot.utils import adaptive_brain, job_timeline

        calibration_decision = _adaptive_calibration_decision(ctx)
        if adaptive_brain.is_enabled() and calibration_decision is not None and _sg_out_b > 0:
            await tc.asyncio.to_thread(
                adaptive_brain.record_actual_outcome,
                calibration_decision,
                _sg_out_b,
                input_bytes=_sg_in_b,
                persist=True,
            )
        jid = str(getattr(ctx, "_id", None) or getattr(ctx, "queue_id", "") or "")
        if job_timeline.is_enabled() and jid:
            enc_ms = _encode_duration_ms(ctx)
            saved_pct = round(((_sg_in_b - _sg_out_b) / _sg_in_b) * 100.0, 1) if _sg_in_b > 0 and _sg_out_b > 0 else None
            dec = ctx.decisions if isinstance(ctx.decisions, dict) else {}
            tl_meta = {
                "name": str(ctx.name or ""),
                "preset": ctx._job_preset_name,
                "input_bytes": _sg_in_b or None,
                "output_bytes": _sg_out_b or None,
                "saved_pct": saved_pct,
            }
            for _rk in ("peak_cgroup_mb", "peak_anon_mb", "peak_ffmpeg_rss_mb", "oom_events_delta"):
                if _rk in dec:
                    tl_meta[_rk] = dec[_rk]
            await tc.asyncio.to_thread(
                job_timeline.record_event,
                jid,
                "encoded",
                duration_ms=enc_ms,
                peak_ram_mb=dec.get("peak_cgroup_mb") or None,
                ffmpeg_args=ctx.nani,
                meta=tl_meta,
                persist=True,
            )
    except Exception as _mos_enc_exc:  # noqa: BLE001
        tc.LOGS.debug(f"[media_os] Post-encode hooks skipped: {_mos_enc_exc}")

    return True
