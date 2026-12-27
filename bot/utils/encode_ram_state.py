"""Leaf module for shared encode admission and scalar telemetry fields."""

import math
import time

RAM_FIELDS = (
    "ram_launch_tier",
    "ram_launch_reason",
    "ram_governor_state",
    "ram_effective_threads",
    "ram_available_mb",
    "ram_filter_threads",
    "ram_lookahead",
    "ram_pressure_events",
    "ram_oom_cooldown_s",
    "ram_shm_staged",
    "ram_initial_tier",
    "ram_read_ahead_mb",
    "ram_pools",
    "ram_frame_threads",
    "ram_lookahead_threads",
    "ram_lp",
    "peak_cgroup_mb",
    "peak_anon_mb",
    "peak_ffmpeg_rss_mb",
    "oom_events_delta",
)
_cooldown_until = 0.0


def record_oom():
    global _cooldown_until
    _cooldown_until = time.monotonic() + 600


def cooldown():
    return max(0, math.ceil(_cooldown_until - time.monotonic()))


_active = {}


def snapshot():
    return max(
        tuple(_active.values()),
        key=lambda row: row.get("ram_governor_state") == "PRESSURE",
        default={},
    )


def overlap_state():
    states = [row.get("ram_governor_state") for row in tuple(_active.values())]
    if "PRESSURE" in states:
        return "PRESSURE"
    return (
        "LOW_USAGE"
        if states and all(s == "LOW_USAGE" for s in states) and not cooldown()
        else "MODERATE"
    )
