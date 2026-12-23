"""Offline, aggregate-only evaluation of the Enc-v2 visual NSFW worker.

Use an explicitly labelled, authorized local evaluation set, not a live queue.
Omit sample timestamps to use the shared video frame planner, or provide an
explicit plan. This does not evaluate metadata rules or Railway deployment.

Example:
    python scripts/benchmark_nsfw.py --manifest labelled.json \
        --mode thorough --model /path/to/swiftformer-s.onnx

Manifest: [{"path": "safe-example.mp4", "label": "sfw", "timestamps": [0.5, 1.5]}]
Only an explicitly pre-provisioned, checksum-verified pinned model is used.
Paths, source media and per-frame images are never included in the report.
"""
import argparse
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import site
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "bot" / "utils" / "nsfw_visual_worker.py"
POLICY = ROOT / "bot" / "utils" / "visual_scan_policy.py"
TIMING = ROOT / "bot" / "utils" / "media_timing.py"
MAX_ITEMS = 1000
MAX_MANIFEST_BYTES = 1024 * 1024


class BenchmarkInputError(ValueError):
    """Controlled input error, safe to report without local paths."""


def load_local_module(name, path):
    # Load the project's standalone modules without importing the bot's
    # configuration, Telegram clients or runtime settings.
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_worker():
    return load_local_module("enc_nsfw_worker", WORKER)


SCAN_POLICY = load_local_module("enc_nsfw_scan_policy", POLICY)
MEDIA_TIMING = load_local_module("enc_media_timing", TIMING)


def source_labels(items):
    """Validate labels by filesystem identity, including hardlinked aliases."""
    labels = {}
    for index, (source, label, _) in enumerate(items, 1):
        metadata = source.stat()
        identity = (metadata.st_dev, metadata.st_ino)
        if identity in labels and labels[identity] != label:
            raise BenchmarkInputError(f"Conflicting label for source in entry {index}")
        labels[identity] = label
    return labels


def load_manifest(path, mode):
    with path.open("rb") as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise BenchmarkInputError("Manifest exceeds 1 MiB")
    data = json.loads(raw)
    if not isinstance(data, list) or not 0 < len(data) <= MAX_ITEMS:
        raise BenchmarkInputError("Manifest must contain 1–1000 labelled entries")
    max_samples = 8 if mode == "balanced" else 16
    items = []
    for index, entry in enumerate(data, 1):
        if not isinstance(entry, dict) or set(entry) not in ({"path", "label"}, {"path", "label", "timestamps"}):
            raise BenchmarkInputError(f"Invalid entry {index}")
        label, stamps = entry["label"], entry.get("timestamps")
        if label not in ("nsfw", "sfw"):
            raise BenchmarkInputError(f"Invalid label in entry {index}")
        if "timestamps" in entry:
            if not isinstance(stamps, list) or not 0 < len(stamps) <= max_samples:
                raise BenchmarkInputError(f"Invalid frame count in entry {index}")
            if not all(type(t) in (int, float) and math.isfinite(t) and t >= 0 for t in stamps):
                raise BenchmarkInputError(f"Invalid timestamp in entry {index}")
            if len(set(stamps)) != len(stamps) or stamps != sorted(stamps):
                raise BenchmarkInputError(f"Timestamps must be unique and ascending in entry {index}")
        source = entry["path"]
        if not isinstance(source, str) or not source or "\0" in source:
            raise BenchmarkInputError(f"Invalid local file in entry {index}")
        full = (path.parent / source).resolve()
        if not full.is_file():
            raise BenchmarkInputError(f"Local media missing in entry {index}")
        items.append((full, label, stamps))
    source_labels(items)
    return items


def load_labelled_directories(sfw_dir, nsfw_dir):
    """Collect only directly contained, explicitly selected local media files."""
    image_ext = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
    video_ext = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".flv"}
    if sfw_dir is not None and nsfw_dir is not None and sfw_dir.resolve() == nsfw_dir.resolve():
        raise BenchmarkInputError("Choose different directories for the two labels")
    items = []
    for directory, label in ((sfw_dir, "sfw"), (nsfw_dir, "nsfw")):
        if directory is None:
            continue
        directory = directory.resolve()
        if not directory.is_dir():
            raise BenchmarkInputError(f"Labelled {label} directory is not available")
        for source in sorted(directory.iterdir(), key=lambda path: (path.name.casefold(), path.name)):
            if source.name.startswith(".") or source.is_symlink() or not source.is_file():
                continue
            suffix = source.suffix.lower()
            if suffix not in image_ext and suffix not in video_ext:
                continue
            items.append((source, label, [0.0] if suffix in image_ext else None))
            if len(items) > MAX_ITEMS:
                raise BenchmarkInputError("Directories exceed 1000 recognized media entries")
    if not items:
        raise BenchmarkInputError("No recognized local media in selected directories")
    source_labels(items)
    return items


def automatic_plan(source, mode):
    """Probe only local metadata and use the same primary-picture timing rules."""
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
             "-show_entries", "format=start_time,duration:format_tags:"
             "stream=codec_type,width,height,start_time,duration,nb_frames:stream_tags:stream_disposition=attached_pic",
             "-of", "json", str(source)],
            capture_output=True, timeout=10, check=False,
        )
        if probe.returncode != 0 or len(probe.stdout) > 2 * 1024 * 1024:
            return [], 0
        payload = json.loads(probe.stdout)
        if not isinstance(payload, dict):
            return [], 0
        fmt = payload.get("format")
        fmt = fmt if isinstance(fmt, dict) else {}
        streams = payload.get("streams")
        streams = streams if isinstance(streams, list) else []
        streams = [stream for stream in streams if isinstance(stream, dict)]
        videos = [stream for stream in streams if stream.get("codec_type") == "video"
                  and not (stream.get("disposition") or {}).get("attached_pic")]
        if not videos:
            return [], 0
        duration = MEDIA_TIMING.container_format_duration(fmt)
        if not duration:
            durations = [MEDIA_TIMING.stream_timeline_extent(stream, fmt) for stream in streams
                         if stream.get("codec_type") == "audio" or stream in videos]
            duration = max(durations, default=0.0)
        # The raw marker preserves the distinction between an explicit container
        # duration and a derived stream end when a video starts late.
        window = {"raw": payload, "format": fmt, "video_streams": videos, "duration": duration}
        start, length = MEDIA_TIMING.visual_track_seek_window(window)
        primary = videos[0]
        return SCAN_POLICY.sample_plan(start, length, int(primary.get("width") or 0),
                                       int(primary.get("height") or 0), mode, frame_count=primary.get("nb_frames"))
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError, OverflowError, AttributeError):
        return [], 0


def verdict(scores, planned):
    return SCAN_POLICY.verdict(scores, planned)

def bounded_number(payload, key):
    value = payload.get(key)
    return value if type(value) in (int, float) and 0 <= value <= 4096 else None


def worker_resources(payload):
    """Keep numeric, per-process measurements only, not arbitrary worker text."""
    return {"worker_peak_rss_mib": bounded_number(payload, "peak_rss_mib"),
            "decoder_peak_rss_mib": bounded_number(payload, "decoder_peak_rss_mib"),
            "decoded": bounded_number(payload, "decoded"),
            "inference_errors": bounded_number(payload, "inference_errors")}


def resource_summary(rows):
    """Separate reported peaks; they do not represent concurrent container RSS."""
    result = {}
    for key in ("worker_peak_rss_mib", "decoder_peak_rss_mib"):
        values = [value for row in rows if (value := bounded_number(row, key)) is not None]
        result[key + "_max"] = max(values, default=None)
        result[key.removesuffix("_mib") + "_reported"] = len(values)
    return result


def run_worker(source, stamps, mode, cap, env):
    start = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-I", str(WORKER), str(source), json.dumps(stamps), str(cap), mode],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, env=env,
    )

    def unavailable(reason, payload=None):
        payload = payload if isinstance(payload, dict) else {}
        stage = payload.get("stage")
        stage = stage if stage in ("setup", "model_prepare", "frame_extract", "runtime_import",
                                   "runtime_options", "runtime_session", "runtime_setup",
                                   "inference", "result") else None
        return {"status": "unavailable", "reason": reason, "stage": stage,
                "elapsed_seconds": round(time.monotonic() - start, 3),
                "sampled": 0, "planned": len(stamps), **worker_resources(payload)}

    try:
        stdout, _ = proc.communicate(timeout=19)
        if len(stdout) > 4096:
            return unavailable("invalid_response")
        try:
            payload = json.loads(stdout)
        except (ValueError, UnicodeError):
            return unavailable("worker_exit" if proc.returncode != 0 else "invalid_response")
        if not isinstance(payload, dict):
            return unavailable("invalid_response")
        if proc.returncode != 0:
            reason = payload.get("failure")
            reason = reason if reason in ("model_prepare", "runtime_setup", "inference", "worker") else "worker_exit"
            return unavailable(reason, payload)
        scores = payload.get("scores")
        status = verdict(scores, len(stamps))
        valid = SCAN_POLICY.valid_scores(scores) and len(scores) <= len(stamps)
        result = {"status": status, "elapsed_seconds": round(time.monotonic() - start, 3),
                  "sampled": len(scores) if valid else 0, "planned": len(stamps),
                  "max_nsfw_score": max(scores) if valid else None,
                  "nsfw_scores": scores if valid else [], **worker_resources(payload)}
        if status == "unavailable":
            result["reason"] = ("no_frames" if scores == [] and result["decoded"] == 0
                                else "incomplete" if valid or scores == [] else "invalid_response")
        return result
    except subprocess.TimeoutExpired:
        return unavailable("timeout")
    except (ValueError, OSError):
        return unavailable("worker_communication")
    finally:
        code = proc.poll()
        # A failed worker may have left a decoder in its own process group.
        # Do not leave resource-consuming children behind on a benchmark error.
        if code != 0:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if code is None:
            proc.communicate()


def summary(rows, *, independent_entries=True):
    counts = {"tp": 0, "tn": 0, "fp": 0, "fn": 0, "unavailable_positive": 0, "unavailable_negative": 0}
    for row in rows:
        positive = row["label"] == "nsfw"
        status = row["status"]
        key = ("unavailable_positive" if positive else "unavailable_negative") if status == "unavailable" else (
            ("tp" if positive else "fp") if status == "flagged" else ("fn" if positive else "tn")
        )
        counts[key] += 1
    def ratio(n, d):
        return round(n / d, 6) if d else None
    def interval(n, d):
        # Wilson 95% interval for independent Bernoulli observations.
        # Repeated filesystem sources are not independent; suppress intervals.
        if not independent_entries or not d:
            return None
        z = 1.959963984540054
        p = n / d
        scale = 1 + z*z/d
        center = (p + z*z/(2*d)) / scale
        spread = z * math.sqrt(p*(1-p)/d + z*z/(4*d*d)) / scale
        return [round(max(0, center-spread), 6), round(min(1, center+spread), 6)]
    tp, tn, fp, fn = (counts[k] for k in ("tp", "tn", "fp", "fn"))
    positives = tp+fn+counts["unavailable_positive"]
    negatives = tn+fp+counts["unavailable_negative"]
    return {**counts, "coverage": ratio(tp+tn+fp+fn, len(rows)),
            "precision_scored": ratio(tp, tp+fp), "f1_scored": ratio(2*tp, 2*tp+fp+fn),
            "accuracy_scored": ratio(tp+tn, tp+tn+fp+fn),
            "accuracy_all_labelled": ratio(tp+tn, len(rows)),
            "positive_recall_scored_only": ratio(tp, tp+fn),
            "positive_recall_all_labelled": ratio(tp, positives),
            "positive_recall_all_labelled_ci95": interval(tp, positives),
            "negative_specificity_scored_only": ratio(tn, tn+fp),
            "negative_specificity_all_labelled": ratio(tn, negatives),
            "negative_specificity_all_labelled_ci95": interval(tn, negatives)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--sfw-dir", type=Path, help="Explicitly labelled safe local directory")
    parser.add_argument("--nsfw-dir", type=Path, help="Explicitly labelled positive local directory")
    parser.add_argument("--mode", choices=("balanced", "thorough"), default="thorough")
    parser.add_argument("--model", type=Path, required=True, help="Exact pinned local ONNX file")
    parser.add_argument("--cap", type=int, choices=(384, 512, 768), default=384)
    args = parser.parse_args(argv)
    using_dirs = args.sfw_dir is not None or args.nsfw_dir is not None
    if (args.manifest is not None) == using_dirs:
        parser.error("Choose a manifest or one or both labelled directories")
    if sys.platform != "linux":
        parser.error("Run the offline benchmark on Linux or WSL")
    try:
        worker = load_worker()
        _, _, size, digest, model_env = worker.MODELS[args.mode]
        if not worker._valid_model(args.model, size, digest):
            raise BenchmarkInputError("Local model does not match the pinned checksum")
        items = load_labelled_directories(args.sfw_dir, args.nsfw_dir) if using_dirs else load_manifest(args.manifest, args.mode)
        unique_sources = len(source_labels(items))
    except (OSError, ValueError, ImportError, TypeError, OverflowError) as exc:
        # Do not print raw exceptions for file paths or parse errors.
        message = str(exc) if isinstance(exc, BenchmarkInputError) else "Could not read local benchmark inputs"
        parser.error(message)
    env = dict(os.environ)
    env[model_env] = str(args.model.resolve())
    env[worker._SITE_ROOTS_ENV] = json.dumps(site.getsitepackages())
    rows = []
    for index, (source, label, stamps) in enumerate(items, 1):
        plan_kind = "automatic" if stamps is None else "explicit"
        if stamps is None:
            stamps, required_cap = automatic_plan(source, args.mode)
            if not stamps or args.cap < required_cap:
                rows.append({"entry": index, "label": label, "plan": plan_kind, "status": "unavailable",
                             "reason": "cap_below_plan" if stamps else "unsupported_profile",
                             "sampled": 0, "planned": len(stamps)})
                continue
        try:
            result = run_worker(source, stamps, args.mode, args.cap, env)
        except OSError:
            result = {"status": "unavailable", "reason": "worker_spawn",
                      "sampled": 0, "planned": len(stamps)}
        rows.append({"entry": index, "label": label, "plan": plan_kind, **result})
    repeated_sources = unique_sources != len(items)
    print(json.dumps({"mode": args.mode, "cap_mib": args.cap, "model_sha256": digest,
                      "scope": "offline shared video planner or explicit frame plan; no metadata classifier or live queue",
                      "entries": len(items), "unique_sources": unique_sources, "repeated_sources": repeated_sources,
                      "summary": summary(rows, independent_entries=not repeated_sources),
                      "resources": resource_summary(rows), "results": rows}, indent=2))


if __name__ == "__main__":
    main()
