"""Implementation for api overview."""

from __future__ import annotations

from . import api as facade


def _active_control_id(encoder, current):
    """Identify the displayed attempt, not a potentially reused queue slot."""
    if encoder is not None:
        return facade.identity(("encode", facade.media.preview_identity(encoder) or id(encoder)))
    if current is not None and current.stage == "download" and current.job.download:
        return facade.identity(("download", getattr(current, "dashboard_control_id", None) or id(current)))
    return None


def _can_cancel_displayed_job(encoder, current):
    job = getattr(current, "job", None)
    qid = getattr(job, "queue_id", None)
    if qid is None or qid != facade.einfo.queue_id:
        return False
    if encoder is None:
        return current.stage == "download" and bool(getattr(job, "download", None))
    if current.stage != "encode":
        return False
    owner_id = getattr(job, "_id", None)
    return getattr(job, "encode", None) is encoder or (
        bool(owner_id) and getattr(encoder, "enc_id", None) == str(owner_id)
    )


def _encode_stage_meta(encoder, current):
    """Display the resolved job recipe and actual command, never live settings."""
    name = None
    job = getattr(current, "job", None)
    owner_id = getattr(job, "_id", None)
    if current and current.stage == "encode" and (
        getattr(job, "encode", None) is encoder
        or (owner_id and getattr(encoder, "enc_id", None) == str(owner_id))
    ):
        # Captured when the job resolved its template; changing a preset or
        # queue entry while FFmpeg runs must not rewrite the displayed recipe.
        name = getattr(job, "_job_preset_name", None)
    actual_codec = getattr(encoder, "dashboard_output_codec", None)
    # Manual commands and unrecognized output codecs remain unknown rather
    # than borrowing metadata from an unrelated queued or global preset.
    return name if isinstance(name, str) and name else None, actual_codec or None


def _encode_display_name(encoder, current):
    """Use the matching job's logical name, not an unrelated queue entry or full path."""
    enc_id = getattr(encoder, "enc_id", None)
    if current and current.stage == "encode" and enc_id and enc_id == getattr(current.job, "_id", None):
        logical = facade.display_basename(getattr(current.job, "name", None))
        if logical:
            return logical
    return facade.display_basename(getattr(encoder, "_input_file", None))


def _av1_fallback_summary(encoder, current, actual_codec):
    """Expose only fixed rejection labels for the matching running HEVC trial."""
    if encoder is None or actual_codec != "libx265" or not current or current.stage != "encode":
        return None
    job = getattr(current, "job", None)
    owner_id = getattr(job, "_id", None)
    if not owner_id or getattr(encoder, "enc_id", None) != owner_id:
        return None
    decisions = getattr(job, "decisions", None)
    if not isinstance(decisions, dict) or decisions.get("av1_trial_choice") != "hevc":
        return None
    fallback = decisions.get("av1_trial_fallback")
    if fallback not in ("source_not_qualified", "ladder", "late_recipe_not_qualified"):
        return None
    result = {"fallback": fallback}
    reason = decisions.get("av1_trial_rejection")
    if fallback == "source_not_qualified" and reason in (
        "profile_unavailable", "geometry", "codec", "pixel_format_or_depth", "frame_rate",
        "nominal_frame_rate", "rotation", "hdr", "field_order", "aspect_ratio",
        "stream_layout_or_recipe", "cadence_scope",
    ):
        result["reason"] = reason
    return result


def _nsfw_scan_summary(encoder, current):
    """Expose only bounded status from the matching encode job's decisions."""
    enc_id = getattr(encoder, "enc_id", None)
    if not (current and current.stage == "encode" and enc_id and enc_id == getattr(current.job, "_id", None)):
        return None
    decisions = getattr(current.job, "decisions", None)
    scan = decisions.get("nsfw_scan") if isinstance(decisions, dict) else None
    if not isinstance(scan, dict):
        return None
    status, mode = scan.get("status"), scan.get("mode")
    if status not in ("flagged", "no_flag", "metadata_flag", "skipped", "unavailable"):
        return None
    if mode not in ("balanced", "thorough"):
        return None
    result = {"status": status, "mode": mode}
    reason = scan.get("reason")
    if reason in ("memory", "busy", "cooldown", "source", "runtime", "allocation", "unsupported", "incomplete", "no_frames", "invalid"):
        result["reason"] = reason
    samples = scan.get("samples")
    planned = scan.get("planned")
    maximum = 8 if mode == "balanced" else 16
    zero_incomplete = (type(samples) is int and samples == 0 and status == "unavailable"
                       and reason == "incomplete" and type(planned) is int and 1 <= planned <= maximum)
    if type(samples) is int and (1 <= samples <= 16 or zero_incomplete):
        result["samples"] = samples
        if status in ("flagged", "unavailable") and type(planned) is int and samples < planned <= maximum:
            result["planned"] = planned
    return result


def _dashboard_memory():
    """Do not turn an unavailable memory observation into a false zero."""
    try:
        return facade.read_container_memory()
    except (OSError, facade.psutil.Error):
        # This fallback is only for dashboard presentation. Admission and
        # resource guard code must continue to use their own memory readings.
        return dict.fromkeys(
            ("used_bytes", "limit_bytes", "free_bytes", "pct")
        ) | {"source": "unavailable"}


def _dashboard_disk():
    """Show separate media mounts without exposing paths or counting a volume twice."""
    try:
        disk = facade.os_utils.disk_usage_metrics(facade.shutil.disk_usage("."))
    except OSError:
        # A transient statvfs failure should not hide the active pipeline,
        # queue or memory telemetry. Keep independently readable mounts.
        disk = dict.fromkeys(("used_bytes", "limit_bytes", "free_bytes", "pct"))
    disk["volumes"] = facade.os_utils.separate_media_volumes(
        stat_fn=facade.os.stat, disk_usage_fn=facade.shutil.disk_usage
    )
    return disk


def _transfer_wait_state(slot):
    """Distinguish the first callback from an expired sample of the same owner."""
    if slot is None or getattr(slot, "closed", False):
        return {}
    return {"transfer_state": "stale" if getattr(slot, "sample", None) is not None else "waiting"}


def _compatible_expected_bytes(sample, expected):
    """Only show a fallback size if it can still describe this owned sample."""
    current = sample.get("current_bytes")
    return type(expected) is int and expected > 0 and (current is None or (type(current) is int and 0 <= current <= expected))


def _prefetch_dashboard_sample():
    owned = facade.dashboard_prefetch_context()
    if owned is None:
        return facade.latest("prefetch")
    slot, expected_bytes = owned
    fresh = facade.latest("prefetch", slot=slot)
    # A scheduled lookahead may wait on memory, Telegram or the first
    # progress callback. Old samples cannot represent the new owner's work.
    sample = dict(fresh) if fresh is not None else {"progress": None, **facade._transfer_wait_state(slot)}
    if not sample.get("display_name") and slot.display_name:
        sample["display_name"] = slot.display_name
    if sample.get("total_bytes") is None and facade._compatible_expected_bytes(sample, expected_bytes):
        sample["total_bytes"] = expected_bytes
    return sample


def overview():
    disk = facade._dashboard_disk()
    history = facade.dashboard_history_snapshot()
    records = history["records"]
    daily_meta = history.get("daily")
    daily_hist = history.get("daily_history")
    daily = facade.ops.overview_daily_series(records, daily_meta, daily_history=daily_hist)
    today_info = facade.ops.today_summary(
        records, daily_meta, daily_history=daily_hist, today_bucket=daily[-1]
    )
    current = facade.job_control.active
    downloading = bool(current and current.stage == "download" and current.job.download)
    download_slot = (
        getattr(current.job.download, "dashboard_progress", None)
        if current and current.stage == "download"
        else None
    )
    # Only a real owned downloader explicitly participating in dashboard
    # progress can supply an early label. Legacy slotless identities stay private.
    download_name = (
        facade.display_basename(getattr(current.job.download, "file_name", None))
        if downloading and download_slot is not None and not getattr(download_slot, "closed", False)
        else None
    )
    # Once the foreground worker has entered another stage, its retained
    # download sample must not mask the concurrently active prefetch.
    foreground_download = (
        facade.latest("download", slot=download_slot)
        if current is None or current.stage == "download"
        else None
    )
    download_total = None
    if downloading and download_slot is not None and not getattr(download_slot, "closed", False):
        expected_bytes = getattr(download_slot, "expected_bytes", None)
        if type(expected_bytes) is int and expected_bytes > 0:
            download_total = expected_bytes
    if downloading and foreground_download is not None and download_name and not foreground_download.get("display_name"):
        foreground_download = dict(foreground_download, display_name=download_name)
    if foreground_download is not None and foreground_download.get("total_bytes") is None and facade._compatible_expected_bytes(foreground_download, download_total):
        foreground_download = dict(foreground_download, total_bytes=download_total)
    prefetch_download = facade._prefetch_dashboard_sample() if foreground_download is None else None
    # A two-second completed standalone sample is useful only when it is not
    # masking a genuinely active prefetch. Keep an active job's own slot first.
    if current is None and foreground_download is not None and foreground_download.get("progress") == 100:
        candidate = facade._prefetch_dashboard_sample()
        if candidate is not None and candidate.get("progress") != 100:
            foreground_download = None
            prefetch_download = candidate
    displayed_download = (
        dict(foreground_download, transfer_kind="foreground") if foreground_download is not None
        else dict(prefetch_download, transfer_kind="prefetch") if prefetch_download is not None
        else None
    )
    if displayed_download is None and downloading:
        # A job can be acquiring its source before the first progress callback.
        displayed_download = {"transfer_kind": "foreground", "progress": None, **facade._transfer_wait_state(download_slot)}
        if download_name:
            displayed_download["display_name"] = download_name
        if download_total is not None:
            displayed_download["total_bytes"] = download_total
    stages = {
        "download": displayed_download,
        "encode": None,
        "upload": facade.latest("upload"),
    }
    upload_ctx, upload_slot = facade.upload_pipeline.dashboard_upload_context()
    upload_category = getattr(upload_ctx, "content_category", None)
    if upload_ctx is None:
        upload_ctx, upload_slot = facade.job_control.dashboard_inline_upload_context()
        decisions = getattr(upload_ctx, "decisions", None)
        if isinstance(decisions, dict):
            upload_category = decisions.get("category")
    # Reuse a single active preset snapshot for the global and live cards.
    active_pre = facade.ops.active_preset_info()
    if upload_ctx is not None:
        owned = facade.latest("upload", slot=upload_slot) if upload_slot is not None else None
        stages["upload"] = dict(owned) if owned is not None else {"progress": None, **facade._transfer_wait_state(upload_slot)}
        stages["upload"].pop("category", None)
        # The owning coordinator explicitly opts in with the actual part/file.
        # Never infer a name from a private context or an unnamed legacy slot.
        if not stages["upload"].get("display_name") and upload_slot is not None and not getattr(upload_slot, "closed", False):
            upload_name = facade.display_basename(getattr(upload_slot, "display_name", None))
            if upload_name:
                stages["upload"]["display_name"] = upload_name
        if stages["upload"].get("total_bytes") is None and upload_slot is not None and not getattr(upload_slot, "closed", False):
            expected_bytes = getattr(upload_slot, "expected_bytes", None)
            if facade._compatible_expected_bytes(stages["upload"], expected_bytes):
                stages["upload"]["total_bytes"] = expected_bytes
        if upload_category == "nsfw":
            stages["upload"]["category"] = "nsfw"
    displayed_encoder = None
    for encoder in facade.get_all_active_encoders():
        displayed_encoder = encoder
        state = encoder._progress_state
        elapsed = state.get_processed_seconds()
        duration = encoder._total_duration
        preset_name, codec = facade._encode_stage_meta(encoder, current)
        elapsed_num = facade.ops._finite_float(elapsed)
        duration_num = facade.ops._finite_float(duration)
        fraction = None
        percent = None
        if elapsed_num is not None and duration_num and duration_num > 0:
            fraction = min(1.0, max(0.0, elapsed_num / duration_num))
            percent = 100.0 if fraction == 1.0 else min(99.9, round(fraction * 100, 1))
        stages["encode"] = {
            "progress": percent,
            "speed": state.speed_str,
            "eta": encoder._compute_eta_seconds(
                elapsed, encoder._get_active_elapsed_seconds()
            ),
            "name": facade._encode_display_name(encoder, current),
            "preset": preset_name,
            "codec": codec,
            "category": "nsfw" if getattr(encoder, "content_category", None) == "nsfw" else None,
        }
        row = stages["encode"]
        metrics = getattr(getattr(encoder, "ram_governor", None), "metrics", None)
        if isinstance(metrics, dict):
            row["ram"] = metrics.copy()
        scan = facade._nsfw_scan_summary(encoder, current)
        if scan is not None:
            row["nsfw_scan"] = scan
        fallback = _av1_fallback_summary(encoder, current, codec)
        if fallback is not None:
            row["av1_trial"] = fallback
        estimate = getattr(state, "estimated_output_bytes", None)
        projected_bytes = estimate(duration_num) if callable(estimate) else None
        projected_mb = (
            round(projected_bytes / 1048576, 2)
            if type(projected_bytes) is int and projected_bytes > 0 else None
        )
        row.update(
            stage="encode", progress_pct=row["progress"], fps=facade.ops._finite_float(getattr(state, "fps", None)),
            preview_id=facade.media.preview_identity(encoder),
            bitrate=getattr(state, "bitrate", None), eta_seconds=row["eta"],
            elapsed_seconds=round(encoder._get_active_elapsed_seconds()),
            processed_seconds=round(max(0.0, elapsed_num), 1) if elapsed_num is not None else None,
            duration_seconds=round(duration_num, 1) if duration_num and duration_num > 0 else None,
            is_paused=bool(getattr(encoder, "_is_paused", False)),
            input_mb=round((getattr(encoder, "_input_bytes", 0) or 0) / 1048576, 2) or None,
            est_output_mb=projected_mb,
        )
        break
    active = stages["encode"]
    decisions = getattr(current.job, "decisions", None) if current else None
    active_category = (active or {}).get("category")
    if not active and isinstance(decisions, dict) and decisions.get("category") == "nsfw":
        active_category = "nsfw"
    if not active and downloading:
        transfer = dict(foreground_download) if foreground_download is not None else facade._transfer_wait_state(download_slot)
        if transfer.get("total_bytes") is None and facade._compatible_expected_bytes(transfer, download_total):
            transfer["total_bytes"] = download_total
        # A legacy restored metadata row can be opaque. Its preset is
        # unknown, but the actual transfer and other dashboard data remain valid.
        meta_map = getattr(facade._bot, "queue_meta", None)
        row = meta_map.get(current.job.queue_id) if isinstance(meta_map, dict) else None
        preset = row.get("preset") if isinstance(row, dict) else None
        active = dict(transfer, stage="download",
                      progress_pct=transfer.get("progress"), eta_seconds=transfer.get("eta"),
                      elapsed_seconds=int(facade.time.time() - (current.job.sdt or facade.time.time())),
                      speed=transfer.get("speed"),
                      preset=preset if isinstance(preset, str) else None,
                      is_paused=False, fps=None, bitrate=None, input_mb=None, est_output_mb=None)
        if download_name and not active.get("display_name"):
            active["display_name"] = download_name
    if active:
        active["id"] = facade._active_control_id(displayed_encoder, current)
        active["can_cancel"] = facade._can_cancel_displayed_job(displayed_encoder, current)
    ready_sizes = [size for qid, size in facade.dashboard_ready_sizes().items() if qid in facade._bot.queue]
    from bot.utils import encode_ram_state
    from bot.utils.db_utils import unhydrated_queue_stores
    from bot.utils.disk_governor import minimum_free_gib
    from bot.utils.drain_state import drain_status
    from bot.utils.host_circuit_breaker import breaker
    from bot.utils.telemetry import read_container_cpu_percent

    return {
        "cpu_pct": read_container_cpu_percent(),
        "circuits": breaker.snapshot(),
        "governor": encode_ram_state.overlap_state(),
        "oom_cooldown_s": encode_ram_state.cooldown(),
        "memory": facade._dashboard_memory(),
        "disk": disk,
        "paused": bool(facade._bot.paused),
        "draining": facade._bot.draining,
        "drain_state": drain_status(),
        "disk_min_free_mb": round(minimum_free_gib() * 1024),
        "pause_after_current": bool(getattr(facade._bot, "pause_after_current", False)),
        "queue_length": len(facade._bot.queue),
        "queue_unhydrated_stores": unhydrated_queue_stores(),
        "prefetch_ready": {"count": len(ready_sizes), "bytes": sum(ready_sizes)},
        "daily_saved_bytes": today_info["saved_bytes"],
        "today": today_info,
        "daily": daily,
        "active_preset": {
            "name": active_pre["name"],
            "summary": active_pre["summary"],
        },
        "quarantine_count": facade.quarantine_utils.held_count(),
        "error_ring_count": len(facade.log_utils.get_recent_error_logs(limit=100)),
        "uptime_seconds": round(max(0.0, facade.time.time() - facade.botStartTime), 1),
        "stages": stages,
        "preflight": facade.nsfw_visual.scan_status(),
        "active_job": active,
        "active_category": active_category,
        "has_saved_comparison": facade.media.comparison is not None,
    }
