"""Select reusable CI APT archives by fresh index digest, not cache trust.

The input must be the output of APT's --print-uris command with SHA256
requested and an empty archive directory, *after* its normal index update.
No cached metadata or checksums are used. Missing/malformed plans opt out.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import shlex
import stat
import tempfile

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.%+~_:-]*\.deb\Z")
_DIGEST = re.compile(r"SHA256:([0-9a-fA-F]{64})\Z", re.IGNORECASE)
_MIRROR_PREFIXES = ("mirror+file:/etc/apt/apt-mirrors.txt/", "mirror+file:///etc/apt/apt-mirrors.txt/")


class PlanError(ValueError):
    """Sanitized reason for declining an optional cache plan."""


def parse_plan(text: str) -> dict[str, tuple[int, str]]:
    result = {}
    for line in text.splitlines():
        if not line.startswith("'"):
            continue
        fields = shlex.split(line)
        if len(fields) != 4:
            raise PlanError("invalid archive line")
        uri, filename, size_raw, digest_raw = fields
        digest = _DIGEST.fullmatch(digest_raw)
        # Ubuntu hosted runners use an APT-managed mirror list. This
        # URI is an identity in the signed plan, never fetched by this
        # helper. Ordinary file:// sources are still not accepted.
        if not uri.startswith(("http://", "https://", *_MIRROR_PREFIXES)):
            raise PlanError("unsupported archive URI scheme")
        if not _NAME.fullmatch(filename):
            raise PlanError("invalid archive filename")
        if not digest:
            raise PlanError("missing SHA256 archive digest")
        if not size_raw.isdecimal():
            raise PlanError("invalid archive size")
        size = int(size_raw)
        if size <= 0:
            raise PlanError("invalid archive size")
        identity = (size, digest[1].lower())
        if filename in result and result[filename] != identity:
            raise PlanError("conflicting archive identities")
        result[filename] = identity
    return result


def reuse_archives(plan: dict[str, tuple[int, str]], cache: Path, destination: Path) -> int:
    """Copy only candidates whose staged bytes match the fresh plan."""
    count = 0
    for name, (size, digest) in plan.items():
        source = cache / name
        try:
            info = source.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                continue
            # Stage before hashing so the bytes published are the bytes checked.
            with source.open("rb") as src, tempfile.NamedTemporaryFile(
                dir=destination, prefix=".apt-verify-", delete=False
            ) as dst:
                tmp = Path(dst.name)
                try:
                    remaining = size + 1
                    while remaining:
                        chunk = src.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        dst.write(chunk)
                        remaining -= len(chunk)
                    dst.flush()
                    with tmp.open("rb") as check:
                        valid = tmp.stat().st_size == size and hashlib.file_digest(check, "sha256").hexdigest() == digest
                    if valid:
                        # Destination is a fresh, private staging directory.
                        tmp.chmod(0o644)
                        tmp.replace(destination / name)
                        count += 1
                finally:
                    tmp.unlink(missing_ok=True)
        except OSError:
            # Cache loss is a miss, not a reason to skip APT's normal install.
            continue
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--require-hit", action="store_true")
    args = parser.parse_args()
    try:
        plan = parse_plan(args.plan.read_text(encoding="utf-8"))
        count = reuse_archives(plan, args.cache, args.destination)
    except PlanError as exc:
        print(f"APT cache not reused: {exc}")
        return 1
    except (OSError, ValueError) as exc:
        print(f"APT cache not reused: {type(exc).__name__}")
        return 1
    print(f"APT archives verified: {count}/{len(plan)}")
    return int(args.require_hit and count == 0)


if __name__ == "__main__":
    raise SystemExit(main())
