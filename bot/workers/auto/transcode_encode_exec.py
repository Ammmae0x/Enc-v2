"""Prepare, encode and verify a local delivery artifact."""
from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from bot.utils.intel_settings import JOB_PRESENTATION_KEYS, studio_output_policy
from bot.utils.quality_outcome import clear_discarded_quality, finalize_quality_warning

from . import transcode as tc
from .transcode_encode_calibration import (
    record_calibration,
)
from .transcode_encode_policy import (
    _early_autosub_profile,
    _finalize_media_policy,
    _picture_validation,
    _prepare_low_ram_autosub,
    _read_mux_args,
)


def _preserve_generated_or_uploaded_subtitle(ctx):
    """Keep subtitle-bearing artifacts instead of substituting the source.

    Auto-Sub is appended directly to the FFmpeg command, not ctx.mux_args.
    A resumed encode may only retain the planned attempt in its decisions.
    """
    if (ctx._qmeta_job or {}).get("web_subtitle") or getattr(ctx, "autosub_note", None):
        return True
    attempt = (ctx.decisions or {}).get("auto_sub_attempt")
    return (
        isinstance(attempt, dict)
        and attempt.get("mode") in ("soft", "hard")
        and attempt.get("status") == "planned"
    )


def _manual_command_edits(tokens, profile):
    """Distinguish ordinary compression chains from edits that source fallback would undo."""
    mappings = []
    for index, token in enumerate(tokens):
        option, sep, inline = token.partition("=")
        flag = option.lower().partition(":")[0]
        if flag not in ("-vf", "-map", "-map_metadata", "-map_chapters", "-metadata"):
            continue
        value = inline if sep else tokens[index + 1] if index + 1 < len(tokens) else ""
        if not value:
            return True
        if flag in ("-map_metadata", "-map_chapters"):
            if value == "-1":
                return True
            continue
        if flag == "-metadata":
            if "=" in value and not value.partition("=")[2]:
                return True
            continue
        if flag == "-map":
            mappings.append(value.removesuffix("?"))
            continue
        from bot.utils.video_filters import _split_top_level_commas

        # Preserve the existing keep-original behavior for the usual
        # compression-only scale/denoise chain. Custom filters (including
        # crop, privacy masks, rotation, subtitles and retiming) are edits.
        filters = _split_top_level_commas(value)
        if not filters or ";" in value or any(
            part.partition("=")[0].strip().lower() not in ("scale", "hqdn3d", "null")
            for part in filters
        ):
            return True

    profile = profile if isinstance(profile, dict) else {}
    def tracks(key):
        rows = profile.get(key)
        return rows if isinstance(rows, (list, tuple)) else []

    video = tracks("video_streams")
    audio = tracks("audio_streams")
    subtitles = tracks("subtitle_streams")
    streams = tracks("streams")
    if not mappings:
        return any(len(rows) > 1 for rows in (video, audio, subtitles)) or any(
            isinstance(stream, dict) and stream.get("codec_type") in ("attachment", "data")
            for stream in streams
        )

    routine = {"0", "0:v", "0:V", "0:v:0", "0:V:0", "0:a", "0:s", "0:d", "0:t"}
    if len(set(mappings)) != len(mappings) or any(spec not in routine for spec in mappings):
        return True
    if "0" in mappings:
        return len(mappings) != 1
    video_maps = [spec for spec in mappings if spec.startswith(("0:v", "0:V"))]
    if len(video_maps) != 1:
        return True
    if video_maps[0].endswith(":0") and len(video) > 1:
        return True
    if video_maps[0].startswith("0:V") and any(
        isinstance(stream, dict) and isinstance(stream.get("disposition"), dict)
        and stream["disposition"].get("attached_pic")
        for stream in streams
    ):
        return True
    if "0:a" not in mappings and (audio or "audio_streams" not in profile):
        return True
    if "0:s" not in mappings and subtitles:
        return True
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        kind = stream.get("codec_type")
        if (kind == "attachment" and "0:t" not in mappings) or (kind == "data" and "0:d" not in mappings):
            return True
    return False


def _size_guard_preserves_transformations(ctx, cmd=None):
    """Do not replace output when source substitution would undo requested edits."""
    from bot.workers.encoders.encode import _cmd_tokens

    decisions = ctx.decisions or {}
    policies = ctx.policies
    job = ctx._qmeta_job or {}
    tokens = _cmd_tokens(cmd if cmd is not None else (getattr(ctx, "nani", "") or ""))
    edit_flags = {"-ss", "-t", "-to", "-an", "-sn", "-vn", "-dn", "-af", "-filter", "-filter_complex"}
    command_edits = any(
        token.partition("=")[0].partition(":")[0].lower() in edit_flags
        for token in tokens
    )
    resume = getattr(ctx, "resume", None)
    # A resumed artifact may predate the transformation marker, and its
    # transient edit notes are no longer available. Preserve it rather than
    # guessing that the original source is equivalent.
    resumed_output = bool(
        getattr(resume, "output", None)
        and getattr(resume, "stage", None) in getattr(
            ctx, "post_encode_stages", ("ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO")
        )
    )
    return bool(
        resumed_output
        or getattr(resume, "delivered", None)
        or decisions.get("command_trim")
        or command_edits
        or _manual_command_edits(tokens, getattr(ctx, "_src_meta", None) or {})
        or _preserve_generated_or_uploaded_subtitle(ctx)
        or decisions.get("container_fastpath")
        or decisions.get("source_substitution_blocked")
        or decisions.get("av1_trial_choice")
        or any(decisions.get(key) for key in ("trim", "source_offset", "strip_audio", "audio_selected"))
        or any(getattr(ctx, key, None) for key in (
            "hardsub_note", "loudnorm_note", "mux_args", "watermark_note", "hdr_note",
            "autocrop_note", "track_policy_note", "visual_restore_note", "smart_audio_note",
        ))
        or any(job.get(key) for key in ("hardsub", "norm", "watermark", "map_args", "autocrop"))
        or any(key in job and job[key] is not None for key in ("audio_map", "sub_map"))
        or any((decisions.get("studio_plan") or {}).get(key) for key in ("audio_filters", "video_filters"))
        or studio_output_policy(policies)
        or any(policies.get(key) for key in (
            "metadata_strip_spam_tags", "auto_generate_chapters_min_duration", "auto_edge_trim",
            "studio_auto_chapters", "studio_track_hygiene", "studio_dialogue_boost_downmix",
            "preferred_audio_languages", "preferred_subtitle_languages", "preferred_default_subtitle",
            "audio_lang_filter", "subtitle_lang_filter", "workflow_engine_enabled",
        ))
        or policies.get("studio_loudness_profile", "passthrough") != "passthrough"
        or policies.get("studio_auto_sub_mode", "off") in ("soft", "hard")
        or policies.get("studio_hdr_tonemap_mode", "off") in ("auto", "hable", "mobius")
        or policies.get("studio_denoise_preset", "off") in ("light", "medium")
    )


def _configured_size_guard_policy(policies):
    policy = policies.get("size_guard_policy", "legacy")
    if policy == "legacy":
        return getattr(tc._bot, "larger_output_policy", getattr(tc.conf, "LARGER_OUTPUT_POLICY", "warn"))
    return policy


def _size_guard_policy(ctx, cmd=None):
    policy = _configured_size_guard_policy(ctx.policies)
    if policy in ("upload_original", "prefer_smaller_remux") and _size_guard_preserves_transformations(ctx, cmd):
        return "warn"
    return policy


async def _commit_adaptive_original(ctx, cmd, note, record_checkpoint):
    """A size projection may suggest reuse; only the finalized command can permit it."""
    if not note:
        return False
    if _size_guard_policy(ctx, cmd) != "upload_original":
        tc.LOGS.info("[acrf] Keeping encode because finalized media policy requires output retention")
        return False
    if not ctx.dl or not await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
        return False
    mux_path = getattr(tc, "mux_file", None)
    if mux_path and await tc.asyncio.to_thread(tc.file_exists, mux_path):
        tc.LOGS.info("[acrf] Keeping encode because a mux recipe is pending")
        return False

    ctx.out = ctx.dl
    ctx.file_name = tc.path_split(ctx.out)[1]
    tc.einfo.current = ctx.file_name
    ctx.kept_original_path = True
    clear_discarded_quality(ctx.decisions)
    ctx.eet = ctx._set
    ctx.etime = "0s (Pre-Check Skip)"
    ctx.acrf_note = note
    ctx.size_guard_note = note
    try:
        await tc.asyncio.to_thread(
            record_checkpoint,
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
    return True


def _refresh_resume_checkpoint(ctx, checkpoint):
    """Keep the accepted checkpoint, output identity and receipts in sync."""
    ctx._ckpt = checkpoint
    ctx.resume.stage = checkpoint["stage"]
    ctx.resume.output = checkpoint["out_path"]
    ctx.resume.delivered = {
        str(target).lower() for target in (checkpoint.get("uploaded_targets") or []) if target
    }


def _bind_runtime_hooks(ctx, *, out_path=None, source_path=None):
    """Attach RAM governor hold/resume/blackbox hooks around any Encoder launch."""
    from contextlib import contextmanager

    from bot.utils.encode_ram_governor import RuntimeHooks, runtime_hooks
    from bot.utils.memory_forensics import record_blackbox_sample
    from bot.utils.telemetry import _read_proc_smaps_rollup
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.downloaders.dl_helpers import (
        hold_background_prefetch,
        prefetch_manager,
    )

    _ram_stats = {
        "peak_cgroup_mb": 0.0,
        "peak_anon_mb": 0.0,
        "peak_ffmpeg_rss_mb": 0.0,
        "oom_events_delta": 0,
    }
    base_oom = None

    def sample(mem, lag_ms, pid):
        nonlocal base_oom
        events = mem.get("events") or {}
        oom = sum(int(events.get(k) or 0) for k in ("oom", "oom_kill"))
        if base_oom is None:
            base_oom = oom
        _ram_stats["oom_events_delta"] = max(_ram_stats["oom_events_delta"], oom - base_oom)
        for key, value in (
            ("peak_cgroup_mb", mem.get("used_bytes")),
            ("peak_anon_mb", (mem.get("stat") or {}).get("anon")),
            ("peak_ffmpeg_rss_mb", _read_proc_smaps_rollup(pid).get("Rss")),
        ):
            _ram_stats[key] = max(_ram_stats[key], round((value or 0) / 1048576, 1))
        stages = ("encode",)
        if prefetch_manager.in_flight:
            stages += ("prefetch",)
        if upload_pipeline.active_context is not None:
            stages += ("upload",)
        record_blackbox_sample(mem, active_stages=stages, loop_lag_ms=lag_ms)

    async def resume_prefetch():
        if (tc.conf.CACHE_DL and not tc.einfo.batch and len(getattr(ctx, "queue", ())) > 1
                and not getattr(ctx, "self_cached", False)
                and not prefetch_manager.in_flight and not prefetch_manager._suppress_prefetch_reason()):
            await tc.cache_dl(active_queue_id=getattr(ctx, "queue_id", None))

    @contextmanager
    def _ctx():
        hooks = RuntimeHooks(
            ctx.decisions, lambda: hold_background_prefetch(getattr(ctx, "queue_id", None)), sample,
            source_path if source_path is not None else getattr(ctx, "dl", None),
            out_path if out_path is not None else getattr(ctx, "out", None),
            resume_prefetch,
        )
        token = runtime_hooks.set(hooks)
        try:
            yield _ram_stats
        finally:
            runtime_hooks.reset(token)
            if isinstance(ctx.decisions, dict):
                for key, value in _ram_stats.items():
                    prev = ctx.decisions.get(key)
                    if type(prev) in (int, float):
                        ctx.decisions[key] = max(prev, value)
                    else:
                        ctx.decisions[key] = value

    return _ctx()


async def execute_attempts(ctx, cmd):
    with _bind_runtime_hooks(ctx):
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
    return cmd, stdout, stderr


async def _reject_unsafe_native_av1(ctx, cmd, profile):
    """Fail a proven unsafe launch before allocating an encoder process."""
    if not isinstance(cmd, (list, tuple)) or "libsvtav1" not in cmd:
        return False
    if getattr(tc._bot, "shutting_down", False):
        return False
    from bot.utils.av1_admission import native_uhd_av1_block_reason
    from bot.utils.telemetry import read_container_memory

    try:
        memory = await tc.asyncio.to_thread(read_container_memory, require_explicit_limit=True)
    except (OSError, RuntimeError, ValueError):
        return False
    reason = native_uhd_av1_block_reason(cmd, profile, memory)
    if not reason:
        return False
    tc.LOGS.warning("[av1_ram_preflight] %s", reason)
    ctx.decisions["av1_ram_preflight"] = reason
    notices = (ctx.msg_t or ctx.msg_p, ctx.op)
    for target in notices:
        if target:
            try:
                await tc.edit_message(
                    target, f"<b>AV1 memory preflight</b>\n{tc.html_escape(reason)}",
                    force=True, min_interval=0.0, parse_mode="html",
                )
            except Exception:
                # Notification failures cannot turn a blocked launch into OOM.
                pass
    await tc.record_failure(
        ctx.queue_id, ctx.name, reason, job_val=ctx.job_val,
        timeline_job_id=ctx._id, err_type="ENCODER_ERROR", notices=notices,
    )
    tc._record_quiet_job_outcome(ok=False)
    from bot.utils.batch_digest import record

    record(ctx.queue_id, batch=getattr(ctx, "is_batch", False), ok=False, name=ctx.name, input_bytes=0, output_bytes=0)
    await tc.retire_job(ctx)
    return True


async def _defer_measured_av1(ctx, available, floor, *, reason=None):
    """Use the ordinary durable bounded retry rather than start under pressure."""
    reason = reason or (
        f"AV1 waiting for measured memory headroom: "
        f"{available // 1048576 if available is not None else 'unknown'} MiB available, "
        f"{floor // 1048576} MiB required."
    )
    if getattr(tc._bot, "shutting_down", False):
        ctx.keep_cached_download = ctx.keep_journal_ckpt = ctx.keep_job_map = True
        return
    if await tc.schedule_retry(ctx.queue_id, reason, scope="job",
                               include_batches=bool(ctx.is_batch)):
        ctx.keep_cached_download = ctx.keep_journal_ckpt = ctx.keep_job_map = True
        ctx.decisions["av1_ram_preflight"] = reason
        tc.LOGS.info("[av1_ram_preflight] %s; deferred without starting encoder.", reason)
        return
    # The job might have been removed while awaiting the durable decision.
    # Do not manufacture a failed record for a cancelled/removed item.
    if ctx.queue_id not in tc.get_queue() and ctx.queue_id not in tc.get_bqueue():
        return
    await tc.record_failure(
        ctx.queue_id, ctx.name, reason, job_val=ctx.job_val,
        timeline_job_id=ctx._id, err_type="ENCODER_ERROR",
        notices=(ctx.msg_t or ctx.msg_p, ctx.op),
    )
    tc._record_quiet_job_outcome(ok=False)
    from bot.utils.batch_digest import record

    record(ctx.queue_id, batch=getattr(ctx, "is_batch", False), ok=False, name=ctx.name, input_bytes=0, output_bytes=0)
    await tc.retire_job(ctx)


@asynccontextmanager
async def _admit_measured_av1(ctx, cmd, profile):
    """Refresh the known AV1 RAM estimate immediately before process creation.

    Under a reduced budget, lower automatically managed LP only (without
    modifying lookahead/quality options), then let the existing prefetch
    hold drain optional work. If the measured margin is still unavailable,
    retain the source/checkpoint and defer through the normal retry path.
    Unknown commands or genuinely unverifiable cgroups retain prior behavior.
    A verified small cgroup with unreadable stats must not bypass admission.
    """
    from bot.utils.av1_admission import (
        is_small_av1_cgroup,
        lower_measured_av1_parallelism,
        measured_scaled_av1_floor,
        small_cgroup_av1_headroom,
    )
    from bot.utils.telemetry import read_container_memory

    floor = measured_scaled_av1_floor(cmd, profile)
    if floor is None:
        yield cmd
        return
    trial = isinstance(ctx.decisions, dict) and ctx.decisions.get("av1_trial_choice") == "av1"
    if trial:
        ctx.decisions.pop("av1_trial_memory", None)

    async def headroom(raw):
        try:
            mem = await tc.asyncio.to_thread(
                read_container_memory, cache_ttl_s=0.0, require_explicit_limit=raw
            )
        except (OSError, RuntimeError, ValueError):
            return None, False
        return small_cgroup_av1_headroom(mem), is_small_av1_cgroup(mem)

    # LP2 is optional expansion: verify raw headroom without granting
    # reclaimable-file cache credit. LP1 remains a bounded foreground
    # operation, for which the ordinary effective estimate is appropriate.
    raw = lower_measured_av1_parallelism(cmd, profile) is not None
    available, known_small = await headroom(raw)
    if getattr(tc._bot, "shutting_down", False):
        ctx.keep_cached_download = ctx.keep_journal_ckpt = ctx.keep_job_map = True
        yield None
        return
    if not trial and ((available is None and not known_small)
                      or (available is not None and available >= floor)):
        yield cmd
        return

    auto = getattr(tc._bot, "auto_cgroup_tune", getattr(tc.conf, "AUTO_CGROUP_TUNE", True))
    if auto and (available is not None or known_small):
        lowered = lower_measured_av1_parallelism(cmd, profile)
        if lowered is not None:
            cmd = lowered
            floor = measured_scaled_av1_floor(cmd, profile)
            ctx.decisions.update(
                ram_launch_tier="CONSERVATIVE", ram_launch_reason="late_av1_headroom",
                ram_lp=1, ram_minimum_bytes=floor,
            )
            tc.LOGS.info("[av1_ram_preflight] Fresh headroom requires LP1; quality options retained.")
            raw = False
            available, _ = await headroom(raw)
    if getattr(tc._bot, "shutting_down", False):
        ctx.keep_cached_download = ctx.keep_journal_ckpt = ctx.keep_job_map = True
        yield None
        return
    if not trial and available is not None and available >= floor:
        yield cmd
        return

    from bot.workers.downloaders.dl_helpers import hold_background_prefetch

    # The opt-in trial always holds optional prefetch through the attempt.
    # Other measured profiles hold only under pressure. A fresh check
    # under the hold prevents newly resumed lookahead invalidating it.
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(hold_background_prefetch(ctx.queue_id))
        except RuntimeError:
            # An inseparable foreground transfer must never be cancelled.
            await _defer_measured_av1(ctx, available, floor)
            yield None
            return
        fresh, fresh_small = await headroom(raw)
        if getattr(tc._bot, "shutting_down", False):
            ctx.keep_cached_download = ctx.keep_journal_ckpt = ctx.keep_job_map = True
            yield None
            return
        if (fresh is None and not fresh_small) or (fresh is not None and fresh >= floor):
            if trial and fresh is not None:
                # Keep the exact launch-time sample visible in job diagnostics.
                # This is an observation, not a different admission threshold.
                ctx.decisions["av1_trial_memory"] = {
                    "available_bytes": fresh,
                    "required_bytes": floor,
                    "prefetch_held": True,
                }
                tc.LOGS.info(
                    "[av1_trial] Admitted | available_mib=%d required_mib=%d prefetch=held",
                    fresh // 1048576, floor // 1048576,
                )
            yield cmd
            return
        await _defer_measured_av1(ctx, fresh, floor)
        yield None


async def _encode_ladder_rung(ctx, rung_cmd, rung_out, rung_h, profile):
    """Apply AV1 admission after ladder resolution overrides, not before."""
    is_av1 = isinstance(rung_cmd, (list, tuple)) and "libsvtav1" in rung_cmd
    profile = profile if isinstance(profile, dict) else {}
    if is_av1:
        if getattr(tc._bot, "shutting_down", False):
            return "shutdown"
        # The base 720p governor decision is invalid for a rewritten 1080p
        # or UHD rung. Rebudget the real rung without modifying its quality.
        if getattr(tc._bot, "auto_cgroup_tune", getattr(tc.conf, "AUTO_CGROUP_TUNE", True)):
            try:
                from bot.utils.av1_probe_admission import _sample_geometry

                geometry = _sample_geometry(rung_cmd, profile)
                output_geometry = ({"out_width": geometry[2], "out_height": geometry[3]}
                                   if geometry is not None else {})
                rung_cmd, note = await tc.asyncio.to_thread(
                    tc.apply_cgroup_tune, rung_cmd,
                    src_width=int(profile.get("width") or 0), src_height=int(profile.get("height") or 0),
                    src_codec=profile.get("vcodec"), src_fps=profile.get("fps"),
                    pix_fmt=profile.get("pix_fmt"), bit_depth=profile.get("bit_depth"),
                    decisions=ctx.decisions, **output_geometry,
                )
                if note:
                    tc.LOGS.info("[ladder] Rung %sp AV1 RAM bounds: %s", rung_h, note)
            except (TypeError, ValueError, RuntimeError, OSError):
                tc.LOGS.debug("[ladder] AV1 rung governor unavailable")
        if await _reject_unsafe_native_av1(ctx, rung_cmd, profile):
            return "preflight_stopped"

    # The measured admission handles retry/retirement itself. Signal
    # that result to the outer ladder so it doesn't report or retire twice.
    async with _admit_measured_av1(ctx, rung_cmd, profile) as admitted:
        if admitted is None:
            return "preflight_stopped"
        with _bind_runtime_hooks(ctx, out_path=rung_out):
            r_enc, *_ = await tc.execute_encode_with_fallback(
                cmd=admitted,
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
            rung_out, input_duration=ctx.input_duration, **_picture_validation(ctx)
        )
        if not val_ok:
            tc.LOGS.warning(f"[ladder] Rung {rung_h}p output validation failed: {val_err}")
            return "failed"
        return "ok"
    return "failed"


async def _admit_av1_quality_candidate(ctx, args, profile):
    """Optional retry admission never retires/requeues a validated artifact."""
    if not isinstance(args, (list, tuple)) or "libsvtav1" not in args:
        return args
    from bot.utils.av1_admission import optional_av1_retry_command
    from bot.utils.telemetry import read_container_memory

    if getattr(tc._bot, "shutting_down", False):
        ctx.decisions["quality_retry_skipped"] = "AV1 quality retry skipped: shutdown"
        return None
    try:
        memory = await tc.asyncio.to_thread(
            read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0
        )
    except (OSError, RuntimeError, ValueError):
        memory = None
    if getattr(tc._bot, "shutting_down", False):
        ctx.decisions["quality_retry_skipped"] = "AV1 quality retry skipped: shutdown"
        return None
    admitted, reason = optional_av1_retry_command(
        args, profile, memory,
        auto_tune=getattr(tc._bot, "auto_cgroup_tune", getattr(tc.conf, "AUTO_CGROUP_TUNE", True)),
    )
    if admitted is None:
        ctx.decisions["quality_retry_skipped"] = reason
        tc.LOGS.info("[quality_guard] %s; keeping validated output", reason)
    return admitted


async def _select_vmaf_trial_template(ctx, probe_media_profile):
    """Resolve a built-in trial to its reference before calculating job identity."""
    from bot.utils.av1_trial import (
        is_trial_template, source_qualifies, trial_source_geometry_class,
        trial_source_rejection_detail, trial_source_research_classes, trial_source_cadence_classes,
    )
    from bot.utils.preset_utils import BUILTIN_PRESETS

    if not is_trial_template(ctx._job_preset_name, ctx.nani):
        if isinstance(ctx.decisions, dict):
            ctx.decisions.pop("av1_trial_choice", None)
            ctx.decisions.pop("av1_trial_fallback", None)
            ctx.decisions.pop("av1_trial_rejection", None)
        return {}
    if ctx.resume_without_message:
        # Recover an existing delivered artifact without probing the source.
        return {}
    metadata = getattr(ctx, "_qmeta_job", None)
    ladder = isinstance(metadata, dict) and metadata.get("ladder")
    if not ladder:
        try:
            profile = await probe_media_profile(ctx.dl)
        except (OSError, RuntimeError, TypeError, ValueError):
            profile = None
        if source_qualifies(profile, ctx.nani):
            choice = {"av1_trial_choice": "av1"}
            if isinstance(ctx.decisions, dict):
                ctx.decisions.update(choice)
                ctx.decisions.pop("av1_trial_fallback", None)
                ctx.decisions.pop("av1_trial_rejection", None)
            return choice
    requested_trial_template = ctx.nani
    ctx.nani = BUILTIN_PRESETS["hevc720_railway"]["command"]
    ctx._pre_cmd = ctx.nani
    reason = "ladder" if ladder else trial_source_rejection_detail(profile, requested_trial_template)
    choice = {"av1_trial_choice": "hevc",
              "av1_trial_fallback": "ladder" if ladder else "source_not_qualified",
              "av1_trial_rejection": reason}
    if isinstance(ctx.decisions, dict):
        ctx.decisions.update(choice)
    if reason == "geometry":
        height_class, rate_class, codec_class = trial_source_research_classes(profile)
        tc.LOGS.info(
            "[av1_trial] Using HEVC reference; source is not qualified for the SVT trial"
            " | reason=%s | geometry_class=%s | height_class=%s | rate_class=%s | codec_class=%s",
            reason, trial_source_geometry_class(profile), height_class, rate_class, codec_class,
        )
    elif reason in ("frame_rate", "nominal_frame_rate"):
        avg_class, nominal_class = trial_source_cadence_classes(profile)
        tc.LOGS.info(
            "[av1_trial] Using HEVC reference; source is not qualified for the SVT trial"
            " | reason=%s | average_rate_class=%s | nominal_rate_class=%s",
            reason, avg_class, nominal_class,
        )
    else:
        tc.LOGS.info("[av1_trial] Using HEVC reference; source is not qualified for the SVT trial | reason=%s", reason)
    return choice


async def _ensure_vmaf_trial_command(ctx, cmd, profile, *, ladder=False):
    """Late transforms must not bypass the exact trial admission."""
    from bot.utils.av1_admission import measured_scaled_av1_floor
    from bot.utils.av1_trial import (
        TRIAL_FLOOR,
        build_reference_hevc_fallback,
        is_trial_template,
    )

    selected = ctx.decisions.get("av1_trial_choice") == "av1" or is_trial_template(
        ctx._job_preset_name, ctx.nani
    )
    if not selected:
        return cmd
    if not isinstance(cmd, (list, tuple)):
        await _defer_measured_av1(ctx, None, TRIAL_FLOOR,
                                  reason="AV1 trial requires a verified argument list.")
        return None
    if "libsvtav1" not in cmd:
        return cmd
    if not ladder and measured_scaled_av1_floor(cmd, profile) == TRIAL_FLOOR:
        ctx.decisions["av1_trial_choice"] = "av1"
        ctx.decisions.pop("av1_trial_fallback", None)
        ctx.decisions.pop("av1_trial_rejection", None)
        return cmd

    converted = build_reference_hevc_fallback(cmd, profile)
    if converted is None:
        await _defer_measured_av1(ctx, None, TRIAL_FLOOR,
                                  reason="AV1 trial command changed and cannot safely use the HEVC reference.")
        return None
    try:
        converted, note = await tc.asyncio.to_thread(
            tc.apply_cgroup_tune, converted,
            src_width=int(profile.get("width") or 0), src_height=int(profile.get("height") or 0),
            src_codec=profile.get("vcodec"), src_fps=profile.get("fps"),
            pix_fmt=profile.get("pix_fmt"), bit_depth=profile.get("bit_depth"),
            decisions=ctx.decisions,
        )
        if note:
            tc.LOGS.info("[av1_trial] HEVC reference RAM bounds: %s", note)
    except (TypeError, ValueError, RuntimeError, OSError):
        await _defer_measured_av1(ctx, None, TRIAL_FLOOR,
                                  reason="AV1 trial HEVC reference memory bounds are unavailable.")
        return None
    ctx.nani = converted
    ctx.decisions.pop("av1_trial_rejection", None)
    ctx.decisions.update(av1_trial_choice="hevc",
                         av1_trial_fallback="ladder" if ladder else "late_recipe_not_qualified")
    tc.LOGS.info("[av1_trial] Using HEVC reference; final SVT command is not qualified.")
    return converted


async def _prepare_output_metadata(ctx, cmd, profile, scratch, *, duration, output=None, allow_chapters=True):
    from bot.utils.file_io import file_io
    from bot.utils.metadata_hygiene import apply_metadata, generated_chapters

    sanitize = ctx.policies.get("metadata_strip_spam_tags")
    threshold = ctx.policies.get("auto_generate_chapters_min_duration")
    if not (sanitize or threshold) or not isinstance(cmd, list) or not profile:
        return cmd
    output = ctx.out if output is None else output
    if not str(output).lower().endswith((".mkv", ".mp4", ".mov")) or cmd.count(output) != 1:
        return cmd
    chapter_path = None
    chapters = generated_chapters(profile, duration, threshold) if allow_chapters else ""
    if chapters:
        temp = scratch.enter_context(TemporaryDirectory(dir="temp", prefix="chapters_"))
        chapter_path = Path(temp, "chapters.ffmeta")
        await file_io(chapter_path.write_text, chapters, encoding="utf-8")
    return apply_metadata(cmd, profile, name=ctx.title or ctx.name, sanitize=sanitize, chapter_path=chapter_path, output=output)


def _container_fastpath_allowed(ctx, *, ladder, uploaded):
    job = ctx._qmeta_job or {}
    return (
        ctx.policies.get("smart_container_fastpath")
        and not ladder and not uploaded and not ctx.smart_remuxed
        and not any(job.get(key) for key in ("target_size_bytes", "target_size", "retry_crf", "hardsub", "av1_trial"))
        and not ctx.decisions.get("auto_sub_attempt") and not ctx.decisions.get("trim")
        and not any(getattr(ctx, key, None) for key in (
            "target_size_note", "watermark_note", "hardsub_note", "hdr_note", "autocrop_note", "autosub_note",
        ))
    )


async def run_encode(ctx: tc.TranscodeJob, invalid_output, invalid_final):
    async with AsyncExitStack() as scratch:
        return await _run_encode(ctx, invalid_output, invalid_final, scratch)


async def _run_encode(ctx: tc.TranscodeJob, invalid_output, invalid_final, scratch):
    """Prepare, encode and verify a local delivery artifact."""
    from bot.utils.journal_utils import (
        load_valid_checkpoint,
        make_template_hash,
        record_checkpoint,
    )
    from bot.workers.auto.pipeline import (
        upload_pipeline,
    )

    ctx.nani, ctx._job_preset_name, ctx._pre_cmd = await tc.asyncio.to_thread(tc._resolve_encode_template, ctx.queue_id, ctx.param_file)
    from bot.utils import intel_settings, quality_utils, video_intel
    from bot.utils.media_profile import probe_media_profile

    trial_choice = await _select_vmaf_trial_template(ctx, probe_media_profile)
    ctx.policies = intel_settings.snapshot(tc._bot)
    policy_hash = ""
    queued_studio = {
        key: (tc._bot.queue_meta.get(ctx.queue_id) or {})[key]
        for key in intel_settings.STUDIO_OUTPUT_KEYS
        if key in (tc._bot.queue_meta.get(ctx.queue_id) or {})
    }
    media_policy = intel_settings.media_output_policy(ctx.policies)
    if queued_studio:
        policy_hash = "\njob_studio=" + tc.json.dumps(queued_studio, sort_keys=True)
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
        policy_hash += tc.json.dumps(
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
    for key in (
        "preferred_audio_languages", "preferred_subtitle_languages", "preferred_keep_only",
        "preferred_default_subtitle", "size_guard_min_savings_pct",
    ):
        if ctx.policies.get(key):
            policy_hash += f"\n{key}={ctx.policies[key]}"
    if ctx.policies.get("size_guard_policy", "legacy") != "legacy":
        policy_hash += f"\nsize_guard_policy={ctx.policies['size_guard_policy']}"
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
            _refresh_resume_checkpoint(ctx, _recheck)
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
        tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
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
    if trial_choice:
        ctx.decisions.pop("av1_trial_fallback", None)
        ctx.decisions.pop("av1_trial_rejection", None)
        ctx.decisions.update(trial_choice)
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
            await _select_vmaf_trial_template(ctx, probe_media_profile)
            ctx._parse_extra = {"cmd_override": ctx.nani}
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
                    _refresh_resume_checkpoint(ctx, _recheck)
                else:
                    ctx.resume.downgrade()

    _per_job_spoiler = ctx._qmeta_job.get("spoiler") if isinstance(ctx._qmeta_job, dict) else None
    ctx._job_spoiler = bool(
        _per_job_spoiler
        if _per_job_spoiler is not None
        else getattr(tc._bot, "spoiler_mode", getattr(tc.conf, "UVS", False))
    )
    ctx.policies.update({
        key: ctx._qmeta_job[key]
        for key in JOB_PRESENTATION_KEYS
        if key in (ctx._qmeta_job or {})
    })
    cover_mode = ctx.policies.get("video_cover_mode", "smart_frame")
    if (
        cover_mode in {"source", "grid_4x4"}
        and ctx.policies.get("hd_video_cover", True)
        and "telegram" in tc.conf.UPLOAD_TARGETS
        and (tc.conf.UAV or ctx._job_spoiler)
        and not _resumed_post_encode_no_dl
    ):
        from uuid import uuid4

        from bot.utils.queue_utils import protect_temp_path
        from bot.utils.video_covers import prepare_original_video_cover

        path = f"temp/original_cover_{uuid4().hex}.jpg"
        ctx.release_original_video_cover = protect_temp_path(path)
        # Record the path before awaiting so job cleanup also owns it on cancellation.
        ctx.original_video_cover = path
        resolved = getattr(ctx.download, "resolved_meta", None) or {}
        ctx.original_video_cover = await prepare_original_video_cover(
            cover_mode, ctx.dl, path, message=ctx.message, client=tc.pyro,
            urls=resolved.get("source_cover_urls") or (),
            grid_layout=ctx.policies.get("video_cover_grid_layout", "4x4"),
            grid_timestamps=ctx.policies.get("video_cover_grid_timestamps", True),
            grid_header=ctx.policies.get("video_cover_grid_header", False),
            grid_companion=ctx.policies.get("video_cover_companion_hd_photo", False),
        )
    ctx._job_fchannel = (
        ctx._qmeta_job.get("fchannel")
        if isinstance(ctx._qmeta_job, dict) and ctx._qmeta_job.get("fchannel") is not None
        else None
    )
    if (ctx._qmeta_job or {}).get("web_subtitle"):
        from bot.utils.queue_utils import bump_queue_version
        from bot.utils.web_subs import missing

        if await tc.asyncio.to_thread(missing, ctx._qmeta_job):
            async with tc.queue_lock:
                current = tc._bot.queue_meta.get(ctx.queue_id)
                if current and current.get("web_subtitle") == ctx._qmeta_job["web_subtitle"]:
                    tc._bot.queue_meta[ctx.queue_id] = dict(current, subtitle_missing=True)
                    bump_queue_version()
            return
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
            clear_discarded_quality(ctx.decisions)
        elif ctx.decisions.get("size_guard_remuxed"):
            clear_discarded_quality(ctx.decisions)
        elif "ssim_windows" in ctx.decisions:
            # A retry checkpoint may predate final sample projection.
            finalize_quality_warning(ctx.decisions, ctx.policies)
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
        clear_discarded_quality(ctx.decisions)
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
                extra={"decisions": ctx.decisions},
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
                    preferred_track_policy,
                )

                _tpol = preferred_track_policy(get_track_policy(), ctx.policies)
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
                            style=ctx.policies.get("sub_burn_style", "original"),
                            delay_ms=ctx.policies.get("sub_delay_ms", 0),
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
            cmd, ctx.hardsub_note = await tc.asyncio.to_thread(
                inject, cmd, _qmeta_cur, ctx._src_meta,
                style=ctx.policies.get("sub_burn_style", "original"),
                delay_ms=ctx.policies.get("sub_delay_ms", 0),
            )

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
            not _is_ladder_job and not uploaded and not studio_output_policy(ctx.policies)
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

        if (not ctx.smart_remuxed or ctx.policies.get("smart_audio_mode", "off") != "off") and not (
            {"audio", "audio_codec", "audio_bitrate"} & set((_qmeta_cur or {}).get("explicit_fields") or ())
        ):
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

        adaptive_skip_note = None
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
                    _acrf_lop = _size_guard_policy(ctx, cmd)
                    if uploaded or _is_ladder_job:
                        _acrf_lop = "warn" if _acrf_lop == "upload_original" else _acrf_lop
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
                    if (
                        _acrf_lop == "upload_original" and not _is_ladder_job and not uploaded
                        and _acrf_res.get("action") == "skip_original"
                    ):
                        adaptive_skip_note = _acrf_res.get("note") or "Adaptive CRF kept the original"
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

                cmd, _ = await tc.asyncio.to_thread(
                    inject, cmd, _qmeta_cur, ctx._src_meta, delay_ms=ctx.policies.get("sub_delay_ms", 0),
                )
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
                    ctx.decisions["command_trim"] = True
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

            cmd = await _ensure_vmaf_trial_command(
                ctx, cmd, profile,
                ladder=bool(isinstance(ctx._qmeta_job, dict) and ctx._qmeta_job.get("ladder")),
            )
            if cmd is None:
                return

            fallback_cmd = None
            if profile and _container_fastpath_allowed(ctx, ladder=_is_ladder_job, uploaded=uploaded):
                from bot.utils.container_fastpath import prepare_container_fastpath

                min_savings = ctx.policies.get("size_guard_min_savings_pct", 0)
                limit = min(1.15, 1 - min_savings / 100) if min_savings else 1.15
                planned, eligible, note = prepare_container_fastpath(
                    cmd, profile, source=ctx.dl, output=ctx.out, max_ratio=limit,
                )
                if eligible:
                    fallback_cmd, cmd = cmd, planned
                    ctx.smart_remuxed, ctx.smart_remux_note = True, note
                    ctx.decisions["container_fastpath"] = True

            allow_chapters = not any(ctx.decisions.get(key) for key in ("trim", "command_trim"))
            if not _is_ladder_job:
                cmd = await _prepare_output_metadata(
                    ctx, cmd, profile, scratch, duration=ctx.input_duration, allow_chapters=allow_chapters,
                )
            if fallback_cmd is not None:
                fallback_cmd = await _prepare_output_metadata(
                    ctx, fallback_cmd, profile, scratch, duration=ctx.input_duration, allow_chapters=allow_chapters,
                )
            _skip_encode = await _commit_adaptive_original(ctx, cmd, adaptive_skip_note, record_checkpoint)

        if not _skip_encode:
            if isinstance(ctx._qmeta_job, dict) and ctx._qmeta_job.get("ladder"):
                from bot.workers.auto.transcode_ladder import (
                    filter_ladder_rungs,
                    ladder_delivery_status,
                    run_ladder_job,
                )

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
                _lad_destination = (ctx._qmeta_job or {}).get("delivery_chat_id") or ctx.policies.get("workflow_delivery_chat")
                _lad_chat = int(_lad_destination) if _lad_destination else tc.extract_chat_id(ctx.msg_t, fallback=ctx.chat_id)

                from bot.workers.uploaders.receipts import DeliveryReceipts

                def _lad_receipts(rung):
                    return DeliveryReceipts(
                        ctx.queue_id, ctx._tpl_hash, ctx._pass_idx, tc.einfo.select, rung=rung,
                    )

                _lad_done = _lad_ckpt.get("ladder_completed")
                if _lad_receipts(None).has_records():
                    targets = tuple(getattr(tc.conf, "UPLOAD_TARGETS", ["telegram"]))
                    _lad_done = [
                        rung for rung in filter_ladder_rungs(ctx._qmeta_job["ladder"], _lad_src_h)
                        if targets and all(_lad_receipts(rung).confirmed(dest, _lad_chat) for dest in targets)
                    ]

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
                        template_override=ctx.policies.get("caption_template"),
                    )
                    if cap_tmpl:
                        from bot.utils.caption_template import template_uses_html

                        _lad_pm = "html" if template_uses_html(cap_tmpl) else "disabled"
                    else:
                        _lad_pm = None
                    return cap_s, _lad_pm

                _lad_pm = None
                _lad_base_cap = ""
                _lad_companion_sent = bool(_lad_done)
                _lad_input_bytes = (ctx._src_meta or {}).get("size_bytes") or 0
                if not _lad_input_bytes and ctx.dl and ctx.policies.get("filename_template"):
                    _lad_input_bytes = await tc.asyncio.to_thread(tc.size_of, ctx.dl)

                async def _lad_encode(rung_cmd, rung_out, rung_h):
                    async with AsyncExitStack() as rung_scratch:
                        rung_cmd = await _prepare_output_metadata(
                            ctx, rung_cmd, _lad_src or profile, rung_scratch,
                            output=rung_out, duration=ctx.input_duration, allow_chapters=allow_chapters,
                        )
                        return await _encode_ladder_rung(ctx, rung_cmd, rung_out, rung_h, _lad_src or profile)

                async def _lad_deliver(rung_out, rung_cap, rung_h):
                    from .transcode_delivery import ladder_delivery_path

                    nonlocal _lad_companion_sent
                    up_kw = {"delivery_receipts": _lad_receipts(rung_h)}
                    if ctx.decisions.get("category") == "nsfw":
                        up_kw["content_category"] = "nsfw"
                    from bot.utils.telegram_video import video_delivery_settings

                    up_kw["has_spoiler"] = ctx._job_spoiler
                    up_kw["video_settings"] = video_delivery_settings(ctx.policies)
                    if _lad_companion_sent:
                        up_kw["video_settings"]["video_cover_companion_hd_photo"] = False
                    if ctx.original_video_cover:
                        up_kw["video_cover_override"] = ctx.original_video_cover
                    if _lad_pm is not None:
                        up_kw["caption_parse_mode"] = _lad_pm
                    async with ladder_delivery_path(ctx, rung_out, _lad_input_bytes) as delivery_path:
                        st = await tc.upload_to_all(
                            filepath=delivery_path,
                            chat_id=_lad_chat,
                            reply_msg=None if _lad_destination else ctx.msg_p,
                            thumb=tc.thumb2,
                            caption=rung_cap,
                            message=None if _lad_destination else ctx.message,
                            sender_id=ctx.sender_id,
                            _id=ctx._id,
                            title=f"[{rung_h}p] {ctx.name}",
                            **up_kw,
                        )
                        if delivery_path != rung_out and ladder_delivery_status(st) != "ok":
                            await tc.cleanup_split_upload_state(ctx._id, delivery_path, _lad_chat)
                    if st.telegram is not None and st.telegram.success:
                        _lad_companion_sent = True
                    if getattr(tc._bot, "shutting_down", False):
                        return "shutdown"
                    status = ladder_delivery_status(st)
                    if status == "upload_retryable" and st.overall_success and (
                        tc.retry_attempts(ctx.queue_id) + 1 >= tc.MAX_JOB_RETRIES
                    ):
                        status = "upload_partial"
                    if status == "upload_partial" and ctx.msg_p:
                        succeeded = ", ".join(
                            result.destination for result in (st.telegram, st.turbo)
                            if result is not None and result.success
                        )
                        await tc.edit_message(
                            ctx.msg_p, f"`{rung_h}p partially delivered to {succeeded}.`",
                            buttons=[], force=True, min_interval=0.0,
                        )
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
                    completed_rungs=_lad_done,
                    completed_rung_bytes=_lad_ckpt.get("ladder_rung_bytes"),
                    video_stream_indices=_lad_video_indices,
                    caption_fn=_lad_caption_for_rung,
                )
                # Preserve shutdown checkpoints and the retry policy for incomplete deliveries.
                lad_status = lad_res.get("delivery_status") or lad_res.get("status")
                if lad_status == "preflight_stopped":
                    return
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
                    from bot.utils.quarantine_utils import record_success
                    from bot.utils.webhook_utils import emit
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
                    tc._record_quiet_job_outcome(ok=True, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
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
                        f"Ladder rung {_fr}p incomplete ({lad_status})",
                        job_val=ctx.job_val,
                        timeline_job_id=ctx._id,
                        err_type="ENCODE_ERR",
                    )
                    tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
                await tc.retire_job(ctx)
                return

            if await _reject_unsafe_native_av1(ctx, cmd, profile):
                return

            async with _admit_measured_av1(ctx, cmd, profile) as admitted_cmd:
                if admitted_cmd is None:
                    return
                exe_prefix = admitted_cmd[0] if isinstance(admitted_cmd, list) and admitted_cmd else str(ffmpeg_tmpl).split(maxsplit=1)[0]
                cmd, stdout, stderr = await execute_attempts(ctx, admitted_cmd)
            if (
                fallback_cmd is not None and ctx.encode.process and ctx.encode.process.returncode
                and not ctx.encode.is_cancelled and not getattr(ctx.encode, "_killed_by_watchdog", False)
                and not getattr(tc._bot, "shutting_down", False)
            ):
                await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                ctx.smart_remuxed, ctx.smart_remux_note = False, ""
                ctx.decisions.pop("container_fastpath", None)
                async with _admit_measured_av1(ctx, fallback_cmd, profile) as admitted_cmd:
                    if admitted_cmd is None:
                        return
                    cmd, stdout, stderr = await execute_attempts(ctx, admitted_cmd)
            # Bind a conservative negative substitution decision to the actual
            # executed command, including hardware/container fallback.
            if _size_guard_preserves_transformations(ctx, cmd):
                ctx.decisions["source_substitution_blocked"] = True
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
                if (
                    ctx.out
                    and not ctx.kept_original_path
                    and (not ctx.dl or tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl))
                ):
                    await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                tc.e_cancel().pop(ctx._id) if tc.e_cancel().get(ctx._id) else None
                return
            ctx.eet = tc.time.time()
            ctx.etime = tc.tf(ctx.eet - ctx._set)

            # Validate output file before proceeding to mux/upload
            out_valid, out_err = await tc.validate_output_file(ctx.out, ctx.dl, ctx.input_duration, **_picture_validation(ctx))
            if not out_valid:
                return await invalid_output(ctx, out_err)

            if (ctx.policies["auto_quality_check"] or ctx.policies.get("quality_guard_enabled")) and not ctx.smart_remuxed:
                async def retry_quality(args, candidate):
                    args = await _admit_av1_quality_candidate(ctx, args, profile)
                    if args is None:
                        return False
                    await tc.asyncio.to_thread(record_checkpoint, ctx.queue_id, "ENCODED", pass_index=ctx._pass_idx, out_path=ctx.out,
                                      dl_path=ctx.dl, template_hash=ctx._tpl_hash, batch_select=tc.einfo.select,
                                      source_name=ctx.name, extra={"decisions": ctx.decisions})
                    # Check again after checkpoint I/O. Optional candidates
                    # must not put the only retained valid output at risk.
                    args = await _admit_av1_quality_candidate(ctx, args, profile)
                    if args is None:
                        return False
                    with _bind_runtime_hooks(ctx, out_path=candidate):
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
                        and not ctx.decisions.get("quality_retry_skipped")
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
                    if ctx.decisions.get("quality_retry"):
                        ctx.eet = tc.time.time()
                        ctx.etime = tc.tf(ctx.eet - ctx._set)
                except quality_utils.QualityComparisonTimeout as quality_err:
                    # Expected bounded deadline: retain the valid artifact and
                    # log only sanitized progress, not a cancellation traceback.
                    tc.LOGS.warning("Optional quality comparison incomplete: %s", quality_err)
                except Exception as quality_err:  # noqa: BLE001 - isolate optional analysis from primary upload
                    tc.LOGS.exception("Optional quality analysis skipped: %s", quality_err)
                finalize_quality_warning(ctx.decisions, ctx.policies)
                if ctx.decisions.pop("retry_cancelled", False):
                    await tc.retire_job(ctx)
                    if (
                        ctx.out
                        and not ctx.kept_original_path
                        and (not ctx.dl or tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl))
                    ):
                        await tc.asyncio.to_thread(tc.s_remove, ctx.out)
                    return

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
        if ctx.policies.get("metadata_strip_spam_tags") or ctx.policies.get("auto_generate_chapters_min_duration"):
            from bot.utils.highlight_preview import probe_local_media

            try:
                mux_profile = await probe_local_media(ctx.o_out, chapters=True)
            except (ValueError, OSError, RuntimeError, TimeoutError):
                mux_profile = None
            cmd = await _prepare_output_metadata(
                ctx, cmd, mux_profile, scratch, output=ctx._out, duration=ctx.input_duration,
            )
        if isinstance(cmd, list) and "-an" in cmd:
            ctx.decisions["strip_audio"] = True
            ctx.decisions["need_audio"] = False
        with _bind_runtime_hooks(ctx, source_path=ctx.o_out, out_path=ctx._out):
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
                try:
                    await ctx.encode.callback(ctx.o_out, ctx._out, ctx.msg_t, ctx.sender_id, stime=smt, text="Muxing…")
                except Exception as _mux_cb_err:
                    tc.LOGS.debug(f"[thing] Muxing callback UI error (non-fatal): {_mux_cb_err}")
                stderr = (await ctx.encode.await_completion())[1]
            except BaseException:
                await ctx.encode.abort_unawaited()
                raise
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
            if not ctx.encode.is_cancelled:
                await tc.record_failure(
                    ctx.queue_id,
                    ctx.name,
                    mux_err_detail or f"FFmpeg mux exited with code {ctx.encode.process.returncode}",
                    job_val=ctx.job_val,
                    timeline_job_id=ctx._id,
                    err_type=mux_err_type or "MUX_ERROR",
                )
                tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
            await tc.retire_job(ctx)
            dl_abs = tc.os.path.abspath(ctx.dl) if ctx.dl else None
            mux_rm = [
                p for p in (ctx.o_out, ctx.out, ctx._out)
                if p and (dl_abs is None or tc.os.path.abspath(p) != dl_abs)
            ]
            if mux_rm:
                await tc.asyncio.to_thread(tc.s_remove, *mux_rm)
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
    qa_checked = False
    if ctx.mux_args is not None:
        qa_checked = True
        final_valid, final_err = await tc.validate_output_file(ctx.out, ctx.dl, ctx.input_duration, **_picture_validation(ctx))
    elif _picture_validation(ctx):
        qa_checked = True
        final_valid, final_err = await tc.validate_output_file(
            ctx.out, ctx.dl, ctx.input_duration, **_picture_validation(ctx)
        )
    else:
        final_valid, final_err = True, None
    if final_valid and ctx.policies["post_encode_sanity_gate"]:
        qa_checked = True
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
        return await invalid_final(ctx, final_err)
    qa_checked_at = tc.time.time() if qa_checked else None
    qa_output = ctx.out if qa_checked else None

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

    from bot.workers.uploaders.receipts import has_receipt_state

    # A matching post-encode checkpoint and receipt must reach delivery
    # settlement, even if the size policy changed since the first attempt.
    # Refusing it here would retire the row and destroy the receipt's output.
    resumed_artifact = bool(
        ctx.resume.stage in ctx.post_encode_stages
        and ctx.resume.output
        and tc.os.path.abspath(ctx.resume.output) == tc.os.path.abspath(ctx.out)
    )
    checkpoint_source_unavailable = resumed_artifact and (ctx._ckpt or {}).get("dl_missing") is True
    saved_size = (ctx._ckpt or {}).get("dl_size") if checkpoint_source_unavailable else None
    saved_size = saved_size if type(saved_size) is int and saved_size > 0 else 0
    receipt_bound = resumed_artifact and (
        ctx.resume.delivered
        or has_receipt_state(ctx._qmeta_job)
        or has_receipt_state(tc._bot.queue_meta.get(ctx.queue_id))
    )
    if not receipt_bound and getattr(tc._bot, "bloat_guard", getattr(tc.conf, "BLOAT_GUARD", False)) and not (
        ctx.kept_original_path and ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl)
    ):
        # dl_missing means the source is missing OR no longer matches its
        # saved stat. Never measure a replacement file as the original.
        if checkpoint_source_unavailable:
            _in_b = saved_size
        else:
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
            tc._record_quiet_job_outcome(ok=False, queue_id=ctx.queue_id, batch=ctx.is_batch, name=ctx.name)
            await tc.retire_job(ctx, force=False)
            if not ctx.kept_original_path and not (ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl)):
                await tc.asyncio.to_thread(tc.s_remove, ctx.out)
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
    _sg_in_b = saved_size if checkpoint_source_unavailable else (
        await tc.asyncio.to_thread(tc.size_of, ctx.dl)
        if (ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl))
        else int((ctx._ckpt or {}).get("dl_size") or 0)
    )
    _sg_out_b = await tc.asyncio.to_thread(tc.size_of, ctx.out) if (ctx.out and await tc.asyncio.to_thread(tc.file_exists, ctx.out)) else 0
    if ctx.kept_original_path and ctx.dl and tc.os.path.abspath(ctx.out) == tc.os.path.abspath(ctx.dl):
        if not ctx.size_guard_note:
            ctx.size_guard_note = "♻️ Kept original (resumed)"
    else:
        _sg_pol = _size_guard_policy(ctx)
        _sg_res = await tc.asyncio.to_thread(
            tc.evaluate_larger_output_policy,
            _sg_in_b,
            _sg_out_b,
            policy=_sg_pol,
            dl_path=ctx.dl,
            out_path=ctx.out,
            min_savings_pct=ctx.policies.get("size_guard_min_savings_pct", 0),
        )
        ctx.size_guard_note = _sg_res.get("note")
        if (
            _sg_res.get("action") == "prefer_smaller_remux" and not ctx.resume.delivered
            and not _size_guard_preserves_transformations(ctx)
            and not ctx.mux_args and not ctx.policies.get("workflow_engine_enabled")
            and not any(ctx.policies.get(key) for key in ("studio_auto_chapters", "studio_track_hygiene"))
            and not any((ctx.hardsub_note, ctx.watermark_note, ctx.hdr_note, ctx.autocrop_note, ctx.loudnorm_note))
            and not ctx.track_policy_note and not tc.peek_effective_job_map(ctx.queue_id, consume_pending=False)
            and not any(ctx.policies.get(key) for key in ("audio_lang_filter", "subtitle_lang_filter"))
            and not any((ctx._qmeta_job or {}).get(key) for key in (
                "web_subtitle", "hardsub", "watermark", "norm", "autocrop", "audio_map", "sub_map",
            ))
        ):
            from .transcode_delivery import try_smaller_remux

            remux_bytes = await try_smaller_remux(ctx.dl, ctx.out, _sg_out_b, ctx.input_duration)
            if remux_bytes:
                _sg_out_b = remux_bytes
                ctx.smart_remuxed = True
                qa_output = None
                ctx.decisions["size_guard_remuxed"] = True
                clear_discarded_quality(ctx.decisions)
                ctx.size_guard_note = "♻️ Delivered a smaller stream copy"
                try:
                    await tc.asyncio.to_thread(
                        record_checkpoint, ctx.queue_id, "ENCODED", pass_index=ctx._pass_idx,
                        dl_path=ctx.dl, out_path=ctx.out, template_hash=ctx._tpl_hash,
                        batch_select=tc.einfo.select, source_name=ctx.name,
                        extra={"decisions": ctx.decisions},
                    )
                except (OSError, RuntimeError, ValueError):
                    pass
        if ctx.size_guard_note:
            ctx.decisions["size_guard_note"] = ctx.size_guard_note
        if _sg_res.get("use_original") and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl):
            if ctx.out and tc.os.path.abspath(ctx.out) != tc.os.path.abspath(ctx.dl):
                await tc.asyncio.to_thread(tc.s_remove, ctx.out)
            ctx.out = ctx.dl
            ctx.file_name = tc.path_split(ctx.out)[1]
            ctx.kept_original_path = True
            clear_discarded_quality(ctx.decisions)
            qa_output = None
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
                    extra={"decisions": ctx.decisions},
                )
            except Exception:
                pass

    if (ctx.policies.get("auto_compare_sheet") and not ctx.kept_original_path
            and ctx.dl and await tc.asyncio.to_thread(tc.file_exists, ctx.dl)):
        try:
            await tc.asyncio.wait_for(
                quality_utils.deliver_compare_sheet(
                    ctx.dl, ctx.out, dict(ctx.decisions, spoiler=bool(ctx._job_spoiler)),
                    tc.pyro, ctx.sender_id, ctx.policies,
                ), 60,
            )
        except (TimeoutError, RuntimeError, ValueError, OSError):
            tc.LOGS.warning("Automatic comparison sheet unavailable.")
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

    # If the larger-output policy substituted the source, do not claim the
    # earlier candidate's validation for a different delivered artifact.
    measured_qa = qa_checked_at if qa_output == ctx.out else None
    await record_calibration(
        ctx, _sg_in_b, _sg_out_b,
        qa_checked_at=measured_qa,
        qa_detail="Final output validation passed" if measured_qa is not None else None,
    )

    return True
