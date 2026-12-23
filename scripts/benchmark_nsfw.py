"""Offline, aggregate-only evaluation of the Enc-v2 visual NSFW worker.

Use an explicitly labelled, authorized local evaluation set, not a live queue.
The manifest supplies sample timestamps so this measures that sampling plan,
not the bot's automatic selection, metadata rules or Railway deployment.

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
MAX_ITEMS = 1000
MAX_MANIFEST_BYTES = 1024 * 1024


class BenchmarkInputError(ValueError):
    """Controlled input error, safe to report without local paths."""


def load_worker():
    spec = importlib.util.spec_from_file_location("enc_nsfw_worker", WORKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
        if not isinstance(entry, dict) or set(entry) != {"path", "label", "timestamps"}:
            raise BenchmarkInputError(f"Invalid entry {index}")
        label, stamps = entry["label"], entry["timestamps"]
        if label not in ("nsfw", "sfw") or not isinstance(stamps, list) or not 0 < len(stamps) <= max_samples:
            raise BenchmarkInputError(f"Invalid label or frame count in entry {index}")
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
    return items


def verdict(scores, planned):
    # This mirrors the current parent decision: affirmative partial evidence
    # is usable, but an incomplete negative is not a passed safety scan.
    if (not isinstance(scores, list) or not 0 < len(scores) <= planned
            or not all(type(v) in (int, float) and 0 <= v <= 1 for v in scores)):
        return "unavailable"
    if max(scores) >= .85 or sum(v >= .65 for v in scores) >= 2:
        return "flagged"
    if len(scores) < planned:
        return "unavailable"
    return "no_flag"


def run_worker(source, stamps, mode, cap, env):
    start = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-I", str(WORKER), str(source), json.dumps(stamps), str(cap), mode],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, env=env,
    )
    try:
        stdout, _ = proc.communicate(timeout=19)
        if proc.returncode != 0 or len(stdout) > 4096:
            return {"status": "unavailable", "elapsed_seconds": round(time.monotonic() - start, 3)}
        payload = json.loads(stdout)
        scores = payload.get("scores") if isinstance(payload, dict) else None
        status = verdict(scores, len(stamps))
        valid = isinstance(scores, list) and 0 < len(scores) <= len(stamps) and all(
            type(v) in (int, float) and 0 <= v <= 1 for v in scores
        )
        return {"status": status, "elapsed_seconds": round(time.monotonic() - start, 3),
                "sampled": len(scores) if valid else 0, "planned": len(stamps),
                "max_nsfw_score": max(scores) if valid else None,
                "nsfw_scores": scores if valid else []}
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return {"status": "unavailable", "elapsed_seconds": round(time.monotonic() - start, 3)}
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


def summary(rows):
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
    tp, tn, fp, fn = (counts[k] for k in ("tp", "tn", "fp", "fn"))
    return {**counts, "coverage": ratio(tp+tn+fp+fn, len(rows)),
            "positive_recall_scored_only": ratio(tp, tp+fn),
            "positive_recall_all_labelled": ratio(tp, tp+fn+counts["unavailable_positive"]),
            "negative_specificity_scored_only": ratio(tn, tn+fp),
            "negative_specificity_all_labelled": ratio(tn, tn+fp+counts["unavailable_negative"])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--mode", choices=("balanced", "thorough"), default="thorough")
    parser.add_argument("--model", type=Path, required=True, help="Exact pinned local ONNX file")
    parser.add_argument("--cap", type=int, choices=(384, 512, 768), default=384)
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("Run the offline benchmark on Linux or WSL")
    try:
        worker = load_worker()
        _, _, size, digest, model_env = worker.MODELS[args.mode]
        if not worker._valid_model(args.model, size, digest):
            raise BenchmarkInputError("Local model does not match the pinned checksum")
        items = load_manifest(args.manifest, args.mode)
    except (OSError, ValueError, ImportError, TypeError, OverflowError) as exc:
        # Do not print raw exceptions for file paths or parse errors.
        message = str(exc) if isinstance(exc, BenchmarkInputError) else "Could not read local benchmark inputs"
        parser.error(message)
    env = dict(os.environ)
    env[model_env] = str(args.model.resolve())
    env[worker._SITE_ROOTS_ENV] = json.dumps(site.getsitepackages())
    rows = []
    for index, (source, label, stamps) in enumerate(items, 1):
        try:
            result = run_worker(source, stamps, args.mode, args.cap, env)
        except OSError:
            result = {"status": "unavailable"}
        rows.append({"entry": index, "label": label, **result})
    print(json.dumps({"mode": args.mode, "cap_mib": args.cap, "model_sha256": digest,
                      "scope": "explicit offline frame plan; no automatic sampling, metadata or live queue",
                      "summary": summary(rows), "results": rows}, indent=2))


if __name__ == "__main__":
    main()
