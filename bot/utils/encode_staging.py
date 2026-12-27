"""Optional per-attempt tmpfs copy. Original paths remain authoritative."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from bot.config import conf
from bot.utils import telemetry
from bot.utils.encode_ram_governor import MIB, cooldown, normalize
from bot.utils.file_io import file_io

_ROOT = Path("/dev/shm")
_OWNED = re.compile(r"encv2_[a-zA-Z0-9_-]{1,36}_[a-z0-9_]{8}")
_reserved = False
_COPY_PRESSURE_CHECK_BYTES = 8 * MIB


def _tmpfs_available(size):
    if not os.access(_ROOT, os.W_OK | os.X_OK) or _ROOT.is_symlink():
        return False
    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        mounted = any(
            line.split()[4] == str(_ROOT) and " - tmpfs " in line for line in mounts
        )
    return mounted and shutil.disk_usage(_ROOT).free >= size + 16 * MIB


def sweep_staging():
    """Run once during boot, before any encode can own a staging directory."""
    if not hasattr(os, "getuid") or _ROOT.is_symlink():
        return
    try:
        for entry in _ROOT.iterdir():
            if not _OWNED.fullmatch(entry.name):
                continue
            try:
                info = entry.lstat()
                if (
                    stat.S_ISDIR(info.st_mode)
                    and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o700
                ):
                    shutil.rmtree(entry)
            except OSError:
                continue
    except OSError:
        return


def _staging_headroom(sample):
    # Unlike advisory read-ahead, a tmpfs copy stays charged until unlink.
    return (
        sample is not None
        and sample.used < 55
        and sample.non_reclaimable < 45
        and sample.some < 1
        and sample.full < 0.2
    )


def _stage(source, job_id, ceiling, owned, minimum):
    try:
        info = os.lstat(source)
        size = info.st_size
        if (
            not stat.S_ISREG(info.st_mode)
            or not 0 < size <= ceiling
            or not _tmpfs_available(size)
        ):
            return None
        sample = normalize(telemetry.read_container_memory(require_explicit_limit=True))
        if (
            not _staging_headroom(sample)
            or cooldown()
            or sample.available < max(384 * MIB, 3.5 * size + 256 * MIB, minimum + size)
        ):
            return None
        slug = re.sub(r"[^a-zA-Z0-9_-]", "_", str(job_id))[:36] or "job"
        directory = Path(tempfile.mkdtemp(prefix=f"encv2_{slug}_", dir=_ROOT))
        owned.append(directory)
        dest = directory / ("input" + Path(source).suffix)
        with os.fdopen(
            os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as src:
            if not os.path.samestat(info, os.fstat(src.fileno())):
                return None
            with dest.open("xb") as out:
                remaining = size
                next_check = _COPY_PRESSURE_CHECK_BYTES
                while remaining:
                    chunk = src.read(min(remaining, MIB))
                    if not chunk:
                        return None
                    out.write(chunk)
                    remaining -= len(chunk)
                    if remaining and size - remaining >= next_check:
                        # Tmpfs is charged to the cgroup. Another workload can
                        # consume headroom while the copy is still running.
                        # Stop optional staging before the remaining writes
                        # would consume the planned encode launch reserve.
                        during = normalize(
                            telemetry.read_container_memory(require_explicit_limit=True)
                        )
                        if (
                            not _staging_headroom(during) or cooldown()
                            or during.available < minimum + remaining
                        ):
                            return None
                        next_check += _COPY_PRESSURE_CHECK_BYTES
            current = os.fstat(src.fileno())
            if (
                current.st_size != size
                or current.st_mtime_ns != info.st_mtime_ns
                or not os.path.samestat(current, os.lstat(source))
            ):
                return None
        after = normalize(telemetry.read_container_memory(require_explicit_limit=True))
        if not _staging_headroom(after) or after.available < minimum or cooldown():
            return None
        return str(dest)
    except (OSError, AttributeError, ValueError, TypeError, IndexError, RuntimeError):
        return None


@asynccontextmanager
async def maybe_stage_input_to_shm(source, job_id, *, minimum=300 * MIB):
    global _reserved
    if _reserved or cooldown() or not getattr(conf, "ENCODE_SHM_ENABLED", True):
        yield source
        return
    _reserved = True
    owned = []
    try:
        ceiling = getattr(conf, "ENCODE_SHM_MAX_MB", 96) * MIB
        staged = await file_io(_stage, source, job_id, ceiling, owned, minimum)
        if not staged and owned:
            await file_io(shutil.rmtree, owned[0], True)
            owned.clear()
        yield staged or source
    finally:
        try:
            if owned:
                await file_io(shutil.rmtree, owned[0], True)
        finally:
            _reserved = False
