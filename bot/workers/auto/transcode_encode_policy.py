"""Prepare, encode and verify a local delivery artifact."""
from __future__ import annotations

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
            cmd, _cg_note = await tc.asyncio.to_thread(
                tc.apply_cgroup_tune, cmd, src_width=_sw, src_height=_sh,
                src_codec=(ctx._src_meta or {}).get("vcodec"), src_fps=(ctx._src_meta or {}).get("fps"),
                pix_fmt=(ctx._src_meta or {}).get("pix_fmt"), bit_depth=(ctx._src_meta or {}).get("bit_depth"),
                decisions=ctx.decisions if isinstance(ctx.decisions, dict) else None,
            )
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
    if ctx.policies.get("smart_skip_efficient") or ctx.policies.get("auto_content_tune"):
        from bot.utils import content_profiler

        from bot.utils.intel_settings import studio_output_policy

        constrained = bool(studio_output_policy(ctx.policies) or uploaded or _is_ladder_job or ctx.target_size_note or ctx.hdr_note
                           or ctx.watermark_note or ctx.autocrop_note or ctx.hardsub_note)
        try:
            cmd = await content_profiler.apply(ctx, cmd, constrained=constrained)
        except (RuntimeError, OSError, TypeError, ValueError, KeyError, IndexError, OverflowError):
            ctx.decisions.update(content_note="Analysis unavailable · original policy retained",
                                 smart_skip_reason="analysis unavailable", estimated_savings_pct=None)
        tc.LOGS.info("[content] %s", ctx.decisions["content_note"])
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
            mode = wf_adaptive if wf_adaptive in ("recommend", "auto") else adaptive_brain.get_mode()
            target_codec = str(tc._extract_target_codec(cmd) or "libx265")
            skip_reason = adaptive_brain.unmodeled_codec_reason(target_codec)
            if skip_reason:
                ctx.decisions.pop("adaptive_decision", None)
                ctx.decisions.update(
                    adaptive_mode=mode, adaptive_applied=False, adaptive_skip_reason=skip_reason,
                )
                if job_timeline.is_enabled() and jid:
                    await tc.asyncio.to_thread(
                        job_timeline.record_event, jid, "adaptive_decision",
                        detail=skip_reason, meta={"adaptive_mode": mode, "applied": False},
                    )
            else:
                if ctx._src_meta is None and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
                    ctx._src_meta = await tc.probe_media_details(ctx.dl)
                meta = ctx._src_meta if isinstance(ctx._src_meta, dict) else {}
                in_b = (
                    await tc.asyncio.to_thread(tc.size_of, ctx.dl)
                    if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl))
                    else int((ctx._ckpt or {}).get("dl_size") or 0)
                )
                decision = await tc.asyncio.to_thread(
                    adaptive_brain.decide,
                    name=str(ctx.name or "media.mkv"),
                    input_bytes=in_b,
                    duration_seconds=float(ctx.input_duration or meta.get("duration") or 60.0),
                    height=int(meta.get("height") or 720),
                    width=int(meta.get("width") or 0),
                    codec=target_codec,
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
    stereo_mode = ctx.policies.get("audio_stereo_downmix_mode", "off")
    loudness_mode = ctx.policies.get("audio_loudness_mode", "off")
    if (preprocess_studio.is_enabled() or isinstance(wf_pp, dict) or stereo_mode != "off"
            or loudness_mode != "off") and not ctx.smart_remuxed and isinstance(cmd, list):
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
                stereo_mode=stereo_mode,
                loudness_mode="off" if ctx.loudnorm_note else loudness_mode,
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
        effective = autosub_utils.describe_auto_sub_effective(ctx.policies, _qmeta_as)
        ctx.decisions["auto_sub_effective"] = effective
        _as_mode = effective["mode"]
        if _as_mode == "off":
            # No model, probe or additional media work. Preserve a sanitized
            # reason so a successful video delivery is not mistaken for STT.
            tc.LOGS.info("[autosub] Effective mode=off origin=%s", effective["origin"])
        if _as_mode in ("soft", "hard"):
            model_profile = effective["profile"]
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
                    from bot.workers.auto.pipeline import upload_pipeline
                    from bot.workers.downloaders.dl_helpers import hold_background_prefetch

                    async with hold_background_prefetch(getattr(ctx, "queue_id", None)):
                        if upload_pipeline.is_active:
                            tc.LOGS.info("[autosub] Waiting for prior delivery to release its stage resources.")
                            await upload_pipeline.wait_until_idle()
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
                        from bot.utils.video_filters import inject_vf_filter

                        video_indices = [
                            stream["index"] for stream in ((ctx._src_meta or {}).get("video_streams") or [])
                            if isinstance(stream, dict) and stream.get("index") is not None
                        ]
                        planned = inject_vf_filter(
                            cmd, autosub_utils.build_hardsub_burn_filter(_srt_p),
                            video_stream_indices=video_indices or None,
                        )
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
