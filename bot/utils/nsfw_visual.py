"""Resource-aware, optional NSFW frame classification. No model in the bot process."""
from bot.utils.process_lifecycle import reap_child, spawn_child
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
from bot.utils import visual_scan_policy

LOG = logging.getLogger(__name__)
_MIB = 1024**2
_SLOT = asyncio.Lock()
_WORKER = Path(__file__).with_name("nsfw_visual_worker.py")
_SITE_ROOTS_ENV = "ENC_NSFW_WORKER_SITE_ROOTS"
_FAILURE_BACKOFF = 300
_TRANSIENT_BACKOFF = 15
# Leave time for the 17-second model worker and the 20-second caller deadline.
_MEDIA_SLOT_WAIT = 1.0
_failed_until = {}
# Immutable tuple; read-only dashboard snapshot can be taken from another thread.
_active_scan = None


class ModelUnavailable(RuntimeError):
    """Model setup or an explicitly identified resource failure before a usable score."""

    def __init__(self, reason, *, allocation_failure=False, stage="unknown", error_kind="unknown"):
        super().__init__(reason)
        self.reason = reason
        self.allocation_failure = allocation_failure is True
        self.stage = stage
        self.error_kind = error_kind

class _DecodedNoScores(list):
    """An empty, source-specific result with decoded frames but no inference."""


class WorkerMemoryPressure(RuntimeError):
    """A running model worker was stopped by the container RAM guard."""


def scan_status():
    """Return a small, non-media preflight snapshot only while a worker is active."""
    active = _active_scan
    if active is None:
        return None
    mode, samples = active
    return {"kind": "nsfw_visual", "mode": mode, "samples": samples}



def _plan(profile, mode):
    from bot.utils.media_profile import visual_track_seek_window

    start, duration = visual_track_seek_window(profile)
    if not math.isfinite(duration) or duration <= 0:
        return [], 0
    width, height = int(profile.get("width") or 0), int(profile.get("height") or 0)
    primary = next((stream for stream in profile.get("video_streams") or []
                    if isinstance(stream, dict) and not (stream.get("disposition") or {}).get("attached_pic")), {})
    return visual_scan_policy.sample_plan(start, duration, width, height, mode,
                                          frame_count=primary.get("nb_frames"))


def _valid_scores(scores):
    return visual_scan_policy.valid_scores(scores)


def _positive_score(scores):
    return visual_scan_policy.positive_score(scores)


def _headroom(required):
    try:
        memory = read_container_memory()
        # Do not trust host-wide free memory on Railway when the cgroup is unavailable.
        railway = any(k in os.environ for k in (
            "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_ID", "RAILWAY_SERVICE_ID",
        ))
        if railway and (
            memory.get("source") not in ("cgroup_v1", "cgroup_v2")
            or memory.get("explicit_limit") is False
        ):
            return False
        avail_b = memory.get("available_bytes")
        if avail_b is None:
            avail_b = memory.get("free_bytes")
        return int(avail_b or 0) >= required * _MIB
    except Exception:
        LOG.debug("Unable to establish free memory for visual NSFW scan", exc_info=True)
        return False


def _retry_headroom(required):
    """An increased address-space cap requires verified cgroup headroom, even locally."""
    try:
        memory = read_container_memory(require_explicit_limit=True)
        avail_b = memory.get("available_bytes")
        if avail_b is None:
            avail_b = memory.get("free_bytes")
        return (memory.get("source") in ("cgroup_v1", "cgroup_v2")
                and int(avail_b or 0) >= required * _MIB)
    except Exception:
        return False


def _bounded_number(details, key):
    value = details.get(key)
    return value if type(value) in (int, float) and 0 <= value <= 4096 else None


def _stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass


async def _read_worker_stdout(proc):
    """Read at most one byte beyond the JSON response limit and drain the pipe."""
    output = bytearray()
    oversized = False
    while chunk := await proc.stdout.read(4096):
        if not oversized:
            output.extend(chunk[:4097 - len(output)])
            if len(output) > 4096:
                oversized = True
                # An invalid response should not continue growing parent RAM
                # (or let a broken worker run until its full timeout).
                _stop_group(proc)
        # Continue draining buffered bytes after killing the process group so
        # asyncio can finish waiting for the child and close its transport.
    await proc.wait()
    return bytes(output), None


async def _reap_worker(proc, task):
    """Keep memory-admission slots held until the worker and its pipe are drained."""
    if not task.done() or proc.returncode is None:
        _stop_group(proc)

    if task.done() and proc.returncode is not None:
        if not task.cancelled():
            task.exception()
        return
    await reap_child(proc, readers=(task,), stopped=True)


def _worker_site_roots():
    """Preserve installed package directories, never cwd or arbitrary PYTHONPATH."""
    roots = []
    seen = set()
    for entry in sys.path:
        if not isinstance(entry, str) or not os.path.isabs(entry):
            continue
        path = os.path.normpath(entry)
        if os.path.basename(path) not in ("site-packages", "dist-packages"):
            continue
        try:
            key = os.path.realpath(path)
            if key in seen or not os.path.isdir(path):
                continue
        except (OSError, ValueError):
            continue
        seen.add(key)
        roots.append(path)
        if len(roots) >= 16:
            break
    return roots


def _worker_environment():
    env = dict(os.environ)
    # -I still excludes cwd, script directory and unconstrained PYTHONPATH;
    # explicitly carry only the parent's installed-package search directories.
    env[_SITE_ROOTS_ENV] = json.dumps(_worker_site_roots())
    return env


async def _run_worker(src, stamps, cap, mode="balanced"):
    args = ("--probe-runtime", str(cap), mode) if src is None else (
        str(src), json.dumps(stamps), str(cap), mode
    )
    proc = await spawn_child(asyncio.create_subprocess_exec,
        sys.executable, "-I", str(_WORKER), *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True, env=_worker_environment(),
    )
    task = asyncio.create_task(_read_worker_stdout(proc))
    try:
        async with asyncio.timeout(17):
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                guard = _retry_headroom if cap == 512 else _headroom
                if not task.done() and not guard(128):
                    LOG.info("Visual NSFW scan stopped: container memory headroom dropped")
                    raise WorkerMemoryPressure("memory")
        stdout, _ = task.result()
        if len(stdout) > 4096:
            LOG.warning("Visual NSFW %s worker returned oversized output", mode)
            return None
        try:
            payload = json.loads(stdout)
        except (ValueError, UnicodeError):
            payload = None
        if proc.returncode == 2:
            details = payload if isinstance(payload, dict) else {}
            reason = details.get("failure")
            reason = reason if reason in ("model_prepare", "runtime_setup") else "unknown"
            stage = details.get("stage")
            stage = stage if stage in ("setup", "model_prepare", "runtime_import",
                                       "runtime_options", "runtime_session") else "unknown"
            kind = details.get("error_kind")
            kind = kind if kind in ("memory", "import", "os", "value", "type", "attribute",
                                    "overflow", "runtime", "other") else "unknown"
            allocation = reason == "runtime_setup" and details.get("allocation_failure") is True
            fault = details.get("runtime_fault")
            fault = fault if fault in ("allocation", "native_dependency", "import", "other") else "unknown"
            errno = details.get("errno")
            errno = errno if type(errno) is int and 0 <= errno <= 4096 else None
            library = details.get("native_library")
            library = library if library in ("libstdc++.so.6", "libgcc_s.so.1", "libgomp.so.1",
                                              "libonnxruntime_providers_shared.so", "libc.so.6",
                                              "libm.so.6") else None
            module = details.get("import_module")
            module = module if module in ("onnxruntime", "numpy", "flatbuffers", "packaging",
                                          "google.protobuf", "google", "typing_extensions",
                                          "importlib_metadata", "protobuf") else None
            import_kind = details.get("import_kind")
            import_kind = import_kind if import_kind in ("module_missing", "cannot_import_name",
                                                         "package_import") else None
            LOG.warning("Visual NSFW %s model unavailable: reason=%s stage=%s error=%s "
                        "fault=%s allocation=%s errno=%s vm_mib=%s peak_rss_mib=%s library=%s "
                        "import_module=%s import_kind=%s restored_sites=%s",
                        mode, reason, stage, kind, fault, allocation, errno,
                        _bounded_number(details, "vm_mib"), _bounded_number(details, "peak_rss_mib"),
                        library, module, import_kind, _bounded_number(details, "restored_sites"))
            raise ModelUnavailable(reason, allocation_failure=allocation, stage=stage, error_kind=kind)
        if proc.returncode != 0:
            reason = payload.get("failure") if isinstance(payload, dict) else None
            reason = reason if reason in ("inference", "worker") else "unknown"
            details = payload if isinstance(payload, dict) else {}
            stage = details.get("stage")
            kind = details.get("error_kind")
            errno = details.get("errno")
            stage = stage if stage in ("setup", "model_prepare", "frame_extract", "runtime_setup", "inference", "result") else "unknown"
            kind = kind if kind in ("memory", "import", "os", "value", "type", "attribute", "overflow", "runtime", "other") else "unknown"
            errno = errno if type(errno) is int and 0 <= errno <= 4096 else None
            allocation = reason == "inference" and details.get("allocation_failure") is True
            LOG.warning("Visual NSFW %s worker failed: exit=%s reason=%s stage=%s error=%s errno=%s allocation=%s",
                        mode, proc.returncode, reason, stage, kind, errno, allocation)
            if allocation:
                raise ModelUnavailable("inference", allocation_failure=True, stage=stage, error_kind=kind)
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("scores"), list):
            LOG.warning("Visual NSFW %s worker returned an invalid response", mode)
            return None
        scores = payload["scores"]
        def numeric(key):
            value = payload.get(key)
            return value if type(value) in (int, float) and 0 <= value <= 4096 else None
        LOG.info("Visual NSFW %s worker completed: scored=%d/%d decoded=%s inference_errors=%s "
                 "worker_peak_mib=%s decoder_peak_mib=%s extract_s=%s runtime_inference_s=%s deadline_exhausted=%s",
                 mode, len(scores), len(stamps), numeric("decoded"), numeric("inference_errors"),
                 numeric("peak_rss_mib"), numeric("decoder_peak_rss_mib"),
                 numeric("extract_seconds"), numeric("runtime_inference_seconds"),
                 payload.get("deadline_exhausted") is True)
        decoded = payload.get("decoded")
        if not scores and type(decoded) is int and 0 < decoded <= len(stamps):
            return _DecodedNoScores()
        return scores
    except TimeoutError:
        LOG.info("Visual NSFW %s worker exceeded its time budget", mode)
        return None
    except (ValueError, OSError):
        LOG.warning("Visual NSFW %s worker communication failed", mode)
        return None
    finally:
        await _reap_worker(proc, task)


async def _prepare_model_cache(mode, timeout):
    """Download or verify a model in a small, independently reaped process."""
    proc = await spawn_child(asyncio.create_subprocess_exec,
        sys.executable, "-I", str(_WORKER), "--prepare-only", mode,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True, env=_worker_environment(),
    )
    task = asyncio.create_task(_read_worker_stdout(proc))
    try:
        async with asyncio.timeout(timeout):
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                if not task.done() and not _headroom(128):
                    LOG.info("Visual NSFW cache warmup stopped: low memory headroom")
                    raise WorkerMemoryPressure("memory")
        stdout, _ = task.result()
        if proc.returncode != 0 or len(stdout) > 4096:
            return False
        payload = json.loads(stdout)
        return isinstance(payload, dict) and payload.get("prepared") is True
    except (TimeoutError, OSError, ValueError):
        return False
    finally:
        await _reap_worker(proc, task)


def _has_active_encoders() -> bool:
    try:
        from bot.workers.encoders.encode import get_all_active_encoders

        return bool(get_all_active_encoders())
    except Exception:
        return False


async def warm_visual_model(mode):
    """Use the existing startup grace period to avoid consuming scan time later."""
    if mode not in ("balanced", "thorough") or sys.platform != "linux" or _SLOT.locked():
        return
    if _has_active_encoders():
        LOG.info("Visual NSFW cache warmup skipped while an encoder is active")
        return
    try:
        if not importlib.util.find_spec("onnxruntime") or not _headroom(256):
            return
        # The existing startup queue grace period is 30 seconds. This optional
        # cache-only task has a shorter total limit and never performs inference.
        deadline = time.monotonic() + 25
        async with _SLOT:
            for chosen in (("thorough", "balanced") if mode == "thorough" else ("balanced",)):
                remaining = deadline - time.monotonic()
                if remaining < 5 or not _headroom(256) or _has_active_encoders():
                    break
                try:
                    prepared = await _prepare_model_cache(chosen, remaining)
                except WorkerMemoryPressure:
                    break
                except OSError:
                    prepared = False
                LOG.info("Visual NSFW %s cache warmup: %s", chosen,
                         "ready" if prepared else "not ready; scan will retry normally")
    except (OSError, ImportError, RuntimeError, ValueError):
        LOG.info("Visual NSFW cache warmup unavailable; scan will retry normally")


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


class _ProbeBusy(Exception):
    pass


async def _probe_while_idle(coro, idle, deadline):
    if not idle():
        coro.close()
        raise _ProbeBusy()
    task = asyncio.create_task(coro)
    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                if not idle():
                    raise _ProbeBusy()
            return task.result()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def probe_runtime(mode, idle):
    """Explicit, opt-in model diagnostic using a synthetic frame, not user media.

    It does not enable the feature, change settings or poison scan cooldowns.
    The caller must provide a live idle predicate. All work shares the existing
    scan/media gates and is stopped if that predicate changes.
    """
    def outcome(status, **details):
        return {"ok": status == "ready", "status": status, "mode": mode, **details}

    if mode not in ("balanced", "thorough") or sys.platform != "linux":
        return outcome("runtime_missing")
    if not idle() or _SLOT.locked():
        return outcome("busy")
    try:
        if not importlib.util.find_spec("onnxruntime"):
            return outcome("runtime_missing")
    except (ImportError, ValueError):
        return outcome("runtime_missing")
    if not _headroom(384 + 128):
        return outcome("memory")

    async with _SLOT:
        if not idle() or not await _acquire_media_slot():
            return outcome("busy")
        try:
            if not idle():
                return outcome("busy")
            deadline = time.monotonic() + 25
            # Cache preparation is a bounded, smaller child and never loads
            # the inference runtime. Retry a cold cache here, not on a video.
            ready = await _probe_while_idle(_prepare_model_cache(mode, 15), idle, deadline)
            if not ready:
                return outcome("cache_unavailable")
            if not _headroom(384 + 128):
                return outcome("memory")
            cap = 384
            for _ in range(2):
                try:
                    scores = await _probe_while_idle(_run_worker(None, [0], cap, mode), idle, deadline)
                    if _valid_scores(scores) and len(scores) == 1:
                        return outcome("ready", cap_mib=cap)
                    return outcome("incomplete", cap_mib=cap)
                except WorkerMemoryPressure:
                    return outcome("memory", cap_mib=cap)
                except ModelUnavailable as exc:
                    if (cap == 384 and exc.allocation_failure
                            and exc.reason in ("runtime_setup", "inference")
                            and deadline - time.monotonic() >= 4
                            and _retry_headroom(512 + 128)):
                        cap = 512
                        continue
                    return outcome("failed", cap_mib=cap, reason=exc.reason, stage=exc.stage,
                                   error_kind=exc.error_kind, allocation_failure=exc.allocation_failure)
            return outcome("incomplete", cap_mib=cap)
        except _ProbeBusy:
            return outcome("busy")
        except WorkerMemoryPressure:
            return outcome("memory")
        except TimeoutError:
            return outcome("timeout")
        except (OSError, ValueError, RuntimeError):
            return outcome("failed")
        finally:
            _MEDIA_SLOT.release()


async def visual_score(src, profile, mode, *, outcome=None):
    """Return an affirmative score; optionally capture this attempt's bounded status."""
    global _active_scan

    def record(status, reason=None, samples=None, planned=None):
        if outcome is not None:
            outcome.clear()
            outcome.update(status=status, mode=mode)
            if reason:
                outcome["reason"] = reason
            if samples is not None:
                outcome["samples"] = samples
                if planned is not None and samples < planned:
                    outcome["planned"] = planned

    # A caller timeout or unexpected error should never look like a negative scan.
    record("unavailable", "incomplete")
    if mode not in ("balanced", "thorough") or sys.platform != "linux":
        record("skipped", "unsupported")
        return None
    if _SLOT.locked():
        LOG.info("Visual NSFW scan skipped: another scan is active")
        record("skipped", "busy")
        return None
    if time.monotonic() < _failed_until.get(mode, 0.0):
        if mode == "thorough" and time.monotonic() >= _failed_until.get("balanced", 0.0):
            LOG.info("Visual NSFW thorough mode cooling down; using balanced")
            mode = "balanced"
        else:
            LOG.info("Visual NSFW %s scan skipped: retry cooldown", mode)
            record("skipped", "cooldown")
            return None
    try:
        if not importlib.util.find_spec("onnxruntime"):
            LOG.warning("Visual NSFW scan skipped: ONNX runtime is unavailable")
            record("unavailable", "runtime")
            return None
        if not isinstance(src, (str, os.PathLike)) or not await asyncio.to_thread(os.path.isfile, src):
            LOG.info("Visual NSFW scan skipped: local source unavailable")
            record("skipped", "source")
            return None
        stamps, cap = _plan(profile, mode)
    except (OSError, ImportError, TypeError, ValueError, OverflowError):
        LOG.info("Visual NSFW scan skipped: source profile or runtime unavailable")
        record("unavailable", "source")
        return None
    if not stamps or _SLOT.locked():
        LOG.info("Visual NSFW scan skipped: invalid frame plan or another scan active")
        record("skipped", "busy" if _SLOT.locked() else "source")
        return None
    async with _SLOT:
        if not _headroom(cap + 128):
            LOG.info("Visual NSFW scan skipped: insufficient container memory headroom")
            record("skipped", "memory")
            return None
        if not await _acquire_media_slot():
            LOG.info("Visual NSFW scan skipped: media sampler remained busy")
            record("skipped", "busy")
            return None
        try:
            # RAM may have changed while waiting for another media operation.
            if not _headroom(cap + 128):
                LOG.info("Visual NSFW scan skipped: insufficient container memory headroom")
                record("skipped", "memory")
                return None
            started = time.monotonic()
            planned = len(stamps)
            _active_scan = (mode, planned)

            async def attempt(attempt_mode, plan, attempt_cap):
                LOG.info("Visual NSFW %s scan started: planned=%d cap=%d MiB",
                         attempt_mode, len(plan), attempt_cap)
                try:
                    return await _run_worker(src, plan, attempt_cap, attempt_mode), None
                except (ModelUnavailable, WorkerMemoryPressure) as exc:
                    return None, exc
                except (OSError, ValueError, RuntimeError):
                    return None, None

            def shared_runtime_import_failure(failure):
                return (isinstance(failure, ModelUnavailable) and failure.reason == "runtime_setup"
                        and failure.stage == "runtime_import" and not failure.allocation_failure)

            def cooldown(attempt_mode, failure):
                if isinstance(failure, ModelUnavailable):
                    until = time.monotonic() + _FAILURE_BACKOFF
                    # A non-allocation import failure is independent of the
                    # model file: another job cannot fix it by selecting the
                    # other mode. Share only this runtime cooldown.
                    affected = ("balanced", "thorough") if shared_runtime_import_failure(failure) else (attempt_mode,)
                    for affected_mode in affected:
                        _failed_until[affected_mode] = max(until, _failed_until.get(affected_mode, 0.0))
                    LOG.warning("Visual NSFW %s model unavailable; %s retry cooldown",
                                attempt_mode, "shared runtime" if len(affected) == 2 else "model")
                elif time.monotonic() >= _failed_until.get(attempt_mode, 0.0):
                    _failed_until[attempt_mode] = time.monotonic() + _TRANSIENT_BACKOFF

            try:
                scores, failure = await attempt(mode, stamps, cap)
                retried = False
                remaining = 17 - (time.monotonic() - started)
                # A 384 MiB address-space cap is not a 384 MiB RSS limit. Only
                # explicit ONNX allocation failures can use the small
                # 512 MiB step, and only with verified cgroup headroom. The
                # first worker has already been reaped; at most two attempts
                # share the original 17-second budget.
                if (scores is None and isinstance(failure, ModelUnavailable) and failure.allocation_failure
                        and failure.reason in ("runtime_setup", "inference") and cap == 384
                        and remaining >= 8 and _retry_headroom(512 + 128)):
                    retried = True
                    LOG.info("Visual NSFW %s allocation failure; trying bounded 512 MiB worker", mode)
                    try:
                        async with asyncio.timeout(remaining):
                            scores, retry_failure = await attempt(mode, stamps, 512)
                            failure = retry_failure or failure
                    except TimeoutError:
                        scores = None

                if scores is None:
                    cooldown(mode, failure)
                    # If the runtime itself cannot import, Balanced uses the
                    # same runtime and cannot recover. Other failures can
                    # still fall back to the smaller model, within the cap.
                    shared_import_failure = shared_runtime_import_failure(failure)
                    remaining = 17 - (time.monotonic() - started)
                    if (not retried and not shared_import_failure and not isinstance(failure, WorkerMemoryPressure)
                            and mode == "thorough" and remaining >= 8
                            and time.monotonic() >= _failed_until.get("balanced", 0.0)
                            and _headroom(cap + 128)):
                        fallback, fallback_cap = _plan(profile, "balanced")
                        if fallback and fallback_cap == cap:
                            LOG.info("Visual NSFW thorough incomplete; attempting bounded balanced fallback")
                            planned = len(fallback)
                            _active_scan = ("balanced", planned)
                            mode = "balanced"
                            try:
                                async with asyncio.timeout(remaining):
                                    scores, fallback_failure = await attempt("balanced", fallback, cap)
                            except TimeoutError:
                                scores, fallback_failure = None, None
                            if scores is None:
                                cooldown("balanced", fallback_failure)
                                failure = fallback_failure
            finally:
                _active_scan = None
            if scores is None:
                LOG.info("Visual NSFW scan did not complete; using metadata during brief retry cooldown")
                reason = "incomplete"
                if isinstance(failure, WorkerMemoryPressure):
                    reason = "memory"
                elif isinstance(failure, ModelUnavailable):
                    if failure.allocation_failure:
                        reason = "allocation"
                    elif failure.reason == "runtime_setup":
                        reason = "runtime"
                record("unavailable", reason)
                return None
            if not isinstance(scores, list) or not scores:
                # A source-specific empty result cannot suppress scans for other files.
                if isinstance(scores, _DecodedNoScores):
                    LOG.info("Visual NSFW scan decoded frames but did not score any; using metadata")
                    record("unavailable", "incomplete", samples=0, planned=planned)
                else:
                    LOG.info("Visual NSFW scan had no usable frames; using metadata")
                    record("unavailable", "no_frames")
                return None
            if not _valid_scores(scores) or len(scores) > planned:
                LOG.warning("Visual NSFW scan returned invalid scores or coverage; using metadata")
                record("unavailable", "invalid")
                return None
            score = _positive_score(scores)
            status = visual_scan_policy.verdict(scores, planned)
            LOG.info("Visual NSFW scan: %d sampled frame(s), max=%.3f, >=0.65=%d, %s",
                     len(scores), max(scores), sum(v >= 0.65 for v in scores),
                     "flagged" if score is not None else "no affirmative result")
            if status == "unavailable":
                # A decode, inference or deadline interruption can still yield
                # valid positive evidence, but not a completed negative scan.
                LOG.info("Visual NSFW scan incomplete: scored=%d/%d; no affirmative result",
                         len(scores), planned)
                record("unavailable", "incomplete", samples=len(scores), planned=planned)
                return None
            record(status, samples=len(scores), planned=planned)
            return score
        finally:
            _MEDIA_SLOT.release()
