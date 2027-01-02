"""Report-only, fixed 1080p display proof for a 720p vs 900p AV1 window.

The caller collects the decoded pixel hashes and source identity, and owns disposable
process memory/deadline admission, and exact file sizes. No encoder admission.
"""
from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
import json
import math
import re

from bot.utils.av1_retention_clock import DEFAULT_RETENTION_CONTAINER, retention_container

from bot.utils.av1_full_scout import (
    FULL_METRICS, FULL_VMAF_MODEL, MAX_FULL_STATS_BYTES, SECONDARY_VMAF_MODEL,
    _unique_stats_object, full_scout_decision,
)
from bot.utils.av1_shared_scout import (
    _DISPLAY_COLOR_FIELDS, _explicit_display_color, _profile_stream_consistent,
    quality_first_display_color_qualified,
)

from bot.utils.av1_resolution_stage import (
    DEFAULT_RETENTION_FPS, DEFAULT_RETENTION_SOURCE, retention_fps, retention_source_settings,
)

_DISPLAY = (1920, 1080)
_REFERENCE = (1280, 720)
_CANDIDATE = (1600, 900)


def retention_stats_name(*, candidate=False, secondary=False):
    if type(candidate) is not bool or type(secondary) is not bool:
        raise ValueError("Unknown resolution proof role")
    return (
        ("candidate" if candidate else "reference")
        + ("-retention-vmaf1.json" if secondary else "-retention-vmaf0.json")
    )


def retention_vmaf_argv(source, encoded, *, candidate=False, secondary=False, metric_workers=2):
    """Use a fixed original-display canvas and measured encode geometry.

    Both streams are decoded to the same 1080p display; CAMBI sees the actual
    encoded dimensions and bit depth, not a guessed display resolution.
    """
    if type(metric_workers) is not int or metric_workers not in (1, 2):
        raise ValueError("Unknown retention metric worker count")
    stats = retention_stats_name(candidate=candidate, secondary=secondary)
    w, h = _CANDIDATE if candidate else _REFERENCE
    feature = "name=psnr|name=float_ssim"
    model = f"version={SECONDARY_VMAF_MODEL}" if secondary else f"version={FULL_VMAF_MODEL}"
    if secondary:
        model += fr"\:cambi.enc_width={w}\:cambi.enc_height={h}\:cambi.enc_bitdepth=10"
    else:
        feature += fr"|name=cambi\:full_ref=true\:enc_width={w}\:enc_height={h}\:enc_bitdepth=10"
    graph = (
        "[0:V:0]setpts=PTS-STARTPTS,format=yuv420p10le[r];"
        "[1:V:0]scale=1920:1080:flags=lanczos,setpts=PTS-STARTPTS,format=yuv420p10le[d];"
        f"[d][r]libvmaf=model='{model}':log_fmt=json:log_path={stats}:"
        f"n_threads={metric_workers}:n_subsample=1:feature='{feature}'"
    )
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-xerror",
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(source),
        "-threads", "1", "-protocol_whitelist", "file", "-i", str(encoded),
        "-filter_complex_threads", "2", "-filter_complex", graph,
        "-an", "-threads", "1", "-f", "null", "-",
    ]


def _raw_frames(text, *, fps=DEFAULT_RETENTION_FPS):
    frames_expected = 4 * retention_fps(fps)
    if not isinstance(text, str) or len(text) > MAX_FULL_STATS_BYTES:
        raise ValueError("Unqualified resolution proof stats")
    payload = json.loads(text, object_pairs_hook=_unique_stats_object)
    frames = payload.get("frames") if isinstance(payload, dict) else None
    if not isinstance(frames, list) or len(frames) != frames_expected:
        raise ValueError("Incomplete resolution proof")
    for i, frame in enumerate(frames):
        if (not isinstance(frame, dict) or type(frame.get("frameNum")) is not int
                or frame["frameNum"] != i or not isinstance(frame.get("metrics"), dict)):
            raise ValueError("Misordered resolution proof")
    return frames


def _finite_metric(value):
    return type(value) in (int, float) and abs(value) <= 1_000_000 and math.isfinite(value)


def _merge_models(primary_text, secondary_text, *, candidate, fps=DEFAULT_RETENTION_FPS):
    """Normalize explicit CAMBI geometry and retain exact per-frame model proof."""
    primary = _raw_frames(primary_text, fps=fps)
    secondary = _raw_frames(secondary_text, fps=fps)
    w, h = _CANDIDATE if candidate else _REFERENCE
    primary_key = f"cambi_encbd_10_ench_{h}_encw_{w}"
    secondary_key = f"cambi_hrs_1080_cmxv_17_vlt_0.06_encbd_10_ench_{h}_encw_{w}"
    rows = []
    for i, (first, second) in enumerate(zip(primary, secondary)):
        a, b = first["metrics"], second["metrics"]
        if ([k for k in a if k.startswith("cambi_encbd_")] != [primary_key]
                or [k for k in b if k.startswith("cambi_hrs_")] != [secondary_key]
                or "cambi" in a or "cambi" in b):
            raise ValueError("Unverified CAMBI encode geometry")
        for key in FULL_METRICS[1:]:
            if not _finite_metric(a.get(key)) or not _finite_metric(b.get(key)) or a[key] != b[key]:
                raise ValueError("Inconsistent spatial proof across VMAF models")
        if not _finite_metric(b.get(secondary_key)) or b[secondary_key] < 0:
            raise ValueError("Unqualified secondary CAMBI evidence")
        normalized = {k: a.get(k) for k in FULL_METRICS}
        normalized.update(vmaf_v1=b.get("vmaf"), cambi=a.get(primary_key),
                          cambi_source=a.get("cambi_source"),
                          cambi_full_reference=a.get("cambi_full_reference"))
        rows.append({"frameNum": i, "metrics": normalized})
    return json.dumps({"frames": rows}, separators=(",", ":"))


def _exact_profile(profile, shape, codec, fmt):
    if (not isinstance(profile, dict) or (profile.get("width"), profile.get("height")) != shape
            or profile.get("vcodec") != codec or profile.get("pix_fmt") != fmt
            or not _profile_stream_consistent(profile)):
        return False
    streams = profile.get("video_streams")
    if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
        return False
    selected = streams[0]
    return (
        (selected.get("width"), selected.get("height")) == shape
        and selected.get("codec_name") == codec and selected.get("pix_fmt") == fmt
        and selected.get("sample_aspect_ratio") == "1:1"
    )


def retention_original_color_explicit(profile):
    """An original-display comparison needs all four native color declarations."""
    for key in _DISPLAY_COLOR_FIELDS:
        values = _explicit_display_color(profile, key)
        if values is None or len(values) != 1:
            return False
    return True


def _exact_cadence(source_pts, stage_pts, reference_pts, candidate_pts, *, fps=DEFAULT_RETENTION_FPS,
                   container=DEFAULT_RETENTION_CONTAINER):
    # _sample_witness returns Decimal normalized decoded PTS. Require both
    # output timelines to be exactly equal and the intended integer cadence.
    frames_expected = 4 * retention_fps(fps)
    if container == "mp4":
        expected = tuple(Fraction(i, fps) for i in range(frames_expected))
        return all(type(points) in (list, tuple) and len(points) == frames_expected
                   and all(type(p) is Fraction for p in points) and tuple(points) == expected
                   for points in (source_pts, stage_pts, reference_pts, candidate_pts))
    if any(type(points) not in (list, tuple) or len(points) != frames_expected
           or any(type(p) is not Decimal or not p.is_finite() for p in points)
           for points in (source_pts, stage_pts, reference_pts, candidate_pts)):
        return False
    if not tuple(source_pts) == tuple(stage_pts) == tuple(reference_pts) == tuple(candidate_pts):
        return False
    return (source_pts[0] == 0 and all(a < b for a, b in zip(source_pts, source_pts[1:]))
            and all(abs(p - Decimal(i) / fps) <= Decimal(".001")
                    for i, p in enumerate(source_pts)))


_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)


def _exact_stage_pixels(source_hashes, stage_hashes, *, fps=DEFAULT_RETENTION_FPS):
    frames_expected = 4 * retention_fps(fps)
    if any(type(hashes) not in (list, tuple) or len(hashes) != frames_expected
           or any(type(h) is not str or not _SHA256.fullmatch(h) for h in hashes)
           for hashes in (source_hashes, stage_hashes)):
        return False
    return tuple(source_hashes) == tuple(stage_hashes)


def retention_decision(reference_primary, reference_secondary,
                       candidate_primary, candidate_secondary, *,
                       original_profile, stage_profile, reference_profile, candidate_profile,
                       source_pts, stage_pts, reference_pts, candidate_pts,
                       source_frame_hashes, stage_frame_hashes, reference_bytes, candidate_bytes,
                       fps=DEFAULT_RETENTION_FPS, source_profile=DEFAULT_RETENTION_SOURCE,
                       container=DEFAULT_RETENTION_CONTAINER, reference_packet_bytes=None, candidate_packet_bytes=None):
    """Report strict quality/size for this alignment only; never select a codec."""
    codec, fmt, _ = retention_source_settings(source_profile, fps)
    retention_container(container, fps, source_profile)
    witnessed = (
        _exact_profile(original_profile, _DISPLAY, codec, fmt)
        and _exact_profile(stage_profile, _DISPLAY, "ffv1", fmt)
        and _exact_profile(reference_profile, _REFERENCE, "hevc", "yuv420p10le")
        and _exact_profile(candidate_profile, _CANDIDATE, "av1", "yuv420p10le")
        and retention_original_color_explicit(original_profile)
        and quality_first_display_color_qualified(
            original_profile, stage_profile, reference_profile, candidate_profile)
        and _exact_cadence(source_pts, stage_pts, reference_pts, candidate_pts, fps=fps, container=container)
        and _exact_stage_pixels(source_frame_hashes, stage_frame_hashes, fps=fps)
    )
    if not witnessed:
        raise ValueError("Unqualified resolution proof witness")
    if any(type(v) is not int or v <= 0 for v in (reference_bytes, candidate_bytes)):
        raise ValueError("Unqualified resolution proof bytes")
    a = _merge_models(reference_primary, reference_secondary, candidate=False, fps=fps)
    b = _merge_models(candidate_primary, candidate_secondary, candidate=True, fps=fps)
    report = full_scout_decision(a, b, fps, banding=True, dual_model=True, relative_banding=True)
    report["display_shape"] = list(_DISPLAY)
    report["reference_shape"] = list(_REFERENCE)
    report["candidate_shape"] = list(_CANDIDATE)
    size_ok = candidate_bytes <= reference_bytes
    if container == "mp4":
        for payload, file_bytes in ((reference_packet_bytes, reference_bytes), (candidate_packet_bytes, candidate_bytes)):
            if type(payload) is not int or not 0 < payload <= file_bytes:
                raise ValueError("Unqualified MP4 packet evidence")
        packet_ok = candidate_packet_bytes <= reference_packet_bytes
        report.update(reference_packet_bytes=reference_packet_bytes, candidate_packet_bytes=candidate_packet_bytes,
                      packet_size_status="passed" if packet_ok else "rejected")
        size_ok = size_ok and packet_ok
    report["container"] = container
    report["size_status"] = "passed" if size_ok else "rejected"
    report["quality_status"] = report["status"]
    if report["size_status"] != "passed":
        report["status"] = "rejected"
    return report
