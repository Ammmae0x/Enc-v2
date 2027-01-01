"""Read-only projections and validated operations shared with Telegram controls."""

# Keep dependencies accessible through this facade for existing callers.
import asyncio
import copy  # noqa: F401
import hashlib
import json
import os  # noqa: F401
import re  # noqa: F401
import shutil  # noqa: F401
import time
from collections import OrderedDict
from urllib.parse import urlsplit  # noqa: F401

import psutil  # noqa: F401
from aiohttp import web

from bot import batch_lock, botStartTime, queue_lock  # noqa: F401
from bot.config import _bot, conf
from bot.utils import (
    intel_settings,
    log_utils,  # noqa: F401
    nsfw_visual,
    os_utils,  # noqa: F401
    preset_utils,  # noqa: F401
    quarantine_utils,
)
from bot.utils.batch_utils import clean_batch  # noqa: F401
from bot.utils.bot_utils import encode_info as einfo  # noqa: F401
from bot.utils.db_utils import save2db, save2db_queue_and_batches  # noqa: F401
from bot.utils.file_io import file_io  # noqa: F401
from bot.utils.history_utils import (
    _coerce_nonneg_float,  # noqa: F401
    _coerce_nonneg_int,  # noqa: F401
    dashboard_history_snapshot,  # noqa: F401
    history_records_snapshot,
)
from bot.utils.preset_utils import list_preset_names, load_presets  # noqa: F401
from bot.utils.queue_query import queue_item_size_bytes  # noqa: F401
from bot.utils.queue_utils import (
    bump_queue_version,  # noqa: F401
    get_protected_qids,
    is_any_stage_active,
)
from bot.utils.telemetry import read_container_memory  # noqa: F401
from bot.workers.auto import job_control
from bot.workers.auto.pipeline import upload_pipeline
from bot.workers.downloaders.dl_helpers import (
    dashboard_prefetch_context,  # noqa: F401
    dashboard_ready_file,  # noqa: F401
    dashboard_ready_sizes,
)
from bot.workers.encoders.encode import get_all_active_encoders
from bot.workers.handlers import queue, settings  # noqa: F401

from . import intake, media, ops  # noqa: F401
from .api_overview import (
    _active_control_id,
    _can_cancel_displayed_job,
    _compatible_expected_bytes,  # noqa: F401
    _dashboard_disk,  # noqa: F401
    _dashboard_memory,  # noqa: F401
    _encode_display_name,  # noqa: F401
    _encode_stage_meta,  # noqa: F401
    _nsfw_scan_summary,  # noqa: F401
    _prefetch_dashboard_sample,  # noqa: F401
    _transfer_wait_state,  # noqa: F401
    overview,
)
from .api_queue_actions import (
    _finalize_removed_queue_jobs,  # noqa: F401
    _restore_queue_and_batches_locked,  # noqa: F401
    _restore_queue_locked,  # noqa: F401
    _save_dashboard_queue_change,  # noqa: F401
    _set_queue_preset_locked,  # noqa: F401
    configure,  # noqa: F401
    configure_maps,  # noqa: F401
    pending_key,  # noqa: F401
    queue_action,
)
from .api_queue_view import (
    _queue_item_view,  # noqa: F401
    _queue_source_host,  # noqa: F401
    _queue_source_view,  # noqa: F401
    _queue_window,
    inspect_queue_job,
)
from .ops import APIError, build_gzip_backup
from .progress import display_basename, latest  # noqa: F401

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
    "quality_warning_threshold",
    "quality_worst_ssim",
    "quality_sample_windows",
    "quality_low_window_count",
    "quality_local_below_threshold",
    "size_guard_note",
)
EXTRA = {
    "quiet_mode",
    "spoiler_mode",
    "smart_remux",
    "bloat_guard",
    "auto_sheet",
    "auto_sample",
    "hw_sw_fallback",
    "auto_crop",
}
EDITABLE = (set(intel_settings.DEFAULTS) - {"classifier_overrides", "workflow_profiles"}) | EXTRA | {"caption_template"}


_IDENTITY_CACHE: dict[tuple, str] = {}
_IDENTITY_CACHE_CAP = 32768


def _identity_cache_key(qid):
    t = type(qid)
    if t is int or t is str:
        return (t, qid)
    if t is tuple and len(qid) <= 4:
        parts = []
        for item in qid:
            it = type(item)
            if it is int or it is str:
                parts.append(it)
                parts.append(item)
            else:
                return None
        return tuple(parts)
    return None


def identity(qid):
    ckey = _identity_cache_key(qid)
    if ckey is not None:
        hit = _IDENTITY_CACHE.get(ckey)
        if hit is not None:
            return hit
    digest = hashlib.sha256(repr(qid).encode()).hexdigest()[:24]
    if ckey is not None:
        if len(_IDENTITY_CACHE) >= _IDENTITY_CACHE_CAP:
            _IDENTITY_CACHE.clear()
        _IDENTITY_CACHE[ckey] = digest
    return digest


def current_settings():
    values = settings.snapshot_runtime_settings()
    return {key: values[key] for key in sorted(EDITABLE)}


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
        return _PreEncodedJSON(
            unchanged, json.dumps(unchanged, separators=(",", ":")).encode("utf-8")
        )
    if serialized.endswith(b"}") and serialized != b"{}":
        token_suffix = f',"snapshot_token":{json.dumps(token)}}}'.encode()
        # A bytes slice would copy every row before concatenation copies it
        # again. Join the buffer view directly into the final response.
        merged_bytes = b"".join((memoryview(serialized)[:-1], token_suffix))
    elif serialized == b"{}":
        merged_bytes = f'{{"snapshot_token":{json.dumps(token)}}}'.encode()
    else:
        merged_bytes = json.dumps(
            {**payload, "snapshot_token": token}, separators=(",", ":")
        ).encode("utf-8")
    return _PreEncodedJSON({**payload, "snapshot_token": token}, merged_bytes)


_queue_page_cache = OrderedDict()
# Cover one default five-second poll. Dynamic values without a revision
# counter are reprojected when this fixed window expires.
_QUEUE_PAGE_CACHE_LIFETIME = 6.0
_QUEUE_PAGE_CACHE_ENTRIES = 8


def stamped_overview():
    started = time.time()
    return {**overview(), "sample_started": started}


async def snapshot(path, query):
    if path == "/api/overview":
        return await asyncio.to_thread(stamped_overview)
    if path == "/api/queue":
        # The independent preset catalog may perform disk I/O; never hold the
        # worker's queue lock while waiting for that read.
        presets, cached = await asyncio.to_thread(
            lambda: (list_preset_names(), dashboard_ready_sizes())
        )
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
            cache_key = None
            since = query.get("since")
            explicit_page = "page" in query or "page_size" in query or "id" in query
            if explicit_page and len(query) <= 12 and all(
                len(str(part)) <= 512 for item in query.items() for part in item
            ) and len(cached) <= 16 and len(presets) <= 128 and len(protected) <= 16 and len(stages) <= 16:
                from bot.utils.queue_scheduler import mode

                # Queue metadata writes also advance queue_version.
                cache_key = (
                    id(_bot.queue), len(_bot.queue), id(_bot.queue_meta), _bot.queue_version,
                    id(_bot.quarantine), quarantine_utils.queue_revision(),
                    bool(_bot.paused), bool(getattr(_bot, "pause_after_current", False)),
                    mode(_bot), tuple(presets), frozenset(cached.items()),
                    frozenset(protected), frozenset(stages.items()),
                    tuple(sorted((k, v) for k, v in query.items() if k != "since")),
                )
                entry = _queue_page_cache.get(cache_key)
                if (since and entry and entry[0] > time.monotonic() and entry[1] == since
                        and (entry[2] is None or entry[2] > time.time())):
                    _queue_page_cache.move_to_end(cache_key)
                    unchanged = {"unchanged": True, "snapshot_token": since}
                    return _PreEncodedJSON(unchanged, json.dumps(unchanged).encode())
            window = _queue_window(query, protected, stages, cached)
            retry_deadline = window.pop("_retry_deadline", None)
            payload = {
                "revision": _bot.queue_version,
                "paused": bool(_bot.paused),
                "pause_after_current": bool(
                    getattr(_bot, "pause_after_current", False)
                ),
                "presets": presets,
                **window,
            }
        # Hash after releasing the worker lock without yielding before the
        # response is built; unchanged polls carry no queue rows over the wire.
        response = _queue_conditional_payload(payload, since)
        if cache_key is not None:
            lifetime = _QUEUE_PAGE_CACHE_LIFETIME
            if retry_deadline is not None:
                lifetime = min(lifetime, max(0.0, retry_deadline - time.time()))
            _queue_page_cache[cache_key] = (time.monotonic() + lifetime, response["snapshot_token"], retry_deadline)
            _queue_page_cache.move_to_end(cache_key)
            if len(_queue_page_cache) > _QUEUE_PAGE_CACHE_ENTRIES:
                _queue_page_cache.popitem(last=False)
        return response
    if path == "/api/queue/inspect":
        return await inspect_queue_job(query)
    if path == "/api/quarantine":
        return await asyncio.to_thread(ops.quarantine_snapshot)
    if path == "/api/webhooks":
        from bot.utils.webhook_utils import snapshot as webhooks_snapshot

        return await asyncio.to_thread(webhooks_snapshot)
    if path == "/api/analytics":
        from bot.utils.analytics_utils import analytics, operations_analytics

        window = query.get("window")
        if window is None:
            return await asyncio.to_thread(analytics)
        if window not in ("7d", "30d", "90d"):
            raise APIError("Analytics window must be 7d, 30d or 90d", 400)
        return await asyncio.to_thread(operations_analytics, int(window[:-1]))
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

        return await asyncio.to_thread(
            build_wrapped_stats, query.get("period", "weekly")
        )
    if path == "/api/history/tags":
        from bot.utils import storyboard

        counts = await asyncio.to_thread(
            lambda: storyboard.tag_summary(history_records_snapshot())
        )
        return {"ok": True, "counts": counts}
    if path == "/api/settings":
        from bot.utils.caption_template import TEMPLATE_PRESETS
        from bot.utils.intel_settings import get_runtime_flag

        return {
            "values": await asyncio.to_thread(current_settings),
            "profiles": [*intel_settings.PROFILES, *get_runtime_flag("workflow_profiles")],
            "workflow_profiles": get_runtime_flag("workflow_profiles"),
            "template_presets": TEMPLATE_PRESETS,
            "profile_details": {k: dict(v) for k, v in intel_settings.PROFILES.items()},
            "choices": intel_settings.ENUMS,
            "limits": {
                k: {"default": d, "min": lo, "max": hi}
                for k, (d, lo, hi) in intel_settings.LIMITS.items()
            },
        }
    raise web.HTTPNotFound()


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
        if (
            data.get("confirm") is not True
            or type(data.get("requeue", False)) is not bool
        ):
            raise web.HTTPBadRequest()
        # A manually started encoder can overlap a different queued job.
        # Never cancel that queue job just because an encoder is registered.
        if not _can_cancel_displayed_job(encoder, current):
            raise APIError("The displayed job is not a cancellable queue job", 409)
        if not await job_control.cancel(current, data.get("requeue", False)):
            raise APIError("Could not persist cancellation", 503)
    elif not encoder or not (
        encoder.pause() if action == "pause" else encoder.resume()
    ):
        raise APIError("No controllable encode", 409)
    return {"ok": True, "action": action}


async def change(path, data):
    if path == "/api/ops/drain":
        from bot.utils.drain_state import drain_message, set_drain

        if type(data.get("enabled")) is not bool:
            raise APIError("Drain enabled must be true or false", 400)
        owners = str(conf.OWNER or "").split()
        state = set_drain(data["enabled"], owner=int(owners[0]) if owners else None)
        return {"ok": True, "state": state, "message": drain_message(state)}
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
        codec = str(data.get("codec") or "libx265")
        reason = adaptive_brain.unmodeled_codec_reason(codec)
        if reason:
            return {"ok": True, "decision": None, "reason": reason}
        decision = await asyncio.to_thread(
            adaptive_brain.decide,
            name=str(data.get("name") or "media.mkv"),
            input_bytes=int(data.get("input_bytes") or 0),
            duration_seconds=float(data.get("duration_seconds") or 60.0),
            height=int(data.get("height") or 1080),
            width=int(data.get("width") or 0),
            codec=codec,
            preset=str(data.get("preset") or ""),
            content_class=str(data.get("content_class") or "general"),
            is_hdr=bool(data.get("is_hdr", False)),
            complexity_score=float(data["complexity_score"])
            if data.get("complexity_score") is not None
            else None,
            ssim_floor=float(data["ssim_floor"])
            if data.get("ssim_floor") is not None
            else None,
            mode=mode,
        )
        return {"ok": True, "decision": decision.to_dict() if decision else None}
    if path == "/api/studio/plan":
        from bot.utils import media_studio_pipeline

        plan = await asyncio.to_thread(
            media_studio_pipeline.build_studio_plan,
            profile=data.get("profile")
            if isinstance(data.get("profile"), dict)
            else None,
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
        return {
            "ok": True,
            "plan": plan.to_dict(),
            "ffmpeg_args": plan.to_ffmpeg_args(),
        }
    if path.startswith("/api/workflows/"):
        from bot.utils import workflow_engine

        if action == "save":
            saved_wf = await asyncio.to_thread(workflow_engine.save_workflow, data)
            return {"ok": True, "workflow": saved_wf}
        if action == "delete":
            removed = await asyncio.to_thread(
                workflow_engine.delete_workflow, data.get("id", "")
            )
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
                    # A dry run consumes detail rows only, not chart rollups.
                    items = await asyncio.to_thread(history_records_snapshot)
                else:
                    async with queue_lock:
                        items = [
                            {
                                "id": identity(k),
                                "name": v[0],
                                **(_bot.queue_meta.get(k) or {}),
                            }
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
        return {
            "ok": True,
            "history_id": str(data.get("history_id") or ""),
            "tags": tags,
        }
    if path.startswith("/api/encode/"):
        return await encode_action(action, data)
    if path.startswith("/api/queue/"):
        res = await queue_action(action, data)
        return res if isinstance(res, dict) else {"ok": True}
    if path.startswith("/api/presets/"):
        return await ops.preset_action(action, data)
    if path.startswith("/api/autorules/"):
        return await ops.backup_utils.change_config(
            "autorules", ops.autorule_action, action, data
        )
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
            return (
                not _bot.shutting_down
                and not _bot.draining
                and (bool(_bot.paused) or not _bot.queue)
                and job_control.active is None
                and not is_any_stage_active()
            )

        return await nsfw_visual.probe_runtime(data["mode"], idle)
    if path == "/api/settings/template-preview":
        from bot.utils.caption_template import preview_media_template

        return {"preview": preview_media_template(data.get("key"), data.get("value"))}
    if path == "/api/settings/workflow-profiles":
        await ops.backup_utils.change_config(
            "settings", settings.change_workflow_profiles, data.get("action"),
            name=data.get("name"), profiles=data.get("profiles"),
        )
    elif path == "/api/settings/profile":
        await ops.backup_utils.change_config(
            "settings", settings.apply_profile, data["profile"]
        )
    elif path == "/api/settings":
        await ops.backup_utils.change_config("settings", apply_changes, data)
    else:
        raise web.HTTPNotFound()
    return {"ok": True}
