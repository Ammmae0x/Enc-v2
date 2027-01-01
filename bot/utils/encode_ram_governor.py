"""Launch decisions and advisory runtime controls. Never reconfigure a running codec."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import stat
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

from bot.utils import telemetry
from bot.utils.encode_ram_state import (
    _active,
    cooldown,
    overlap_state,
)
from bot.utils.file_io import file_io

MIB = 1024**2
_MIN_ACTIVE_HEADROOM = 300 * MIB
LOG = logging.getLogger(__name__)
_last_reclaim = -math.inf


@dataclass(frozen=True, slots=True)
class Sample:
    available: int
    used: float
    non_reclaimable: float
    file: int
    some: float
    full: float
    psi_known: bool = True

    @property
    def pressure(self):
        return self.available < _MIN_ACTIVE_HEADROOM or self.memory_stressed

    @property
    def memory_stressed(self):
        return (
            self.used >= 80
            or self.non_reclaimable >= 70
            or self.some >= 5
            or self.full >= 1
        )

    @property
    def low(self):
        return (
            self.psi_known
            and self.available >= _MIN_ACTIVE_HEADROOM
            and self.used < 68
            and self.non_reclaimable < 52
            and self.some < 1.5
            and self.full < 0.3
        )


def _base_sample(mem, some, full, *, psi_known):
    limit = mem.get("effective_limit_bytes") or mem["limit_bytes"]
    pct = mem["pct"]
    # Tmpfs/shared memory is charged to file, but is not ordinary
    # reclaimable disk cache. Count it alongside anonymous allocations.
    stats = mem["stat"]
    anon = stats["anon"]
    shmem = stats.get("shmem", 0)
    if not all(math.isfinite(v) and v >= 0 for v in (anon, shmem)):
        return None
    sample = Sample(
        min(limit, mem["available_bytes"]),
        max(pct, mem.get("pressure_pct", pct)),
        100 * (anon + shmem) / limit,
        stats["file"],
        some,
        full,
        psi_known=psi_known,
    )
    if limit > 0 and all(
        math.isfinite(v) and v >= 0
        for v in (
            sample.available,
            sample.used,
            sample.non_reclaimable,
            sample.file,
            sample.some,
            sample.full,
        )
    ):
        return sample
    return None


def _valid_explicit_cgroup_v2(mem):
    return (
        isinstance(mem, dict)
        and mem.get("source") == "cgroup_v2"
        and bool(mem.get("explicit_limit"))
        and bool(mem.get("stat_complete", True))
    )


def normalize(mem):
    try:
        if not _valid_explicit_cgroup_v2(mem):
            return None
        return _base_sample(
            mem,
            mem["psi"]["some"]["avg10"],
            mem["psi"]["full"]["avg10"],
            psi_known=True,
        )
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        pass
    return None


def pressure_sample(mem):
    """Return a pressure-only sample when explicit cgroup v2 telemetry lacks PSI.

    Never enables LOW_USAGE, BOOST, or /dev/shm staging (those still require normalize()).
    """
    sample = normalize(mem)
    if sample is not None:
        return sample
    try:
        if not _valid_explicit_cgroup_v2(mem) or mem.get("psi") is not None:
            return None
        return _base_sample(mem, 0.0, 0.0, psi_known=False)
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return None


@dataclass(frozen=True, slots=True)
class LaunchPlan:
    tier: str
    reason: str
    threads: int
    filters: int
    lookahead: int
    strict: bool
    minimum_bytes: int = 0
    pools: int = 1
    frame_threads: int = 1


def plan_launch(
    mem,
    cpus,
    codec,
    width,
    height,
    pix_fmt="",
    bit_depth=0,
    *,
    out_width=None,
    out_height=None,
    out_pix_fmt="",
    encoder_preset=None,
):
    """Budget unpacked frames plus 128 MiB reserved for the bot and muxer."""
    sample = normalize(mem)
    cpu = max(1, math.floor(cpus or 1))
    x264 = codec in ("libx264", "libx264rgb")
    hevc = codec == "libx265"
    svt = codec == "libsvtav1"
    strict = LaunchPlan(
        "CONSERVATIVE",
        "pressure",
        min(cpu, 2),
        1,
        8 if svt or "libaom" in codec else 12,
        True,
    )
    if cooldown():
        return LaunchPlan(
            "CONSERVATIVE", "oom_cooldown", strict.threads, 1, strict.lookahead, True
        )
    if sample is None:
        return None  # Legacy static policy for unmetered hosts.
    large = (mem.get("effective_limit_bytes") or mem["limit_bytes"]) > 1024 * MIB
    balanced_floor, boost_floor = (300, 480) if large else (260, 380)
    # A bounded launch may fit even when runtime overlap must stay paused.
    if sample.memory_stressed or sample.available < balanced_floor * MIB:
        return strict
    if not (x264 or hevc or svt) or not (0 < width < 3840 and 0 < height < 2160):
        return LaunchPlan(
            "CONSERVATIVE",
            "codec_or_resolution",
            strict.threads,
            1,
            strict.lookahead,
            True,
        )
    fmt = str(pix_fmt or "").lower()
    planes = (
        1.5 if "420" in fmt or fmt in ("nv12", "p010le") else 2 if "422" in fmt else 3
    )
    try:
        deep = int(bit_depth or 0) > 8 or any(
            n in fmt for n in ("10", "12", "14", "16")
        )
    except (TypeError, ValueError, OverflowError):
        deep = True
    # Explicit scaling can also upscale. The output encoder surfaces must
    # be budgeted at their real dimensions, not capped at the source size.
    enc_width = out_width if out_width and out_width > 0 else width
    enc_height = out_height if out_height and out_height > 0 else height
    src_frame = width * height * planes * (2 if deep or not fmt else 1)
    out_fmt = str(out_pix_fmt or "").lower().lstrip("+")
    if out_fmt:
        out_planes = (
            1.5 if "420" in out_fmt or out_fmt in ("nv12", "p010le")
            else 2 if "422" in out_fmt else 3
        )
        # Preserve the conservative source layout if conversion reduces
        # chroma, but never overlook a larger explicit output layout.
        planes = max(planes, out_planes)
    deep = deep or any(n in out_fmt for n in ("10", "12", "14", "16"))
    enc_frame = enc_width * enc_height * planes * (2 if deep or not fmt else 1)

    def minimum(floor, frames):
        # Keep twelve full-size decoder surfaces even when scaling down.
        # Preserve the original total frame allowance for unscaled video.
        budget = 12 * src_frame + (frames - 12) * enc_frame
        return max(floor * MIB, math.ceil(budget) + 128 * MIB)

    balanced_minimum = minimum(balanced_floor, 32 if x264 else 48)
    boost_minimum = minimum(boost_floor, 56 if x264 else 72)
    if (
        svt and not large and cpu == 2 and deep
        and width <= 1920 and height <= 1080 and (enc_width, enc_height) == (1280, 720)
    ):
        # With the Railway-pinned SVT-AV1 4.3 build, a 60-second
        # preset-8 encode reached ~531 MiB at LP2, whereas the shorter
        # test used ~425 MiB. Retain room for further buffer growth and
        # other operations; LP1 remains available under tighter RAM.
        # Only the exact measured P9 path is tagged by the caller;
        # its one-minute peak was ~421 MiB. Unknown presets retain
        # the larger margin rather than inferring safety from the number.
        av1_floor = {8: 704, 9: 640}.get(encoder_preset, 768)
        boost_minimum = max(boost_minimum, av1_floor * MIB)
    if balanced_minimum > sample.available:
        return LaunchPlan(
            "CONSERVATIVE", "frame_budget", strict.threads, 1, strict.lookahead, True
        )
    sd = enc_height <= 720 and enc_width <= 1280
    hd = enc_height <= 1080 and enc_width <= 1920
    fits = sd or (hd and (x264 or (hevc and not deep)))
    boost = sample.low and sample.available >= boost_minimum and fits
    if large:
        return LaunchPlan(
            "BOOST" if boost else "BALANCED",
            "larger_container",
            cpu,
            min(cpu, 2),
            0,
            False,
            boost_minimum if boost else balanced_minimum,
        )
    # WPP workers share a frame. Budget additional concurrent frames separately.
    wpp = hevc and sample.available >= 320 * MIB
    threads = min(cpu, 4 if wpp else 2)
    if wpp:
        balanced_minimum = max(balanced_minimum, 320 * MIB)
    if boost:
        if svt:
            threads = min(cpu, 3)
            lookahead = 10 if deep else 12
        else:
            threads = min(cpu, 4)
            lookahead = 14 if hevc and (deep or not sd) else 16
        return LaunchPlan(
            "BOOST",
            "headroom",
            threads,
            min(2, threads),
            lookahead,
            True,
            boost_minimum,
            pools=threads if wpp else 1,
            frame_threads=min(2, threads) if hevc and sd and not deep else 1,
        )
    return LaunchPlan(
        "BALANCED",
        "moderate_headroom" if fits else "resolution",
        threads,
        1,
        18 if sd and x264 else strict.lookahead,
        True,
        balanced_minimum,
        pools=threads if wpp else 1,
    )


@dataclass(slots=True)
class RuntimeHooks:
    decisions: dict
    hold: Callable
    sample: Callable
    source: str
    output: str
    resume: Callable | None = None


runtime_hooks = ContextVar("encode_ram_hooks", default=None)


def _position(pid, info):
    """Read an offset only for an FD that still names the same local file."""
    root = f"/proc/{pid}"
    with os.scandir(root + "/fd") as entries:
        for entry in entries:
            try:
                if not os.path.samestat(info, entry.stat()):
                    continue
                with open(f"{root}/fdinfo/{entry.name}", encoding="ascii") as stream:
                    for line in stream:
                        if line.startswith("pos:") and os.path.samestat(
                            info, os.stat(entry.path)
                        ):
                            return min(info.st_size, max(0, int(line.split()[1])))
            except (OSError, ValueError, IndexError):
                continue
    return None


class FileAdvice:
    """Track a sliding window and avoid repeatedly advising the same pages."""

    __slots__ = ("ahead", "identity", "path", "shed")

    def __init__(self, path):
        self.path = str(path or "")
        self.identity = None
        self.ahead = self.shed = 0

    def apply(self, pid, window=0, min_shed=1):
        if not self.path or not hasattr(os, "posix_fadvise"):
            return 0
        try:
            if self.path.startswith("/dev/shm/") or not stat.S_ISREG(
                os.lstat(self.path).st_mode
            ):
                return 0
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return 0
                pos = _position(pid, info)
                if pos is None:
                    return 0
                identity = (info.st_dev, info.st_ino)
                if identity != self.identity:
                    self.identity, self.ahead, self.shed = identity, 0, 0
                if window:
                    end = min(info.st_size, pos + window)
                    if end <= self.ahead and self.ahead - end < window:
                        return 0
                    start = max(pos, self.ahead) if self.ahead < end else pos
                    if start >= end:
                        return 0
                    os.posix_fadvise(fd, pos, end - pos, os.POSIX_FADV_SEQUENTIAL)
                    os.posix_fadvise(fd, start, end - start, os.POSIX_FADV_WILLNEED)
                    self.ahead = end
                    return end - start
                end = max(0, pos - 4 * MIB) // 4096 * 4096
                if end - self.shed >= min_shed:
                    os.posix_fadvise(
                        fd, self.shed, end - self.shed, os.POSIX_FADV_DONTNEED
                    )
                    self.shed = end
                self.ahead = 0
            finally:
                os.close(fd)
        except (OSError, AttributeError, ValueError, TypeError, OverflowError):
            pass
        return 0


class EncodeRamGovernor:
    def __init__(self, pid, hooks=None):
        self.pid = pid
        self.hooks = hooks
        self.input = FileAdvice(hooks.source if hooks else "")
        self.output = FileAdvice(hooks.output if hooks else "")
        self.state = "MODERATE"
        self.pending = None
        self.hold = None
        self.metrics = {
            k: v
            for k, v in (hooks.decisions if hooks else {}).items()
            if k
            in (
                "ram_launch_tier",
                "ram_launch_reason",
                "ram_effective_threads",
                "ram_filter_threads",
                "ram_lookahead",
                "ram_shm_staged",
                "ram_pools",
                "ram_frame_threads",
                "ram_lookahead_threads",
                "ram_lp",
            )
        }
        self.metrics.update(
            ram_governor_state=self.state, ram_pressure_events=0, ram_read_ahead_mb=0
        )

    def transition(self, sample):
        target = "MODERATE"
        if sample is None:
            self.pending = None
            if self.state == "PRESSURE":
                return
        elif sample.pressure:
            target = "PRESSURE"
        elif sample.low and not cooldown():
            target = "LOW_USAGE"
        ranks = ("PRESSURE", "MODERATE", "LOW_USAGE")
        if ranks.index(target) > ranks.index(self.state) and self.pending != target:
            self.pending = target
            return
        self.pending = None
        if self.state != target:
            self.state = target
            self.metrics["ram_governor_state"] = target
            self.metrics["ram_pressure_events"] += int(target == "PRESSURE")
            LOG.info("encode_ram state=%s", target, extra={"ram_state": target})

    async def release(self):
        if self.hold is not None:
            hold, self.hold = self.hold, None
            await hold.__aexit__(None, None, None)

    async def tick(self, mem):
        global _last_reclaim
        sample = pressure_sample(mem)
        previous = self.state
        self.transition(sample)
        self.metrics.update(
            ram_available_mb=sample.available // MIB if sample else None,
            ram_oom_cooldown_s=cooldown(),
            ram_read_ahead_mb=0,
        )
        if self.state != "PRESSURE":
            await self.release()
        if not sample:
            return
        if self.state == "LOW_USAGE" and overlap_state() != "PRESSURE":
            if previous != self.state and self.hooks and self.hooks.resume:
                await self.hooks.resume()
            window = (
                48 if sample.available >= 450 * MIB and sample.file < 320 * MIB else 24
            )
            if sample.available >= _MIN_ACTIVE_HEADROOM:
                advised = await file_io(self.input.apply, self.pid, window * MIB)
                self.metrics["ram_read_ahead_mb"] = advised // MIB
        elif self.state == "PRESSURE":
            if self.hooks and self.hold is None:
                hold = self.hooks.hold()
                try:
                    await hold.__aenter__()
                    self.hold = hold
                except RuntimeError:
                    pass  # Unknown transfer ownership. The shared admission guard still applies.
            await file_io(self.input.apply, self.pid)
            await file_io(self.output.apply, self.pid, min_shed=16 * MIB)
            now = time.monotonic()
            if now - _last_reclaim >= 15:
                _last_reclaim = now
                await asyncio.to_thread(
                    telemetry.reclaim_memory, reason="mid_encode_pressure"
                )

    async def run(self):
        _active[self] = self.metrics
        expected = time.monotonic()
        try:
            while True:
                try:
                    lag = max(0, time.monotonic() - expected) * 1000
                    mem = await asyncio.to_thread(telemetry.read_container_memory)
                    await self.tick(mem)
                    if self.hooks:
                        self.hooks.decisions.update(self.metrics)
                        await file_io(self.hooks.sample, mem, lag, self.pid)
                except (
                    OSError,
                    ValueError,
                    RuntimeError,
                    ArithmeticError,
                    AttributeError,
                    TypeError,
                    KeyError,
                ):
                    self.transition(None)
                    LOG.debug("Encode RAM sampling unavailable")
                now = time.monotonic()
                expected = max(now, expected + 2.5)
                await asyncio.sleep(expected - now)
        finally:
            _active.pop(self, None)
            await self.release()
