"""Isolated CPU-only NSFW inference. Invoked as a script, not imported by the bot.

The pinned model is MIT-licensed (base SwiftFormer Apache-2.0):
https://huggingface.co/OwenElliott/image-safety-classifier-xs
"""
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

MODELS = {
    "balanced": (
        "swiftformer-xs.onnx",
        "https://huggingface.co/OwenElliott/image-safety-classifier-xs/resolve/"
        "2b33625727f94d117e9896bec2521d8fa030caa2/onnx/image-safety-classifier-xs.onnx",
        13_137_569,
        "8c28c49d9075f3ad15ebdc2961f02d5b3f99be944815b848b49c9f0e6f3fb689",
        "ENC_NSFW_MODEL_PATH",
    ),
    "thorough": (
        "swiftformer-s.onnx",
        "https://huggingface.co/OwenElliott/image-safety-classifier-s/resolve/"
        "68667681a0a99593d9d1abcc70d83b6a400e6406/onnx/image-safety-classifier-s.onnx",
        23_701_765,
        "fef443ed68ae25ed693b6fef9e456071692ed3963cff4168acb39c3de6f017e7",
        "ENC_NSFW_THOROUGH_MODEL_PATH",
    ),
}
MIB = 1024**2
FRAME_SIDE = 224
FRAME_BYTES = FRAME_SIDE * FRAME_SIDE * 3
_phase = "setup"
_restored_sites = 0
_SITE_ROOTS_ENV = "ENC_NSFW_WORKER_SITE_ROOTS"


def _valid_model(path, size, sha256):
    try:
        if path.stat().st_size != size:
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == sha256
    except OSError:
        return False


def _model_path(mode):
    filename, url, size, sha256, path_env = MODELS[mode]
    # An administrator may pre-provision the exact checked model instead.
    if configured := os.environ.get(path_env):
        path = Path(configured)
        if not _valid_model(path, size, sha256):
            raise ValueError("Invalid pre-provisioned visual model")
        return path
    directory = Path(tempfile.gettempdir()) / f"enc-v2-nsfw-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / filename
    # Multiple local bot processes may share the cache; only one may stage it.
    with (directory / "model.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _valid_model(path, size, sha256):
            return path
        temp = path.with_suffix(".part")
        try:
            # Reuse one bounded staging path if a previous worker was killed.
            with temp.open("wb") as output:
                digest = hashlib.sha256()
                total = 0
                # Only a fixed public model is retrieved; no frame or media leaves this process.
                with urlopen(url, timeout=6) as response:
                    while chunk := response.read(64 * 1024):
                        total += len(chunk)
                        if total > size:
                            raise ValueError("Visual model exceeds verified size")
                        digest.update(chunk)
                        output.write(chunk)
            if total != size or digest.hexdigest() != sha256:
                raise ValueError("Visual model checksum mismatch")
            os.replace(temp, path)
            return path
        finally:
            temp.unlink(missing_ok=True)

def _decode_frame(source, stamp, deadline):
    remaining = deadline - time.monotonic()
    if remaining < 2:
        return None
    # Some still-image demuxers produce an empty output even with -ss 0.
    # An explicit zero timestamp is already the start; omit the seek entirely.
    seek = [] if stamp == 0 else ["-ss", str(stamp)]
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
             "-threads", "1", "-filter_threads", "1", *seek, "-i", source,
             "-map", "0:V:0", "-frames:v", "1", "-vf", f"scale={FRAME_SIDE}:{FRAME_SIDE}",
             "-threads", "1", "-pix_fmt", "rgb24", "-vcodec", "rawvideo",
             "-f", "rawvideo", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=min(2.5, remaining - 1), check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0 and len(result.stdout) == FRAME_BYTES:
        return result.stdout
    return None


def _frame_signature(frame):
    """Reject only fully dark frames and exact pixel duplicates, not subtle changes."""
    # FFmpeg already returns one exact RGB24 frame. Avoid PNG encode/decode and
    # importing a second native image runtime inside the bounded worker.
    if not isinstance(frame, bytes) or len(frame) != FRAME_BYTES or max(frame) <= 16:
        return None
    return hashlib.blake2s(frame, digest_size=16).digest()


def _coverage_order(count):
    """Cover both halves and the middle even if slow seeks exhaust the budget."""
    if count <= 1:
        return list(range(count))
    # The quarter points avoid starting on an intro/outro. The midpoint and
    # endpoints then establish broad coverage; fill the widest remaining gaps.
    chosen = list(dict.fromkeys((count // 4, (3 * count) // 4, count // 2, 0, count - 1)))
    while len(chosen) < count:
        boundaries = sorted(chosen)
        start, end = max(zip(boundaries, boundaries[1:]), key=lambda pair: pair[1] - pair[0])
        chosen.append((start + end) // 2)
    return chosen


def _extract(source, timestamps, deadline):
    # Take the same evenly spaced timestamps but in coverage-first order. On
    # slow storage/decoding, a partial scan still reaches multiple video regions.
    # Preserve chronological results and spend extra seeks only after originals.
    frames = [None] * len(timestamps)
    for index in _coverage_order(len(timestamps)):
        if deadline - time.monotonic() < 2:
            return [frame for frame in frames if frame is not None]
        try:
            frames[index] = _decode_frame(source, timestamps[index], deadline)
        except MemoryError:
            # Do not discard the earlier, already bounded samples. If memory
            # failed before any frame, propagate it for a useful diagnostic.
            partial = [frame for frame in frames if frame is not None]
            if not partial:
                raise
            return partial

    if len(frames) < 2:
        return [frame for frame in frames if frame is not None]
    seen = set()
    replaceable = []
    for idx, frame in enumerate(frames):
        signature = _frame_signature(frame)
        if signature is None or signature in seen:
            replaceable.append(idx)
        else:
            seen.add(signature)

    # At most half the original seek budget, one attempt per candidate, and
    # keep the original if no better alternative appears. The model still sees
    # no more than the original 8/16 frames. No decode is concurrent with ONNX.
    budget = min(len(replaceable), len(timestamps) // 2)
    if budget:
        # Spread additional seeks across long black/repeated stretches.
        selected = [replaceable[(2*i + 1) * len(replaceable) // (2*budget)]
                    for i in range(budget)]
        for idx in selected:
            if deadline - time.monotonic() < 3:
                break
            # Stay between original sampling points, never outside their video.
            neighbor = idx + 1 if idx % 2 == 0 and idx + 1 < len(timestamps) else idx - 1
            if neighbor < 0:
                neighbor = 1
            stamp = (3 * timestamps[idx] + timestamps[neighbor]) / 4
            try:
                candidate = _decode_frame(source, stamp, deadline)
            except MemoryError:
                break
            signature = _frame_signature(candidate)
            if signature is not None and signature not in seen:
                frames[idx] = candidate
                seen.add(signature)
    return [frame for frame in frames if frame is not None]


class ModelUnavailable(RuntimeError):
    """Model/runtime setup failed independently of media decoding."""


class InferenceFailed(RuntimeError):
    """No valid scores survived a model inference error."""


def _score_frames(session, frames, deadline):
    import numpy as np

    scores = []
    errors = 0
    consecutive = 0
    allocation_exc = None
    # Exact RGB duplicates are common in static segments even after enhanced
    # sampling. The pinned classifiers are deterministic; keep chronological
    # scores and coverage, but reuse a successful result for identical bytes.
    # Retain at most the 16 already-decoded frame references, never copies.
    score_cache = {}
    for frame in frames:
        if time.monotonic() >= deadline:
            break
        if not isinstance(frame, bytes) or len(frame) != FRAME_BYTES:
            continue
        cached = score_cache.get(frame)
        if cached is not None:
            scores.append(cached)
            consecutive = 0
            continue
        try:
            # The graph includes normalization/softmax and expects RGB 0–255.
            # No PNG decoder or resize is needed after the exact FFmpeg scale.
            rgb = np.frombuffer(frame, dtype=np.uint8).reshape(FRAME_SIDE, FRAME_SIDE, 3)
            pixels = rgb.astype(np.float32).transpose(2, 0, 1)[None, ...]
        except MemoryError as exc:
            errors += 1
            allocation_exc = exc
            break
        try:
            result = session.run(None, {"image": pixels})[0][0]
            # Model card class order is NSFL, NSFW, SFW. Keep NSFL separate.
            if len(result) != 3 or not np.isfinite(result).all() or abs(float(sum(result)) - 1) > 0.02:
                raise ValueError("Unexpected visual model output")
            score = float(result[1])
            if not 0 <= score <= 1:
                raise ValueError("Invalid visual model confidence")
        except Exception as exc:
            # A confirmed allocation failure cannot be cured by repeating the
            # same inference under the same cap. Preserve any valid earlier
            # scores; otherwise tell the parent it was a resource failure.
            errors += 1
            if _allocation_failure(exc):
                allocation_exc = exc
                break
            consecutive += 1
            if consecutive >= 2:
                break
            continue
        scores.append(score)
        if len(score_cache) < 16:
            score_cache[frame] = score
        consecutive = 0
    if errors and not scores:
        if allocation_exc is not None:
            raise InferenceFailed("allocation") from allocation_exc
        raise InferenceFailed("No usable inference result")
    return scores, errors


def _restore_worker_site_roots():
    """Add only parent-resolved installation directories to Python -I."""
    global _restored_sites
    _restored_sites = 0
    try:
        configured = json.loads(os.environ.get(_SITE_ROOTS_ENV, "[]"))
    except (ValueError, TypeError):
        return
    if not isinstance(configured, list) or len(configured) > 16:
        return
    roots, seen = [], set()
    for entry in configured:
        if not isinstance(entry, str) or not os.path.isabs(entry) or len(entry) > 4096:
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
    if not roots:
        return
    # Keep the isolated interpreter's standard-library order. Preserve parent
    # package precedence, then append any remaining isolated site directories.
    prefix, remainder = [], []
    for entry in sys.path:
        if (entry and os.path.isabs(entry)
                and os.path.basename(os.path.normpath(entry)) in ("site-packages", "dist-packages")):
            key = os.path.realpath(entry)
            if key not in seen:
                seen.add(key)
                remainder.append(entry)
        else:
            prefix.append(entry)
    sys.path[:] = prefix + roots + remainder
    _restored_sites = len(roots)


def _scores(model, frames, deadline):
    global _phase
    _phase = "runtime_import"
    # Import only once, after the resource limit and after FFmpeg has exited.
    try:
        _restore_worker_site_roots()
        import onnxruntime as ort

        _phase = "runtime_options"
        ort.disable_telemetry_events()
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.enable_cpu_mem_arena = False
        options.enable_mem_pattern = False
        # These small fixed-input models do not need graph rewrites. In a
        # constrained process, ORT's default optimizer can duplicate tensors
        # during session construction and exhaust address space before inference.
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
        _phase = "runtime_session"
        session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
    except Exception as exc:
        raise ModelUnavailable("runtime_setup") from exc
    _phase = "inference"
    return _score_frames(session, frames, deadline)


def _failure_details(exc):
    """Controlled diagnostic values only; never log a path or exception text."""
    kind = next((name for cls, name in (
        (MemoryError, "memory"), (ImportError, "import"), (OSError, "os"),
        (ValueError, "value"), (TypeError, "type"), (AttributeError, "attribute"),
        (OverflowError, "overflow"), (RuntimeError, "runtime"),
    ) if isinstance(exc, cls)), "other")
    if kind == "other" and type(exc).__module__.startswith("onnxruntime."):
        kind = "runtime"
    errno = getattr(exc, "errno", None) if isinstance(exc, OSError) else None
    return {"failure": "worker", "stage": _phase, "error_kind": kind,
            "errno": errno if type(errno) is int and 0 <= errno <= 4096 else None}


def _allocation_failure(exc):
    """Recognize explicit allocator failures, not arbitrary import/model errors."""
    seen = set()
    for _ in range(4):
        if exc is None or id(exc) in seen:
            break
        seen.add(id(exc))
        if isinstance(exc, MemoryError) or (isinstance(exc, OSError) and exc.errno == errno.ENOMEM):
            return True
        try:
            message = str(exc)[:2048].casefold()
        except Exception:
            message = ""
        if any(marker in message for marker in (
            "std::bad_alloc", "cannot allocate memory", "can't allocate memory",
            "failed to allocate memory", "out of memory", "not enough memory",
            "memory allocation failed", "unable to allocate memory",
        )):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _import_details(exc):
    """Report only known dependency families and exception categories."""
    modules = ("google.protobuf", "onnxruntime", "numpy", "flatbuffers", "packaging",
               "typing_extensions", "importlib_metadata", "protobuf", "google")
    seen = set()
    kind, module = None, None
    for _ in range(4):
        if exc is None or id(exc) in seen:
            break
        seen.add(id(exc))
        if isinstance(exc, ImportError):
            if isinstance(exc, ModuleNotFoundError):
                kind = "module_missing"
            else:
                try:
                    message = str(exc)[:2048].casefold()
                except Exception:
                    message = ""
                kind = kind or ("cannot_import_name" if "cannot import name" in message else "package_import")
            name = getattr(exc, "name", None)
            if isinstance(name, str):
                found = next((x for x in modules if name == x or name.startswith(x + ".")), None)
                module = module or found
        exc = exc.__cause__ or exc.__context__
    return {"import_module": module, "import_kind": kind}


def _setup_failure_details(exc):
    reason = str(exc)
    reason = reason if reason in ("model_prepare", "runtime_setup") else "unknown"
    cause = exc.__cause__ or exc
    details = _failure_details(cause)
    details["failure"] = reason
    allocation = reason == "runtime_setup" and _allocation_failure(cause)
    details["allocation_failure"] = allocation
    fault = "allocation" if allocation else "other"
    if not allocation and isinstance(cause, ImportError):
        try:
            message = str(cause)[:2048].casefold()
        except Exception:
            message = ""
        fault = "native_dependency" if any(marker in message for marker in (
            "cannot open shared object file", "undefined symbol", "glibcxx_", "glibc_",
            "dll load failed", "failed to map segment",
        )) else "import"
        if fault == "native_dependency":
            # Known runtime library basenames only, never an arbitrary path.
            details["native_library"] = next((name for name in (
                "libstdc++.so.6", "libgcc_s.so.1", "libgomp.so.1",
                "libonnxruntime_providers_shared.so", "libc.so.6", "libm.so.6",
            ) if name in message), None)
    details["runtime_fault"] = fault
    details.update(_import_details(cause))
    details["restored_sites"] = _restored_sites
    # Only the worker's own numeric memory counters are exposed. A virtual
    # address space failure can happen with a much lower real RSS.
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmSize:"):
                details["vm_mib"] = round(int(line.split()[1]) / 1024, 1)
                break
    except (OSError, ValueError, MemoryError):
        pass
    try:
        details["peak_rss_mib"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except (OSError, ValueError):
        pass
    return details


def _prepare_only(mode):
    """Warm the verified cache without FFmpeg, ONNX, or any media access."""
    global _phase
    _phase = "setup"
    if mode not in MODELS:
        raise ValueError("Invalid visual model mode")
    cap = 128 * MIB
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    _phase = "model_prepare"
    try:
        _model_path(mode)
    except BlockingIOError:
        print(json.dumps({"prepared": False}))
        return
    except Exception as exc:
        raise ModelUnavailable("model_prepare") from exc
    print(json.dumps({"prepared": True}))


def _scan_frames(model, source, timestamps, deadline, mode, *, probe_only=False):
    """Reserve inference time before spending the full decode budget.

    The thorough model has the larger runtime/session setup cost. Both
    phases remain sequential under the original process and time limits.
    """
    global _phase
    _phase = "frame_extract"
    started = time.monotonic()
    # Keep the existing balanced plan; thorough needs enough time for cold
    # runtime construction and at least some inference after slow seeks.
    reserve = 5 if mode == "thorough" else 2
    frames = ([bytes((127,)) * FRAME_BYTES] if probe_only
              else _extract(source, timestamps, deadline - reserve))
    extracted = time.monotonic()
    scores, errors = _scores(model, frames, deadline) if frames else ([], 0)
    finished = time.monotonic()
    return {
        "scores": scores, "decoded": len(frames), "inference_errors": errors,
        "extract_seconds": round(max(0, extracted - started), 3),
        "runtime_inference_seconds": round(max(0, finished - extracted), 3),
        "deadline_exhausted": len(scores) < len(frames) and finished >= deadline,
    }


def main():
    global _phase
    _phase = "setup"
    if len(sys.argv) == 3 and sys.argv[1] == "--prepare-only":
        return _prepare_only(sys.argv[2])
    if len(sys.argv) == 4 and sys.argv[1] == "--probe-local":
        import importlib.util

        if not importlib.util.find_spec("onnxruntime"):
            print(json.dumps({"status": "runtime_missing"}))
            return
        filename, _, size, checksum, variable = MODELS[sys.argv[3]]
        path = Path("/opt/enc/models") / filename
        if not _valid_model(path, size, checksum):
            print(json.dumps({"status": "cache_unavailable"}))
            return
        os.environ[variable] = str(path)
        sys.argv[1] = "--probe-runtime"
    probe_only = len(sys.argv) == 4 and sys.argv[1] == "--probe-runtime"
    if probe_only:
        limit_text, mode = sys.argv[2:4]
        source, stamp_json = None, "[0]"
    else:
        source, stamp_json, limit_text, mode = sys.argv[1:5]
    limit = int(limit_text)
    if limit not in (384, 512, 768) or mode not in MODELS:
        raise ValueError("Invalid visual process cap")
    # Applies to this process AND its sequential FFmpeg children.
    cap = limit * MIB
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    for key in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"
    timestamps = json.loads(stamp_json)
    if not isinstance(timestamps, list) or not 0 < len(timestamps) <= 16:
        raise ValueError("Invalid NSFW frame plan")
    deadline = time.monotonic() + 15
    _phase = "model_prepare"
    try:
        model = _model_path(mode)
    except BlockingIOError:
        # Another instance is staging the file. Retry other media normally.
        print(json.dumps({"scores": []}))
        return
    except Exception as exc:
        raise ModelUnavailable("model_prepare") from exc
    # One neutral in-memory image exercises the same real ONNX setup and
    # inference without opening or decoding any user media.
    result = _scan_frames(model, source, timestamps, deadline, mode, probe_only=probe_only)
    _phase = "result"
    print(json.dumps({**result,
                      "peak_rss_mib":
                      round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                      "decoder_peak_rss_mib": round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1)}))


if __name__ == "__main__":
    try:
        main()
    except ModelUnavailable as exc:
        print(json.dumps(_setup_failure_details(exc)))
        sys.exit(2)
    except InferenceFailed as exc:
        cause = exc.__cause__ or exc
        details = _failure_details(cause)
        details["failure"] = "inference"
        details["allocation_failure"] = _allocation_failure(cause)
        print(json.dumps(details))
        sys.exit(1)
    except Exception as exc:
        # Never expose a filename, frame, stack trace or arbitrary exception text.
        print(json.dumps(_failure_details(exc)))
        sys.exit(1)
