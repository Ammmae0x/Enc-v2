"""Read-only projections and validated operations shared with Telegram controls."""

import asyncio
import copy
import hashlib
import json
import os
import re
import shutil
import time
from urllib.parse import urlsplit

import psutil
from aiohttp import web

from bot import batch_lock, botStartTime, queue_lock
from bot.config import _bot, conf
from bot.utils import (
    intel_settings,
    log_utils,
    nsfw_visual,
    os_utils,
    preset_utils,
    quarantine_utils,
)
from bot.utils.batch_utils import clean_batch
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.db_utils import save2db, save2db_queue_and_batches
from bot.utils.history_utils import (
    _coerce_nonneg_float,
    _coerce_nonneg_int,
    dashboard_history_snapshot,
    history_records_snapshot,
)
from bot.utils.preset_utils import list_preset_names, load_presets
from bot.utils.queue_query import queue_item_size_bytes
from bot.utils.queue_utils import (
    bump_queue_version,
    get_protected_qids,
    is_any_stage_active,
)
from bot.utils.telemetry import read_container_memory
from bot.workers.auto import job_control
from bot.workers.auto.pipeline import upload_pipeline
from bot.workers.downloaders.dl_helpers import (
    dashboard_prefetch_context,
    dashboard_ready_file,
    dashboard_ready_sizes,
)
from bot.workers.encoders.encode import get_all_active_encoders
from bot.workers.handlers import queue, settings

from . import intake, media, ops
from .ops import APIError, build_gzip_backup
from .progress import display_basename, latest

__all__ = [
    "EDITABLE",
    "EXTRA",
    "HISTORY_KEYS",
    "APIError",
    "apply_changes",
    "build_gzip_backup",
    "change",
    "current_settings",
    "identity",
    "overview",
    "queue_action",
    "snapshot",
]

HISTORY_KEYS = (
    "name",
    "preset",
    "codec",
    "category",
    "timestamp",
    "input_bytes",
    "output_bytes",
    "saved_pct",
    "ssim",
    "psnr",
    "crf",
    "media_seconds",
    "encode_seconds",
    "remuxed",
    "fallback",
    "quality_retry",
    "quality_below_threshold",
)
EXTRA = {
    "quiet_mode",
    "smart_remux",
    "bloat_guard",
    "auto_sheet",
    "auto_sample",
    "hw_sw_fallback",
    "auto_crop",
}
EDITABLE = (set(intel_settings.DEFAULTS) - {"classifier_overrides"}) | EXTRA


def _active_control_id(encoder, current):
    """Identify the displayed attempt, not a potentially reused queue slot."""
    if encoder is not None:
        return identity(("encode", media.preview_identity(encoder) or id(encoder)))
    if current is not None and current.stage == "download" and current.job.download:
        return identity(("download", getattr(current, "dashboard_control_id", None) or id(current)))
    return None


def _can_cancel_displayed_job(encoder, current):
    job = getattr(current, "job", None)
    qid = getattr(job, "queue_id", None)
    if qid is None or qid != einfo.queue_id:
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
        logical = display_basename(getattr(current.job, "name", None))
        if logical:
            return logical
    return display_basename(getattr(encoder, "_input_file", None))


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
    if type(samples) is int and 1 <= samples <= 16:
        result["samples"] = samples
        planned = scan.get("planned")
        maximum = 8 if mode == "balanced" else 16
        if status in ("flagged", "unavailable") and type(planned) is int and samples < planned <= maximum:
            result["planned"] = planned
    return result


def _dashboard_memory():
    """Do not turn an unavailable memory observation into a false zero."""
    try:
        return read_container_memory()
    except (OSError, psutil.Error):
        # This fallback is only for dashboard presentation. Admission and
        # resource guard code must continue to use their own memory readings.
        return dict.fromkeys(
            ("used_bytes", "limit_bytes", "free_bytes", "pct")
        ) | {"source": "unavailable"}


def _dashboard_disk():
    """Show separate media mounts without exposing paths or counting a volume twice."""
    try:
        disk = os_utils.disk_usage_metrics(shutil.disk_usage("."))
    except OSError:
        # A transient statvfs failure should not hide the active pipeline,
        # queue or memory telemetry. Keep independently readable mounts.
        disk = dict.fromkeys(("used_bytes", "limit_bytes", "free_bytes", "pct"))
    disk["volumes"] = os_utils.separate_media_volumes(
        stat_fn=os.stat, disk_usage_fn=shutil.disk_usage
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
    owned = dashboard_prefetch_context()
    if owned is None:
        return latest("prefetch")
    slot, expected_bytes = owned
    fresh = latest("prefetch", slot=slot)
    # A scheduled lookahead may wait on memory, Telegram or the first
    # progress callback. Old samples cannot represent the new owner's work.
    sample = dict(fresh) if fresh is not None else {"progress": None, **_transfer_wait_state(slot)}
    if not sample.get("display_name") and slot.display_name:
        sample["display_name"] = slot.display_name
    if sample.get("total_bytes") is None and _compatible_expected_bytes(sample, expected_bytes):
        sample["total_bytes"] = expected_bytes
    return sample


def overview():
    disk = _dashboard_disk()
    history = dashboard_history_snapshot()
    records = history["records"]
    daily_meta = history.get("daily")
    daily_hist = history.get("daily_history")
    daily = ops.overview_daily_series(records, daily_meta, daily_history=daily_hist)
    today_info = ops.today_summary(
        records, daily_meta, daily_history=daily_hist, today_bucket=daily[-1]
    )
    current = job_control.active
    downloading = bool(current and current.stage == "download" and current.job.download)
    download_slot = (
        getattr(current.job.download, "dashboard_progress", None)
        if current and current.stage == "download"
        else None
    )
    # Only a real owned downloader explicitly participating in dashboard
    # progress can supply an early label. Legacy slotless identities stay private.
    download_name = (
        display_basename(getattr(current.job.download, "file_name", None))
        if downloading and download_slot is not None and not getattr(download_slot, "closed", False)
        else None
    )
    # Once the foreground worker has entered another stage, its retained
    # download sample must not mask the concurrently active prefetch.
    foreground_download = (
        latest("download", slot=download_slot)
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
    if foreground_download is not None and foreground_download.get("total_bytes") is None and _compatible_expected_bytes(foreground_download, download_total):
        foreground_download = dict(foreground_download, total_bytes=download_total)
    prefetch_download = _prefetch_dashboard_sample() if foreground_download is None else None
    # A two-second completed standalone sample is useful only when it is not
    # masking a genuinely active prefetch. Keep an active job's own slot first.
    if current is None and foreground_download is not None and foreground_download.get("progress") == 100:
        candidate = _prefetch_dashboard_sample()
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
        displayed_download = {"transfer_kind": "foreground", "progress": None, **_transfer_wait_state(download_slot)}
        if download_name:
            displayed_download["display_name"] = download_name
        if download_total is not None:
            displayed_download["total_bytes"] = download_total
    stages = {
        "download": displayed_download,
        "encode": None,
        "upload": latest("upload"),
    }
    upload_ctx, upload_slot = upload_pipeline.dashboard_upload_context()
    upload_category = getattr(upload_ctx, "content_category", None)
    if upload_ctx is None:
        upload_ctx, upload_slot = job_control.dashboard_inline_upload_context()
        decisions = getattr(upload_ctx, "decisions", None)
        if isinstance(decisions, dict):
            upload_category = decisions.get("category")
    # Reuse a single active preset snapshot for the global and live cards.
    active_pre = ops.active_preset_info()
    if upload_ctx is not None:
        owned = latest("upload", slot=upload_slot) if upload_slot is not None else None
        stages["upload"] = dict(owned) if owned is not None else {"progress": None, **_transfer_wait_state(upload_slot)}
        stages["upload"].pop("category", None)
        # The owning coordinator explicitly opts in with the actual part/file.
        # Never infer a name from a private context or an unnamed legacy slot.
        if not stages["upload"].get("display_name") and upload_slot is not None and not getattr(upload_slot, "closed", False):
            upload_name = display_basename(getattr(upload_slot, "display_name", None))
            if upload_name:
                stages["upload"]["display_name"] = upload_name
        if stages["upload"].get("total_bytes") is None and upload_slot is not None and not getattr(upload_slot, "closed", False):
            expected_bytes = getattr(upload_slot, "expected_bytes", None)
            if _compatible_expected_bytes(stages["upload"], expected_bytes):
                stages["upload"]["total_bytes"] = expected_bytes
        if upload_category == "nsfw":
            stages["upload"]["category"] = "nsfw"
    displayed_encoder = None
    for encoder in get_all_active_encoders():
        displayed_encoder = encoder
        state = encoder._progress_state
        elapsed = state.get_processed_seconds()
        duration = encoder._total_duration
        preset_name, codec = _encode_stage_meta(encoder, current)
        elapsed_num = ops._finite_float(elapsed)
        duration_num = ops._finite_float(duration)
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
            "name": _encode_display_name(encoder, current),
            "preset": preset_name,
            "codec": codec,
            "category": "nsfw" if getattr(encoder, "content_category", None) == "nsfw" else None,
        }
        row = stages["encode"]
        scan = _nsfw_scan_summary(encoder, current)
        if scan is not None:
            row["nsfw_scan"] = scan
        estimate = getattr(state, "estimated_output_bytes", None)
        projected_bytes = estimate(duration_num) if callable(estimate) else None
        projected_mb = (
            round(projected_bytes / 1048576, 2)
            if type(projected_bytes) is int and projected_bytes > 0 else None
        )
        row.update(
            stage="encode", progress_pct=row["progress"], fps=ops._finite_float(getattr(state, "fps", None)),
            preview_id=media.preview_identity(encoder),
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
        transfer = dict(foreground_download) if foreground_download is not None else _transfer_wait_state(download_slot)
        if transfer.get("total_bytes") is None and _compatible_expected_bytes(transfer, download_total):
            transfer["total_bytes"] = download_total
        active = dict(transfer, stage="download",
                      progress_pct=transfer.get("progress"), eta_seconds=transfer.get("eta"),
                      elapsed_seconds=int(time.time() - (current.job.sdt or time.time())),
                      speed=transfer.get("speed"),
                      preset=(_bot.queue_meta.get(current.job.queue_id) or {}).get("preset"),
                      is_paused=False, fps=None, bitrate=None, input_mb=None, est_output_mb=None)
        if download_name and not active.get("display_name"):
            active["display_name"] = download_name
    if active:
        active["id"] = _active_control_id(displayed_encoder, current)
        active["can_cancel"] = _can_cancel_displayed_job(displayed_encoder, current)
    ready_sizes = [size for qid, size in dashboard_ready_sizes().items() if qid in _bot.queue]
    return {
        "memory": _dashboard_memory(),
        "disk": disk,
        "paused": bool(_bot.paused),
        "draining": _bot.draining,
        "pause_after_current": bool(getattr(_bot, "pause_after_current", False)),
        "queue_length": len(_bot.queue),
        "prefetch_ready": {"count": len(ready_sizes), "bytes": sum(ready_sizes)},
        "daily_saved_bytes": today_info["saved_bytes"],
        "today": today_info,
        "daily": daily,
        "active_preset": {
            "name": active_pre["name"],
            "summary": active_pre["summary"],
        },
        "quarantine_count": len(quarantine_utils.held_rows()),
        "error_ring_count": len(log_utils.get_recent_error_logs(limit=100)),
        "uptime_seconds": round(max(0.0, time.time() - botStartTime), 1),
        "stages": stages,
        "preflight": nsfw_visual.scan_status(),
        "active_job": active,
        "active_category": active_category,
        "has_saved_comparison": media.comparison is not None,
    }


def identity(qid):
    return hashlib.sha256(repr(qid).encode()).hexdigest()[:24]


def current_settings():
    values = settings.snapshot_runtime_settings()
    return {key: values[key] for key in sorted(EDITABLE)}


def _queue_source_host(uri):
    """Display a DNS-style site label, not an address, path or credential."""
    if not isinstance(uri, str) or len(uri) > 16384:
        return None
    try:
        parsed = urlsplit(uri.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return None
    host = host.removeprefix("www.")
    labels = host.split(".")
    if (
        len(host) > 253 or len(labels) < 2
        or not any(ch.isalpha() for ch in labels[-1])
        or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
    ):
        return None
    return host


def _queue_source_view(value, meta):
    """Identify the persisted queue source without opening or resolving it."""
    options = value[2] if len(value) > 2 and isinstance(value[2], (list, tuple)) else ()
    mode = options[2] if len(options) > 2 and isinstance(options[2], (list, tuple)) else ()
    backend = mode[0].strip().lower() if mode and isinstance(mode[0], str) else ""
    source = options[4] if len(options) > 4 and isinstance(options[4], (list, tuple)) else ()
    uri = source[1] if len(source) > 1 and isinstance(source[1], str) else ""
    if backend in ("tg", "telegram"):
        return {"source_kind": "telegram", "source_host": None}
    link = uri.strip().lower()
    if link.startswith(("https://", "http://")):
        # A previously recorded canonical website URL can identify the site
        # rather than an opaque delivery CDN. Never expose that URL itself.
        canonical = _queue_source_host(meta.get("yt_url")) if backend == "yt-dlp" else None
        return {"source_kind": "website", "source_host": canonical or _queue_source_host(uri)}
    if link.startswith("magnet:"):
        return {"source_kind": "torrent", "source_host": None}
    return {"source_kind": "unknown", "source_host": None}


def _queue_item_view(position, qid, value, protected, stages, cached_bytes=None):
    meta = _bot.queue_meta.get(qid)
    if not isinstance(meta, dict):
        meta = {}
    return {
        "position": position,
        **_queue_source_view(value, meta),
        "target_size": meta.get("target_size"),
        "spoiler": meta.get("spoiler"),
        "audio_map": meta.get("audio_map"),
        "sub_map": meta.get("sub_map"),
        "subtitle_mode": meta.get("subtitle_mode"),
        "auto_sub_mode": meta.get("auto_sub_mode"),
        "auto_sub_profile": meta.get("auto_sub_profile"),
        "rename": value[2][3]
        if len(value) > 2 and isinstance(value[2], (list, tuple)) and len(value[2]) > 3
        else meta.get("rename"),
        "id": identity(qid),
        "name": value[0],
        "active": qid in protected,
        "stage": stages.get(qid, "reserved" if qid in protected else "queued"),
        "preset": meta.get("preset"),
        "priority": meta.get("priority", 1),
        "size_bytes": queue_item_size_bytes(meta) or None,
        "cached_bytes": cached_bytes,
        "media_seconds": _coerce_nonneg_float(meta.get("media_seconds")) or None,
        "category": meta.get("category"),
        "target_size_label": meta.get("target_size_label"),
        "codec": meta.get("vcodec") or meta.get("codec"),
        "height": _coerce_nonneg_int(meta.get("height")) or None,
        "ladder": list(meta["ladder"])
        if isinstance(meta.get("ladder"), list)
        else None,
    }


async def inspect_queue_job(query):
    from bot.utils.media_profile import (
        build_media_inspection,
        build_queue_meta_inspection,
    )

    job_id = str(query.get("id") or "").strip()
    if not job_id:
        raise APIError("Job id is required", 400)

    async with queue_lock:
        found = next(
            ((k, v) for k, v in _bot.queue.items() if identity(k) == job_id),
            None,
        )
        if found is None:
            raise APIError("Queue job not found", 404)
        qid, entry = found
        name = str(entry[0]) if isinstance(entry, (list, tuple)) and entry else "media"
        meta = dict(_bot.queue_meta.get(qid) or {})
        basename = os.path.basename(name)

        def name_is_ambiguous():
            return any(
                other_id != qid and isinstance(other, (list, tuple)) and other
                and os.path.basename(str(other[0])) == basename
                for other_id, other in _bot.queue.items()
            )

        ambiguous_name = name_is_ambiguous()

    active_pre = await asyncio.to_thread(ops.active_preset_info)
    preset_name = meta.get("preset") or active_pre["name"]
    preset_summary = active_pre["summary"]
    if preset_name:
        p_entry = await asyncio.to_thread(preset_utils.get_preset, preset_name)
        if p_entry:
            preset_summary = p_entry["summary"]

    local_path = None
    running = job_control.active
    running_job = getattr(running, "job", None)
    owned_id = (
        str(getattr(running_job, "_id", "") or "")
        if getattr(running_job, "queue_id", None) == qid else ""
    )
    # Prefer an exact queue/encoder owner over a display filename: a batch
    # may rename the staged file, and two queued videos may share a basename.
    for enc in get_all_active_encoders():
        in_f = getattr(enc, "_input_file", None)
        if not in_f:
            continue
        if owned_id and getattr(enc, "enc_id", None) == owned_id:
            if await asyncio.to_thread(os.path.isfile, str(in_f)):
                if job_control.active is running and getattr(enc, "_input_file", None) == in_f:
                    local_path = str(in_f)
                    break
                ambiguous_name = True
        elif os.path.basename(str(in_f)) == basename:
            # The staged name can refer to a different or unknown owner.
            ambiguous_name = True

    cached_source = None
    if local_path is None:
        # A verified queue receipt is stronger evidence than a basename, even
        # when several queued videos share a filename.
        cached_source = await asyncio.to_thread(dashboard_ready_file, qid)
        if cached_source is not None:
            async with queue_lock:
                if _bot.queue.get(qid) is entry:
                    local_path = cached_source[0]
                else:
                    cached_source = None

    if local_path is None and not ambiguous_name:
        try:
            cand = await asyncio.to_thread(os_utils.safe_join_under, "downloads", name)
            if cand and await asyncio.to_thread(os.path.isfile, cand):
                # Preset lookup and the file check yielded to the queue worker;
                # the original name-based candidate could now be ambiguous.
                async with queue_lock:
                    current_entry = _bot.queue.get(qid)
                    if (
                        current_entry is entry and current_entry
                        and str(current_entry[0]) == name and not name_is_ambiguous()
                    ):
                        local_path = cand
        except (OSError, ValueError):
            local_path = None

    async def source_unchanged(before):
        if cached_source is None:
            return await asyncio.to_thread(media._file_fingerprint, local_path) == before
        current = await asyncio.to_thread(dashboard_ready_file, qid)
        if (
            current is None or current[:2] != cached_source[:2]
            or current[2] is not cached_source[2]
        ):
            return False
        async with queue_lock:
            return _bot.queue.get(qid) is entry

    probed = False
    if local_path:
        before = cached_source[1] if cached_source is not None else await asyncio.to_thread(media._file_fingerprint, local_path)
        if before is not None:
            try:
                inspection = await build_media_inspection(local_path, filename=name)
            except (OSError, ValueError, RuntimeError, TimeoutError):
                # A queue worker may consume or replace the source while
                # FFprobe is running. Keep real errors on a stable file visible.
                if await source_unchanged(before):
                    raise
            else:
                probed = await source_unchanged(before)
    if not probed:
        inspection = await asyncio.to_thread(
            build_queue_meta_inspection,
            name,
            meta,
            preset_name=preset_name,
            preset_summary=preset_summary,
        )

    return {
        "ok": True,
        "id": job_id,
        "name": name,
        "probed": probed,
        "preset": preset_name,
        "preset_summary": preset_summary,
        "ladder": list(meta["ladder"]) if isinstance(meta.get("ladder"), list) else None,
        "inspection": inspection,
    }


class _PreEncodedJSON(dict):
    """Dict-compatible API result carrying pre-serialized UTF-8 JSON bytes."""

    __slots__ = ("serialized_bytes",)

    def __init__(self, data, serialized_bytes: bytes):
        super().__init__(data)
        self.serialized_bytes = serialized_bytes


def _queue_conditional_payload(payload, since):
    # The token describes the complete projection, not merely queue_version:
    # active stages, presets, cached bytes and media metadata can change
    # independently of structural queue mutations.
    serialized = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    token = hashlib.sha256(serialized).hexdigest()
    if since == token:
        unchanged = {"unchanged": True, "snapshot_token": token}
        return _PreEncodedJSON(unchanged, json.dumps(unchanged, separators=(",", ":")).encode("utf-8"))
    if serialized.endswith(b"}") and serialized != b"{}":
        token_suffix = f',"snapshot_token":{json.dumps(token)}}}'.encode()
        # A bytes slice would copy every row before concatenation copies it
        # again. Join the buffer view directly into the final response.
        merged_bytes = b"".join((memoryview(serialized)[:-1], token_suffix))
    elif serialized == b"{}":
        merged_bytes = f'{{"snapshot_token":{json.dumps(token)}}}'.encode()
    else:
        merged_bytes = json.dumps({**payload, "snapshot_token": token}, separators=(",", ":")).encode("utf-8")
    return _PreEncodedJSON({**payload, "snapshot_token": token}, merged_bytes)


async def snapshot(path, query):
    if path == "/api/overview":
        return await asyncio.to_thread(overview)
    if path == "/api/queue":
        # The independent preset catalog may perform disk I/O; never hold the
        # worker's queue lock while waiting for that read.
        presets, cached = await asyncio.to_thread(lambda: (list_preset_names(), dashboard_ready_sizes()))
        async with queue_lock:
            protected = get_protected_qids(
                _bot.queue, include_slot_zero=not _bot.paused
            )
            # Protection is a mutation constraint, not proof of active work.
            # Snapshot the actual owners once for this queue response.
            stages = {qid: "delivery_pending" for qid in upload_pipeline.in_flight_qids}
            delivery = upload_pipeline.active_context
            if delivery is not None:
                stages[delivery.queue_id] = "delivery"
            # The foreground delivery wrapper also covers non-overlapped
            # uploads and post-processing; once handed off, Stage 3 wins.
            for qid in job_control.delivery_qids():
                if qid in protected:
                    stages.setdefault(qid, "delivery")
            running = job_control.active
            if running is not None and running.stage in ("download", "encode"):
                stages[running.job.queue_id] = running.stage
            payload = {
                "revision": _bot.queue_version,
                "paused": bool(_bot.paused),
                "pause_after_current": bool(getattr(_bot, "pause_after_current", False)),
                "presets": presets,
                "items": [
                    _queue_item_view(idx, k, v, protected, stages, cached.get(k))
                    for idx, (k, v) in enumerate(_bot.queue.items(), start=1)
                ],
            }
        # Hash after releasing the worker lock without yielding before the
        # response is built; unchanged polls carry no queue rows over the wire.
        return _queue_conditional_payload(payload, query.get("since"))
    if path == "/api/queue/inspect":
        return await inspect_queue_job(query)
    if path == "/api/quarantine":
        return await asyncio.to_thread(ops.quarantine_snapshot)
    if path == "/api/webhooks":
        from bot.utils.webhook_utils import snapshot as webhooks_snapshot
        return await asyncio.to_thread(webhooks_snapshot)
    if path == "/api/analytics":
        from bot.utils.analytics_utils import analytics
        return await asyncio.to_thread(analytics)
    if path == "/api/history":
        return await asyncio.to_thread(ops.history_snapshot, query, HISTORY_KEYS)
    if path == "/api/presets":
        return await asyncio.to_thread(
            lambda: ops.presets_snapshot(history_records_snapshot())
        )
    if path == "/api/autorules":
        return await asyncio.to_thread(ops.autorules_snapshot)
    if path == "/api/rss":
        return await intake.rss_snapshot()
    if path == "/api/ops":
        return await asyncio.to_thread(ops.ops_snapshot)
    if path == "/api/ops/host_health":
        from bot.utils.host_telemetry import get_host_health_snapshot

        return await asyncio.to_thread(get_host_health_snapshot)
    if path == "/api/ops/memory":
        from bot.utils.memory_forensics import collect_memory_diagnostics

        return await asyncio.to_thread(collect_memory_diagnostics)
    if path == "/api/timelines":
        from bot.utils.job_timeline import snapshot as timelines_snapshot
        return await asyncio.to_thread(timelines_snapshot, job_id=query.get("job_id"))
    if path == "/api/alerts":
        from bot.utils.alerts_hub import loaded_snapshot
        return await loaded_snapshot()
    if path == "/api/adaptive":
        from bot.utils.adaptive_brain import calibration_snapshot
        return await asyncio.to_thread(calibration_snapshot)
    if path == "/api/workflows":
        from bot.utils.workflow_engine import snapshot as wf_snapshot
        return await asyncio.to_thread(wf_snapshot)
    if path == "/api/keys":
        from .rbac import snapshot as keys_snapshot
        return await asyncio.to_thread(keys_snapshot)
    if path == "/api/wrapped":
        from bot.utils.wrapped_report import build_wrapped_stats
        return await asyncio.to_thread(build_wrapped_stats, query.get("period", "weekly"))
    if path == "/api/history/tags":
        from bot.utils import storyboard
        counts = await asyncio.to_thread(
            lambda: storyboard.tag_summary(history_records_snapshot())
        )
        return {"ok": True, "counts": counts}
    if path == "/api/settings":
        return {
            "values": await asyncio.to_thread(current_settings),
            "profiles": list(intel_settings.PROFILES),
            "profile_details": {
                k: dict(v) for k, v in intel_settings.PROFILES.items()
            },
            "choices": intel_settings.ENUMS,
            "limits": {
                k: {"default": d, "min": lo, "max": hi}
                for k, (d, lo, hi) in intel_settings.LIMITS.items()
            },
        }
    raise web.HTTPNotFound()


def _snapshot_bqueue(bqueue):
    return {
        k: (
            [v[0], dict(v[1])]
            if isinstance(v, list) and len(v) == 2 and isinstance(v[1], dict)
            else v
        )
        for k, v in (bqueue or {}).items()
    }


def _restore_queue_locked(prev_queue, prev_meta):
    _bot.queue.clear()
    _bot.queue.update(prev_queue)
    if prev_meta is not None:
        _bot.queue_meta.clear()
        _bot.queue_meta.update(prev_meta)
    bump_queue_version()


def _restore_queue_and_batches_locked(prev_queue, prev_meta, prev_bqueue):
    _restore_queue_locked(prev_queue, prev_meta)
    _bot.batch_queue.clear()
    _bot.batch_queue.update(prev_bqueue)


async def _finalize_removed_queue_jobs(keys, previous_meta):
    """Finish committed queue bookkeeping before any cancellable file cleanup."""
    from bot.utils.queue_query import record_completed_qid
    from bot.utils.web_subs import discard

    for key in keys:
        record_completed_qid(key)
    queue._cleanup_cleared_job_state(keys)
    queue.sync_active_queue_uids()

    # Most queue entries have no owned subtitle. Avoid a separate executor
    # round-trip per job while holding the queue and batch locks.
    subtitle_meta = []
    for key in keys:
        meta = previous_meta.get(key)
        if isinstance(meta, dict) and meta.get("web_subtitle"):
            subtitle_meta.append(meta)
    if subtitle_meta:
        def discard_subtitles():
            for meta in subtitle_meta:
                discard(meta)

        await asyncio.to_thread(discard_subtitles)


async def _set_queue_preset_locked(key, resolved_preset):
    """Persist a one-row preset change with a one-row rollback snapshot."""
    meta_map = _bot.queue_meta
    had_meta = key in meta_map
    previous = copy.deepcopy(meta_map[key]) if had_meta else None

    if resolved_preset:
        meta = dict(meta_map.get(key) or {})
        meta["preset"] = resolved_preset
        meta["explicit_fields"] = sorted(set(meta.get("explicit_fields") or ()) | {"preset"})
        meta_map[key] = meta
    else:
        meta = meta_map.get(key)
        if isinstance(meta, dict):
            meta = dict(meta)
            meta.pop("preset", None)
            if "explicit_fields" in meta:
                meta["explicit_fields"] = sorted(set(meta["explicit_fields"] or ()) - {"preset"})
            meta_map[key] = meta
    bump_queue_version()

    def rollback():
        if had_meta:
            meta_map[key] = previous
        else:
            meta_map.pop(key, None)
        bump_queue_version()

    try:
        saved = bool(await save2db())
    except asyncio.CancelledError:
        rollback()
        raise
    except Exception as exc:
        rollback()
        raise web.HTTPServiceUnavailable() from exc
    if not saved:
        rollback()
        raise web.HTTPServiceUnavailable()


async def queue_action(action, data):
    from bot.startup.before import entime

    if action == "configure":
        return await configure(data)
    if action == "sort":
        from bot.workers.handlers.queue_bulk import QueueRevisionConflict, sort_pending

        if type(data.get("revision")) is not int:
            raise web.HTTPConflict()
        sort_by = data.get("by") if "by" in data else data.get("mode")
        if sort_by is None:
            sort_by = "natural"
        raw_order = data.get("order", "asc")
        if not isinstance(raw_order, str) or raw_order.strip().lower() not in ("asc", "desc"):
            raise APIError("order must be 'asc' or 'desc'", 400)
        descending = raw_order.strip().lower() == "desc"
        try:
            return await sort_pending(sort_by, data["revision"], descending=descending)
        except QueueRevisionConflict as exc:
            raise web.HTTPConflict() from exc
    if action == "dedup":
        return await ops.dedup_queue_now()
    if action == "bulk_remove":
        return await ops.bulk_remove_queue(data)
    if action == "pause_after_current":
        return await ops.pause_after_current_action(data)
    if action == "probe_url":
        return await intake.probe_url(data)
    if action == "enqueue":
        return await intake.enqueue_direct_url(
            data, identity_fn=identity, save_fn=save2db
        )
    if action == "enqueue_bulk":
        return await intake.enqueue_bulk_urls(
            data, identity_fn=identity, save_fn=save2db
        )

    if action == "clear_idle":
        if data.get("confirm") is not True:
            raise web.HTTPBadRequest()
        async with queue_lock, batch_lock:
            jobs = _bot.queue
            rev = data.get("revision")
            if type(rev) is not int or rev != _bot.queue_version:
                raise web.HTTPConflict()
            protected = get_protected_qids(jobs, include_slot_zero=not _bot.paused)
            idle_keys = [k for k in list(jobs) if k not in protected]
            if not idle_keys:
                return {"ok": True, "removed": 0}
            prev_queue = dict(jobs)
            prev_meta = copy.deepcopy(_bot.queue_meta)
            prev_bqueue = _snapshot_bqueue(_bot.batch_queue)
            for k in idle_keys:
                jobs.pop(k, None)
                _bot.queue_meta.pop(k, None)
            for k in idle_keys:
                await clean_batch(key=k)
            bump_queue_version()

            try:
                saved = bool(await save2db_queue_and_batches())
            except asyncio.CancelledError:
                _restore_queue_and_batches_locked(prev_queue, prev_meta, prev_bqueue)
                raise
            except Exception as exc:
                _restore_queue_and_batches_locked(
                    prev_queue, prev_meta, prev_bqueue
                )
                raise web.HTTPServiceUnavailable() from exc
            if not saved:
                _restore_queue_and_batches_locked(
                    prev_queue, prev_meta, prev_bqueue
                )
                raise web.HTTPServiceUnavailable()

            await _finalize_removed_queue_jobs(idle_keys, prev_meta)
        return {"ok": True, "removed": len(idle_keys)}

    if action == "move":
        direction = data.get("direction")
        if direction not in ("up", "down"):
            raise APIError("Direction must be 'up' or 'down'", 400)
    elif action == "preset":
        raw_preset = data.get("preset")
        if raw_preset is not None and not isinstance(raw_preset, str):
            raise APIError("Preset must be a string", 400)
        wanted = (raw_preset or "").strip()
        resolved_preset = ""
        if wanted:
            available = await asyncio.to_thread(load_presets)
            low = wanted.lower()
            if low not in available:
                raise APIError(f"Unknown preset {wanted!r}", 400)
            resolved_preset = low

    async with queue_lock, batch_lock:
        if action == "pause":
            entime.pause_indefinitely()
            if 0 not in _bot.paused:
                _bot.paused.insert(0, 0)
            from bot.workers.downloaders.dl_helpers import reconcile_prefetch_with_queue

            reconcile_prefetch_with_queue(_bot.queue)
            return None
        if action == "drain":
            if "maintenance" not in _bot.paused:
                _bot.draining = True
                owners = str(conf.OWNER or "").split()
                _bot.drain_owner = int(owners[0]) if owners else 0
            return None
        if action == "resume":
            entime.stop_timer()
            _bot.draining = False
            _bot.drain_owner = None
            _bot.pause_after_current = False
            _bot.paused[:] = [p for p in _bot.paused if p not in (0, "maintenance")]
            return None
        jobs = _bot.queue
        key = next((k for k in jobs if identity(k) == data.get("id")), None)
        protected = get_protected_qids(jobs, include_slot_zero=not _bot.paused)
        rev = data.get("revision")
        if (
            type(rev) is not int
            or rev != _bot.queue_version
            or key is None
            or key in protected
        ):
            raise web.HTTPConflict()

        # The preset action cannot change queue order or other metadata.
        # Keep the same state locks; save2db still captures the full durable
        # snapshot, but the rollback needs only this row.
        if action == "preset":
            await _set_queue_preset_locked(key, resolved_preset)
            return None

        prev_queue = dict(jobs)
        # Reordering changes only dictionary order, not any job metadata.
        # Persistence still takes its own complete durable snapshot; the
        # rollback needs no second metadata graph for these two actions.
        prev_meta = None if action in ("promote", "move") else copy.deepcopy(_bot.queue_meta)
        prev_bqueue = None
        if action == "remove":
            prev_bqueue = _snapshot_bqueue(_bot.batch_queue)

        if action == "promote":
            items = list(jobs.items())
            target = next(i for i, (k, _) in enumerate(items) if k == key)
            moved = items.pop(target)
            pos = max(
                (i + 1 for i, (k, _) in enumerate(items) if k in protected), default=0
            )
            items.insert(pos, moved)
            jobs.clear()
            jobs.update(items)
        elif action == "move":
            items = list(jobs.items())
            target = next(i for i, (k, _) in enumerate(items) if k == key)
            dest = target - 1 if direction == "up" else target + 1
            min_pos = max(
                (i + 1 for i, (k, _) in enumerate(items) if k in protected), default=0
            )
            if (
                dest < min_pos
                or dest < 0
                or dest >= len(items)
                or items[dest][0] in protected
            ):
                raise web.HTTPConflict()
            items[target], items[dest] = items[dest], items[target]
            jobs.clear()
            jobs.update(items)
        elif action == "remove":
            jobs.pop(key)
            _bot.queue_meta.pop(key, None)
            await clean_batch(key=key)
        else:
            raise web.HTTPBadRequest()
        bump_queue_version()

        if action == "remove":
            try:
                saved = bool(await save2db_queue_and_batches())
            except asyncio.CancelledError:
                _restore_queue_and_batches_locked(prev_queue, prev_meta, prev_bqueue)
                raise
            except Exception as exc:
                _restore_queue_and_batches_locked(
                    prev_queue, prev_meta, prev_bqueue
                )
                raise web.HTTPServiceUnavailable() from exc
            if not saved:
                _restore_queue_and_batches_locked(
                    prev_queue, prev_meta, prev_bqueue
                )
                raise web.HTTPServiceUnavailable()
            await _finalize_removed_queue_jobs([key], prev_meta)
        else:
            try:
                queue_saved = bool(await save2db())
            except asyncio.CancelledError:
                _restore_queue_locked(prev_queue, prev_meta)
                raise
            except Exception as exc:
                _restore_queue_locked(prev_queue, prev_meta)
                raise web.HTTPServiceUnavailable() from exc
            if not queue_saved:
                _restore_queue_locked(prev_queue, prev_meta)
                raise web.HTTPServiceUnavailable()
            if action in ("promote", "move"):
                from bot.workers.downloaders.dl_helpers import (
                    reconcile_prefetch_with_queue,
                )

                reconcile_prefetch_with_queue(_bot.queue)
    return None


def apply_changes(data):
    before = current_settings()
    if not data or set(data) - EDITABLE:
        raise web.HTTPBadRequest()
    for key, value in data.items():
        if key in EXTRA:
            if not isinstance(value, bool):
                raise web.HTTPBadRequest()
        else:
            intel_settings.validate(key, value)
    try:
        for key, value in data.items():
            settings.update_runtime_setting(key, value, persist=False)
        if settings.save_settings_store() is False:
            raise RuntimeError("Failed to save settings")
    except (asyncio.CancelledError, Exception):
        for key in set(data) | {"visual_diff_delivery", "visual_diff_log_channel"}:
            settings.update_runtime_setting(key, before[key], persist=False)
        raise


async def encode_action(action, data):
    encoder = next(iter(get_all_active_encoders()), None)
    current = job_control.active
    if "id" in data and data["id"] != _active_control_id(encoder, current):
        raise web.HTTPConflict()
    if action == "cancel":
        if data.get("confirm") is not True or type(data.get("requeue", False)) is not bool:
            raise web.HTTPBadRequest()
        # A manually started encoder can overlap a different queued job.
        # Never cancel that queue job just because an encoder is registered.
        if not _can_cancel_displayed_job(encoder, current):
            raise APIError("The displayed job is not a cancellable queue job", 409)
        if not await job_control.cancel(current, data.get("requeue", False)):
            raise APIError("Could not persist cancellation", 503)
    elif not encoder or not (encoder.pause() if action == "pause" else encoder.resume()):
        raise APIError("No controllable encode", 409)
    return {"ok": True, "action": action}


async def change(path, data):
    if _bot.shutting_down:
        raise web.HTTPServiceUnavailable()
    action = path.rsplit("/", 1)[1]
    if path.startswith("/api/webhooks/"):
        from bot.utils import webhook_utils
        return await webhook_utils.change(action, data)
    if path.startswith("/api/alerts/"):
        from bot.utils import alerts_hub
        return await alerts_hub.change(action, data)
    if path == "/api/timelines/replay":
        from bot.utils import job_timeline
        spec = await asyncio.to_thread(
            job_timeline.build_replay_spec,
            data.get("job_id", ""),
            preset=data.get("preset"),
            crf=data.get("crf"),
        )
        return {"ok": True, "replay": spec}
    if path == "/api/adaptive/decide":
        from bot.utils import adaptive_brain
        mode = data.get("mode")
        if mode not in ("recommend", "auto"):
            mode = "recommend"
        decision = await asyncio.to_thread(
            adaptive_brain.decide,
            name=str(data.get("name") or "media.mkv"),
            input_bytes=int(data.get("input_bytes") or 0),
            duration_seconds=float(data.get("duration_seconds") or 60.0),
            height=int(data.get("height") or 1080),
            width=int(data.get("width") or 0),
            codec=str(data.get("codec") or "libx265"),
            preset=str(data.get("preset") or ""),
            content_class=str(data.get("content_class") or "general"),
            is_hdr=bool(data.get("is_hdr", False)),
            complexity_score=float(data["complexity_score"]) if data.get("complexity_score") is not None else None,
            ssim_floor=float(data["ssim_floor"]) if data.get("ssim_floor") is not None else None,
            mode=mode,
        )
        return {"ok": True, "decision": decision.to_dict() if decision else None}
    if path == "/api/studio/plan":
        from bot.utils import media_studio_pipeline
        plan = await asyncio.to_thread(
            media_studio_pipeline.build_studio_plan,
            profile=data.get("profile") if isinstance(data.get("profile"), dict) else None,
            container=str(data.get("container") or "mkv"),
            hdr_mode=str(data.get("hdr_mode") or "off"),
            denoise_preset=str(data.get("denoise_preset") or "off"),
            auto_deinterlace=bool(data.get("auto_deinterlace", False)),
            interlaced_detected=bool(data.get("interlaced_detected", False)),
            scale_filter=data.get("scale_filter"),
            loudness_profile=str(data.get("loudness_profile") or "passthrough"),
            dialogue_boost_downmix=bool(data.get("dialogue_boost_downmix", False)),
            channels=data.get("channels"),
            audio_streams=data.get("audio_streams"),
            subtitle_streams=data.get("subtitle_streams"),
            hygiene_tags=bool(data.get("hygiene_tags", False)),
            preserve_subtitles=bool(data.get("preserve_subtitles", False)),
            burn_subtitles=bool(data.get("burn_subtitles", False)),
        )
        return {"ok": True, "plan": plan.to_dict(), "ffmpeg_args": plan.to_ffmpeg_args()}
    if path.startswith("/api/workflows/"):
        from bot.utils import workflow_engine
        if action == "save":
            saved_wf = await asyncio.to_thread(workflow_engine.save_workflow, data)
            return {"ok": True, "workflow": saved_wf}
        if action == "delete":
            removed = await asyncio.to_thread(workflow_engine.delete_workflow, data.get("id", ""))
            return {"ok": True, "deleted": removed}
        if action == "dry_run":
            rules = data.get("rules")
            if rules is None:
                rules = await asyncio.to_thread(
                    workflow_engine.list_workflows, include_legacy=True
                )
            elif not isinstance(rules, list):
                raise APIError("rules must be a list of workflow objects", 400)
            else:
                rules = await asyncio.to_thread(
                    workflow_engine.validate_dry_run_rules, rules
                )
            items = data.get("items")
            if items is None:
                source = str(data.get("source") or "queue").lower()
                if source not in ("queue", "history"):
                    raise APIError("source must be 'queue' or 'history'", 400)
                if source == "history":
                    items = await asyncio.to_thread(
                        lambda: list(dashboard_history_snapshot().get("records") or [])
                    )
                else:
                    async with queue_lock:
                        items = [
                            {"id": identity(k), "name": v[0], **(_bot.queue_meta.get(k) or {})}
                            for k, v in _bot.queue.items()
                        ]
            elif not isinstance(items, list):
                raise APIError("items must be a list of objects", 400)
            else:
                items = await asyncio.to_thread(
                    workflow_engine.validate_dry_run_items, items
                )
            trigger = data.get("trigger")
            if trigger is not None and trigger not in workflow_engine.TRIGGERS:
                raise APIError("Invalid workflow trigger", 400)
            sim = await asyncio.to_thread(
                workflow_engine.dry_run, rules, items, trigger=trigger
            )
            return {"ok": True, **sim}
        raise web.HTTPNotFound()
    if path.startswith("/api/keys/"):
        from . import rbac
        if action == "create":
            created = await asyncio.to_thread(
                rbac.create_key,
                data.get("label", ""),
                data.get("role", "viewer"),
                ttl_days=data.get("ttl_days"),
            )
            return {"ok": True, "key": created}
        if action == "revoke":
            revoked = await asyncio.to_thread(rbac.revoke_key, data.get("id", ""))
            return {"ok": True, "revoked": revoked}
        raise web.HTTPNotFound()
    if path == "/api/history/tags":
        from bot.utils import storyboard
        tags = await asyncio.to_thread(
            storyboard.set_manual_tags,
            str(data.get("history_id") or ""),
            data.get("tags") if data.get("tags") is not None else [],
        )
        return {"ok": True, "history_id": str(data.get("history_id") or ""), "tags": tags}
    if path.startswith("/api/encode/"):
        return await encode_action(action, data)
    if path.startswith("/api/queue/"):
        res = await queue_action(action, data)
        return res if isinstance(res, dict) else {"ok": True}
    if path.startswith("/api/presets/"):
        return await ops.preset_action(action, data)
    if path.startswith("/api/autorules/"):
        return await ops.backup_utils.change_config("autorules", ops.autorule_action, action, data)
    if path.startswith("/api/rss/"):
        return await intake.rss_action(action, data)
    if path.startswith("/api/quarantine/"):
        return await ops.quarantine_action(action, data)
    if path.startswith("/api/ops/"):
        return await ops.ops_action(path.removeprefix("/api/ops/"), data)
    if path == "/api/settings/nsfw-test":
        if set(data) != {"mode"} or data.get("mode") not in ("balanced", "thorough"):
            raise web.HTTPBadRequest()
        # The probe is explicit and diagnostic-only, never an implicit pause
        # or settings change. Require an idle, paused or empty queue throughout.
        def idle():
            return (not _bot.shutting_down and not _bot.draining
                    and (bool(_bot.paused) or not _bot.queue)
                    and job_control.active is None and not is_any_stage_active())
        return await nsfw_visual.probe_runtime(data["mode"], idle)
    if path == "/api/settings/profile":
        await ops.backup_utils.change_config("settings", settings.apply_profile, data["profile"])
    elif path == "/api/settings":
        await ops.backup_utils.change_config("settings", apply_changes, data)
    else:
        raise web.HTTPNotFound()
    return {"ok": True}


def pending_key(job_id, revision):
    protected = get_protected_qids(_bot.queue, include_slot_zero=not _bot.paused)
    key = next((k for k in _bot.queue if identity(k) == job_id), None)
    if (
        key is None
        or key in protected
        or type(revision) is not int
        or revision != _bot.queue_version
    ):
        raise web.HTTPConflict()
    return key


def configure_maps(meta, data):
    for field in ("audio_map", "sub_map"):
        if field not in data:
            continue
        indices = data[field]
        if indices is None:
            meta.pop(field, None)
        elif (
            isinstance(indices, list)
            and len(indices) <= 64
            and all(type(i) is int and 0 <= i <= 4095 for i in indices)
        ):
            meta[field] = indices
        else:
            raise web.HTTPBadRequest()
    selected = meta.get("audio_map", []) + meta.get("sub_map", [])
    if len(set(selected)) != len(selected):
        raise web.HTTPBadRequest()
    args = ["-map", "0:v:0"]
    for field, default in (("audio_map", "0:a?"), ("sub_map", "0:s?")):
        if field not in meta:
            args.extend(["-map", default])
        else:
            for index in meta[field]:
                args.extend(["-map", f"0:{index}"])
    if "audio_map" in meta or "sub_map" in meta:
        meta["map_args"] = args
    else:
        meta.pop("map_args", None)


async def configure(data):
    from bot.utils.queue_utils import QueueSnapshot
    from bot.utils.target_size import parse_target_size_spec
    from bot.workers.auto.transcode_ladder import parse_ladder_heights

    async with queue_lock:
        key = pending_key(data.get("id", data.get("job_id")), data.get("revision"))
        meta = dict(_bot.queue_meta.get(key) or {})
        entry = list(_bot.queue[key])
        explicit = set(meta.get("explicit_fields") or [])
        for field in ("preset", "rename", "target_size", "ladder"):
            if field not in data:
                continue
            if not isinstance(data[field], str):
                raise web.HTTPBadRequest()
            value = data[field].strip()
            flag = "target" if field == "target_size" else field
            if value:
                explicit.add(flag)
            else:
                explicit.discard(flag)
            meta.pop(field, None)
            if field == "rename":
                name = intake._sanitize_optional_rename(value)
                options = list(entry[2])
                if len(options) < 4:
                    raise web.HTTPConflict()
                options[3] = name
                entry[2] = tuple(options)
                if name:
                    meta[field] = name
            elif field == "target_size":
                meta.pop("target_size_bytes", None)
                meta.pop("target_size_label", None)
                if value:
                    meta["target_size_bytes"], meta["target_size_label"] = (
                        parse_target_size_spec(value)
                    )
                    meta[field] = value
            elif field == "ladder" and value:
                meta[field] = parse_ladder_heights(value)
            elif field == "preset" and value:
                if value.lower() not in await asyncio.to_thread(load_presets):
                    raise APIError("Unknown preset", 400)
                meta[field] = value.lower()
        if "spoiler" in data:
            if data["spoiler"] is None:
                meta.pop("spoiler", None)
                explicit.discard("spoiler")
            elif isinstance(data["spoiler"], bool):
                meta["spoiler"] = data["spoiler"]
                explicit.add("spoiler")
            else:
                raise web.HTTPBadRequest()
        if "auto_sub_mode" in data:
            mode = data["auto_sub_mode"]
            if mode is None:
                meta.pop("auto_sub_mode", None)
                explicit.discard("autosub")
            elif isinstance(mode, str) and mode in ("off", "soft", "hard"):
                meta["auto_sub_mode"] = mode
                explicit.add("autosub")
            else:
                raise web.HTTPBadRequest()
        if "auto_sub_profile" in data:
            profile = data["auto_sub_profile"]
            if profile is None:
                meta.pop("auto_sub_profile", None)
            elif isinstance(profile, str) and profile in ("low_ram", "ultra_low_ram"):
                meta["auto_sub_profile"] = profile
            else:
                raise web.HTTPBadRequest()
        maps = bool({"audio_map", "sub_map"} & data.keys())
        if maps:
            configure_maps(meta, data)
        meta["explicit_fields"] = sorted(explicit)
        before = QueueSnapshot()
        _bot.queue[key] = entry
        _bot.queue_meta[key] = meta
        if maps:
            before.snapshots.append((_bot.job_map_overrides, _bot.job_map_overrides.copy()))
            _bot.job_map_overrides.pop(key, None)
            if meta.get("map_args"):
                _bot.job_map_overrides[key] = meta["map_args"]
        bump_queue_version()
        if not await before.persist(save2db):
            raise web.HTTPServiceUnavailable()
        return {"ok": True, "revision": _bot.queue_version}
