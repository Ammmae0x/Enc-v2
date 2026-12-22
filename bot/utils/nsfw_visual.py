"""Resource-aware, optional NSFW frame classification. No model in the bot process."""
import asyncio
import importlib.util
import json
import logging
import math
import os
from pathlib import Path
import signal
import sys
import time

from bot.utils.telemetry import read_container_memory
from bot.utils.media_sampling import _SLOT as _MEDIA_SLOT

LOG = logging.getLogger(__name__)
_MIB = 1024**2
_SLOT = asyncio.Lock()
_WORKER = Path(__file__).with_name("nsfw_visual_worker.py")
_FAILURE_BACKOFF = 300
_TRANSIENT_BACKOFF = 15
# Leave time for the 17-second model worker and the 20-second caller deadline.
_MEDIA_SLOT_WAIT = 1.0
_failed_until = {}
# Immutable tuple; read-only dashboard snapshot can be taken from another thread.
_active_scan = None


class ModelUnavailable(RuntimeError):
    """The model itself could not be prepared, rather than a single media failure."""

def scan_status():
    """Return a small, non-media preflight snapshot only while a worker is active."""
    active = _active_scan
    if active is None:
        return None
    mode, samples = active
    return {"kind": "nsfw_visual", "mode": mode, "samples": samples}



def _plan(profile, mode):
    from bot.utils.media_profile import visual_track_duration, visual_track_start_offset

    start = visual_track_start_offset(profile)
    duration = min(visual_track_duration(profile), float(profile.get("duration") or 0) - start)
    if not math.isfinite(duration) or duration <= 0:
        return [], 0
    width, height = int(profile.get("width") or 0), int(profile.get("height") or 0)
    pixels = width * height
    if min(width, height) <= 0 or pixels > 4096 * 2160:
        return [], 0
    # Larger decoder surfaces require a distinct cap and more cgroup headroom.
    cap = 384 if pixels <= 1920 * 1080 else 768
    count = 16 if mode == "thorough" else 8
    count = min(count, max(1, math.ceil(duration * 4)))
    return [start + duration * (i + 0.5) / count for i in range(count)], cap


def _positive_score(scores):
    if not isinstance(scores, list) or not scores or len(scores) > 16:
        return None
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or
           not math.isfinite(v) or not 0 <= v <= 1 for v in scores):
        return None
    highest = float(max(scores))
    # Conservative single-frame signal or corroboration across sampled frames.
    if highest >= 0.85 or sum(v >= 0.65 for v in scores) >= 2:
        return highest
    return None


def _headroom(required):
    try:
        memory = read_container_memory()
        # Do not trust host-wide free memory on Railway when the cgroup is unavailable.
        railway = any(k in os.environ for k in (
            "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_ID", "RAILWAY_SERVICE_ID",
        ))
        if railway and memory.get("source") not in ("cgroup_v1", "cgroup_v2"):
            return False
        return int(memory.get("free_bytes") or 0) >= required * _MIB
    except Exception:
        LOG.debug("Unable to establish free memory for visual NSFW scan", exc_info=True)
        return False


def _stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def _run_worker(src, stamps, cap, mode="balanced"):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(_WORKER), str(src), json.dumps(stamps), str(cap), mode,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    task = asyncio.create_task(proc.communicate())
    try:
        async with asyncio.timeout(17):
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                if not task.done() and not _headroom(128):
                    LOG.info("Visual NSFW scan stopped: container memory headroom dropped")
                    return None
        stdout, _ = task.result()
        if proc.returncode == 2:
            raise ModelUnavailable("Visual model could not be prepared")
        if proc.returncode != 0 or len(stdout) > 4096:
            return None
        payload = json.loads(stdout)
        return payload.get("scores") if isinstance(payload, dict) else None
    except (TimeoutError, ValueError, OSError):
        return None
    finally:
        if not task.done() or proc.returncode is None:
            _stop_group(proc)
        if not task.done():
            await task
        if proc.returncode is None:
            await proc.wait()


async def _acquire_media_slot():
    """Wait briefly for a queued screenshot/probe without overlapping decoding."""
    deadline = time.monotonic() + _MEDIA_SLOT_WAIT
    # The semaphore's locked() also accounts for queued waiters. Polling
    # preserves their priority and never starts a second sampling process.
    waited = False
    while _MEDIA_SLOT.locked():
        waited = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(0.05, remaining))
    if waited and time.monotonic() >= deadline:
        return False
    # Uncontended semaphore acquisition does not yield between this check and
    # the acquisition (both run on the same event loop).
    await _MEDIA_SLOT.acquire()
    return True


async def visual_score(src, profile, mode):
    """Return an affirmative NSFW score only; None also covers skipped/unknown."""
    global _active_scan
    if mode not in ("balanced", "thorough") or sys.platform != "linux":
        return None
    if _SLOT.locked() or time.monotonic() < _failed_until.get(mode, 0.0):
        return None
    try:
        if not isinstance(src, (str, os.PathLike)) or not importlib.util.find_spec("onnxruntime") or not await asyncio.to_thread(os.path.isfile, src):
            return None
        stamps, cap = _plan(profile, mode)
    except (OSError, ImportError, TypeError, ValueError, OverflowError):
        return None
    if not stamps or _SLOT.locked():
        return None
    async with _SLOT:
        if not _headroom(cap + 128):
            LOG.info("Visual NSFW scan skipped: insufficient container memory headroom")
            return None
        if not await _acquire_media_slot():
            LOG.info("Visual NSFW scan skipped: media sampler remained busy")
            return None
        try:
            # RAM may have changed while waiting for another media operation.
            if not _headroom(cap + 128):
                LOG.info("Visual NSFW scan skipped: insufficient container memory headroom")
                return None
            _active_scan = (mode, len(stamps))
            try:
                scores = await _run_worker(src, stamps, cap, mode)
            except ModelUnavailable:
                _failed_until[mode] = time.monotonic() + _FAILURE_BACKOFF
                LOG.warning("Visual NSFW model unavailable; using metadata during model retry cooldown")
                return None
            except (OSError, ValueError, RuntimeError):
                scores = None
            finally:
                _active_scan = None
            if scores is None:
                # Timeouts and resource drops are transient, not a broken installed model.
                _failed_until[mode] = time.monotonic() + _TRANSIENT_BACKOFF
                LOG.info("Visual NSFW scan did not complete; using metadata during brief retry cooldown")
                return None
            if not isinstance(scores, list) or not scores:
                # An unreadable/too-short video cannot suppress scans for other files.
                LOG.info("Visual NSFW scan had no usable frames; using metadata")
                return None
            score = _positive_score(scores)
            LOG.info("Visual NSFW scan: %d sampled frame(s), %s",
                     len(scores), "flagged" if score is not None else "no affirmative result")
            return score
        finally:
            _MEDIA_SLOT.release()
