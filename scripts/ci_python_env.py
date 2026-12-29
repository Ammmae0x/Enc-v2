"""Integrity/identity checks for a main-produced CI dependency environment.

GitHub restricts base-branch caches to the base branch; this manifest checks
restored completeness and accidental corruption, not a cryptographic signature
of the cache's publisher. Never use a PR-produced cache for main.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat

_MARKER = ".enc-ci-venv-manifest.json"


def fingerprint(root: Path, base_python: Path, key: str, *, seal: bool = False) -> dict:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid environment root")
    root = root.resolve()
    base_python = base_python.resolve(strict=True)
    if (root / "bin/python").resolve(strict=True) != base_python:
        raise ValueError("unexpected interpreter")
    files = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in dirs + names:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if relative == _MARKER:
                continue
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                target = path.resolve(strict=True)
                if target != base_python and not target.is_relative_to(root):
                    raise ValueError("unexpected external symlink")
                files[relative] = ["link", os.readlink(path)]
            elif stat.S_ISREG(mode):
                # GitHub's unprivileged tar restore applies the runner umask.
                # Canonicalize group/other write bits only on the trusted
                # main-produced environment before sealing, never on restore.
                # Verification still checks every original sealed mode and hash.
                if seal and mode & 0o022:
                    expected_mode = stat.S_IMODE(mode) & ~0o022
                    path.chmod(expected_mode, follow_symlinks=False)
                    mode = path.lstat().st_mode
                    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != expected_mode:
                        raise ValueError("unable to seal file mode")
                with path.open("rb") as stream:
                    files[relative] = ["file", mode & 0o777, hashlib.file_digest(stream, "sha256").hexdigest()]
            elif not stat.S_ISDIR(mode):
                raise ValueError("unexpected special file")
    return {"key": key, "root": str(root), "python": str(base_python), "files": files}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("seal", "verify"))
    parser.add_argument("root", type=Path)
    parser.add_argument("base_python", type=Path)
    parser.add_argument("key")
    args = parser.parse_args()
    try:
        marker = args.root / _MARKER
        if marker.is_symlink():
            raise ValueError("unexpected manifest symlink")
        actual = fingerprint(args.root, args.base_python, args.key, seal=args.operation == "seal")
        if args.operation == "seal":
            marker.write_text(json.dumps(actual, sort_keys=True), encoding="utf-8")
        elif json.loads(marker.read_text(encoding="utf-8")) != actual:
            raise ValueError("environment manifest mismatch")
    except (OSError, ValueError):
        print("CI Python environment identity/integrity check failed")
        return 1
    print(f"CI Python environment {args.operation}: {len(actual['files'])} entries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
