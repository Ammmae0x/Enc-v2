"""Read-only diagnostics for a rejected CI virtual environment cache.

Run with the trusted base interpreter, never the rejected environment.
Log only fixed reason labels and counts; no paths, contents, keys or hashes.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import runpy


def inspect_cache(root: Path, base_python: Path, key: str) -> str:
    if root.is_symlink() or not root.is_dir():
        return "invalid_root"
    marker = root / ".enc-ci-venv-manifest.json"
    if marker.is_symlink():
        return "manifest_symlink"
    if not marker.is_file():
        return "manifest_missing"
    try:
        expected = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "manifest_unreadable"
    if not isinstance(expected, dict) or not isinstance(expected.get("files"), dict):
        return "manifest_shape_invalid"
    fingerprint = runpy.run_path(str(Path(__file__).with_name("ci_python_env.py")))["fingerprint"]
    try:
        actual = fingerprint(root, base_python, key)
    except OSError:
        return "fingerprint_io_error"
    except ValueError as exc:
        reasons = {
            "invalid environment root": "invalid_root",
            "unexpected interpreter": "interpreter_mismatch",
            "unexpected external symlink": "external_symlink",
            "unexpected special file": "special_file",
        }
        return reasons.get(str(exc), "fingerprint_invalid")
    counts = Counter()
    for field in ("key", "root", "python"):
        if expected.get(field) != actual[field]:
            counts[field + "_mismatch"] += 1
    old, new = expected["files"], actual["files"]
    counts["missing"] = len(old.keys() - new.keys())
    counts["unexpected"] = len(new.keys() - old.keys())
    for path in old.keys() & new.keys():
        before, after = old[path], new[path]
        if before == after:
            continue
        if not isinstance(before, list):
            counts["invalid_entry"] += 1
        elif len(before) != len(after) or not before or before[0] != after[0]:
            counts["entry_type"] += 1
        elif after[0] == "link":
            counts["symlink_target"] += 1
        else:
            if before[1] != after[1]:
                counts["file_mode"] += 1
            if before[2] != after[2]:
                counts["file_digest"] += 1
    if not any(counts.values()):
        return "manifest_matches"
    return " ".join(f"{name}={count}" for name, count in sorted(counts.items()) if count)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("base_python", type=Path)
    parser.add_argument("key")
    args = parser.parse_args()
    print("CI Python cache diagnosis: " + inspect_cache(args.root, args.base_python, args.key))


if __name__ == "__main__":
    main()
