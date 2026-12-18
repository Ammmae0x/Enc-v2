"""Read-only projections and validated operations shared with Telegram controls."""

import hashlib
import os
import shutil

from aiohttp import web

from bot import queue_lock
from bot.config import _bot, conf
from bot.utils import intel_settings, quarantine_utils
from bot.utils.batch_utils import clean_batch
from bot.utils.db_utils import save2db
from bot.utils.preset_utils import load_presets
from bot.utils.queue_intel import daily_totals
from bot.utils.queue_utils import bump_queue_version, get_protected_qids
from bot.utils.smart_ops import benchmarks
from bot.utils.telemetry import read_container_memory
from bot.workers.auto.pipeline import upload_pipeline
from bot.workers.downloaders.dl_helpers import cancel_prefetch
from bot.workers.encoders.encode import get_all_active_encoders
from bot.workers.handlers import queue, settings

from .progress import latest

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


def overview():
    disk = shutil.disk_usage(".")
    history = _bot.encode_history or {}
    totals = daily_totals(history.get("records", []), history.get("daily"))
    stages = {
        "download": latest("download"),
        "encode": None,
        "upload": latest("upload"),
    }
    pipeline = upload_pipeline.get_status()
    if pipeline["active_name"] and not stages["upload"]:
        stages["upload"] = {"filename": pipeline["active_name"]}
    for encoder in get_all_active_encoders():
        state = encoder._progress_state
        elapsed = state.get_processed_seconds()
        duration = encoder._total_duration
        stages["encode"] = {
            "filename": os.path.basename(
                encoder._output_file or encoder._input_file or "encode"
            ),
            "progress": min(100, round(elapsed * 100 / duration, 1))
            if duration
            else None,
            "speed": state.speed_str,
            "eta": encoder._compute_eta_seconds(
                elapsed, encoder._get_active_elapsed_seconds()
            ),
        }
        break
    return {
        "memory": read_container_memory(),
        "disk": {"used_bytes": disk.used, "limit_bytes": disk.total},
        "paused": bool(_bot.paused),
        "draining": _bot.draining,
        "queue_length": len(_bot.queue),
        "daily_saved_bytes": totals["input_bytes"] - totals["output_bytes"],
        "stages": stages,
    }


def identity(qid):
    return hashlib.sha256(repr(qid).encode()).hexdigest()[:24]


def current_settings():
    values = settings.snapshot_runtime_settings()
    return {key: values[key] for key in sorted(EDITABLE)}


async def snapshot(path, query):
    if path == "/api/overview":
        return overview()
    if path == "/api/queue":
        async with queue_lock:
            protected = get_protected_qids(
                _bot.queue, include_slot_zero=not _bot.paused
            )
            return {
                "revision": _bot.queue_version,
                "items": [
                    {
                        "id": identity(k),
                        "name": v[0],
                        "active": k in protected,
                        "preset": (_bot.queue_meta.get(k) or {}).get("preset"),
                    }
                    for k, v in _bot.queue.items()
                ],
            }
    if path == "/api/quarantine":
        held = quarantine_utils.held_rows()
        return {
            "revision": quarantine_utils.revision(held),
            "items": [
                {
                    "id": k,
                    "name": v["record"]["name"],
                    "count": v["count"],
                    "reason": quarantine_utils.error_group(v["record"]),
                }
                for k, v in held.items()
            ],
        }
    records = (_bot.encode_history or {}).get("records", [])
    if path == "/api/history":
        term = query.get("q", "").strip().casefold()[:128]
        page = max(1, int(query.get("page", 1)))
        matches = [
            r
            for r in reversed(records)
            if not term
            or any(
                term in str(r.get(k, "")).casefold()
                for k in ("name", "preset", "category", "codec")
            )
        ]
        return {
            "total": len(matches),
            "page": page,
            "items": [
                {k: r.get(k) for k in HISTORY_KEYS}
                for r in matches[(page - 1) * 50 : page * 50]
            ],
        }
    if path == "/api/presets":
        return {"presets": list(load_presets()), "items": benchmarks(records)}
    if path == "/api/settings":
        return {
            "values": current_settings(),
            "profiles": list(intel_settings.PROFILES),
            "choices": intel_settings.ENUMS,
        }
    raise web.HTTPNotFound()


async def queue_action(action, data):
    from bot.startup.before import entime

    async with queue_lock:
        if action == "pause":
            entime.pause_indefinitely()
            if 0 not in _bot.paused:
                _bot.paused.insert(0, 0)
            return
        if action == "drain":
            if "maintenance" not in _bot.paused:
                _bot.draining = True
                _bot.drain_owner = int(conf.OWNER.split()[0])
            return
        if action == "resume":
            entime.stop_timer()
            _bot.draining = False
            _bot.drain_owner = None
            _bot.paused[:] = [p for p in _bot.paused if p not in (0, "maintenance")]
            return
        jobs = _bot.queue
        key = next((k for k in jobs if identity(k) == data.get("id")), None)
        protected = get_protected_qids(jobs, include_slot_zero=not _bot.paused)
        if (
            data.get("revision") != _bot.queue_version
            or key is None
            or key in protected
        ):
            raise web.HTTPConflict()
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
            cancel_prefetch(force=False, preserve_ready=True)
        elif action == "remove":
            jobs.pop(key)
            queue._cleanup_cleared_job_state([key])
        else:
            raise web.HTTPBadRequest()
        bump_queue_version()
    if action == "remove":
        await clean_batch(key=key)
        if not await save2db("batches"):
            raise web.HTTPServiceUnavailable()
    if not await save2db():
        raise web.HTTPServiceUnavailable()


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
        settings.save_settings_store()
    except (ValueError, TypeError, RuntimeError, OSError):
        for key in set(data) | {"visual_diff_delivery", "visual_diff_log_channel"}:
            settings.update_runtime_setting(key, before[key], persist=False)
        raise


async def change(path, data):
    if _bot.shutting_down:
        raise web.HTTPServiceUnavailable()
    action = path.rsplit("/", 1)[1]
    if path.startswith("/api/queue/"):
        await queue_action(action, data)
    elif path.startswith("/api/quarantine/"):
        held = quarantine_utils.held_rows()
        target = data.get("id")
        if (
            data.get("revision") != quarantine_utils.revision(held)
            or target not in held
        ):
            raise web.HTTPConflict()
        if action == "clear" and data.get("confirm") is not True:
            raise web.HTTPBadRequest()
        args = (
            ["replay", target]
            if action == "replay"
            else ["quarantine", "clear", target]
        )
        result = await quarantine_utils.command(args)
        if target in quarantine_utils.held_rows():
            raise web.HTTPConflict()
        return {"message": result}
    elif path == "/api/settings/profile":
        settings.apply_profile(data["profile"])
    elif path == "/api/settings":
        apply_changes(data)
    else:
        raise web.HTTPNotFound()
    return {"ok": True}
