"""Explicit, report-only Telegram entry for one original-display retention window."""
from __future__ import annotations

import math
import shlex

from bot.utils.file_io import file_io
from bot.utils.probe_memory import ProbeHeadroomError

_MIB = 1024**2
_USAGE = "`/crftest retention --offset 16 [--candidate q40|q38.5] [--metric-workers 1] [--fps 25 | --fps 24 --source-profile hevc10] [--reference q26-la14] [--container mp4] [local path]` (or reply to a video). MP4 requires native H.264 8-bit 1080p25/30 or HEVC 10-bit 1080p24. Q38.5 requires H.264 25fps MP4 with Q26/LA14."


def parse_retention_options(args):
    tokens = shlex.split(str(args or ""))
    if len(tokens) < 2 or tokens[0] != "--offset":
        raise ValueError("Explicit retention offset required")
    raw = tokens[1]
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 6:
        raise ValueError("Invalid retention offset")
    offset = int(raw)
    if not 0 <= offset <= 604800:
        raise ValueError("Invalid retention offset")
    from bot.utils.av1_resolution_preview import (
        DEFAULT_RETENTION_PROFILE, DEFAULT_RETENTION_REFERENCE, retention_candidate_crf, retention_candidate_settings,
        retention_reference_settings,
    )
    from bot.utils.av1_retention_clock import DEFAULT_RETENTION_CONTAINER, retention_container
    from bot.utils.av1_resolution_stage import (
        DEFAULT_RETENTION_FPS, DEFAULT_RETENTION_SOURCE, retention_source_settings,
    )

    remaining = tokens[2:]
    candidate_profile = DEFAULT_RETENTION_PROFILE
    metric_workers = 2
    fps = DEFAULT_RETENTION_FPS
    reference_profile = DEFAULT_RETENTION_REFERENCE
    source_profile = DEFAULT_RETENTION_SOURCE
    container = DEFAULT_RETENTION_CONTAINER
    seen = set()
    while remaining and remaining[0] in ("--candidate", "--metric-workers", "--fps", "--reference", "--source-profile", "--container"):
        flag = remaining[0]
        if flag in seen or len(remaining) < 2:
            raise ValueError("Duplicate or incomplete retention option")
        seen.add(flag)
        value = remaining[1]
        remaining = remaining[2:]
        if flag == "--candidate":
            retention_candidate_crf(value)
            candidate_profile = value
        elif flag == "--metric-workers":
            if value not in ("1", "2"):
                raise ValueError("Invalid retention metric worker count")
            metric_workers = int(value)
        elif flag == "--fps":
            if value not in ("24", "25", "30"):
                raise ValueError("Invalid retention frame rate")
            fps = int(value)
        elif flag == "--source-profile":
            source_profile = value
        elif flag == "--container":
            container = value
        else:
            retention_reference_settings(value)
            reference_profile = value
    if remaining and remaining[0] == "--":
        remaining = remaining[1:]
    if len(remaining) > 1 or (remaining and remaining[0].startswith("--")):
        raise ValueError("Invalid retention source")
    retention_source_settings(source_profile, fps)
    retention_container(container, fps, source_profile)
    retention_candidate_settings(candidate_profile, fps=fps, source_profile=source_profile,
                                 reference_profile=reference_profile, container=container)
    return offset, remaining, candidate_profile, metric_workers, fps, reference_profile, source_profile, container


async def require_retention_preview_headroom():
    """Fail early before acquiring media if the optional proof cannot fit."""
    from bot.utils.av1_admission import is_small_av1_cgroup, small_cgroup_av1_headroom
    from bot.utils.telemetry import read_container_memory, require_encode_probe_headroom

    memory = await file_io(read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0)
    if not isinstance(memory, dict):
        raise ProbeHeadroomError("Unknown retention preview headroom")
    if is_small_av1_cgroup(memory):
        raw = small_cgroup_av1_headroom(memory)
        if raw is None or raw < 768 * _MIB:
            raise ProbeHeadroomError("Insufficient retention preview headroom")
        return
    available = memory.get("available_bytes")
    if available is None:
        available = memory.get("free_bytes")
    if type(available) not in (int, float) or not math.isfinite(available):
        raise ProbeHeadroomError("Unknown retention preview headroom")
    try:
        require_encode_probe_headroom(memory, 768)
    except RuntimeError as exc:
        raise ProbeHeadroomError("Insufficient retention preview headroom") from exc


def _retention_gate_summary(report, frames, ref, cand, *, container="mkv"):
    """Do not render a PASS from contradictory or incomplete gate evidence."""
    from bot.utils.av1_full_scout import FULL_METRICS, SECONDARY_VMAF_MODEL

    def count(value, maximum):
        if type(value) is not int or not 0 <= value <= maximum:
            raise ValueError("Unqualified retention gate count")
        return value

    def windows(values):
        if (not isinstance(values, list) or len(values) > 4
                or any(type(i) is not int or not 0 <= i < 4 for i in values)
                or len(values) != len(set(values))):
            raise ValueError("Unqualified retention window indices")
        return len(values)

    weak0 = count(report.get("weak_frames"), frames)
    secondary = report.get("secondary_vmaf")
    if not isinstance(secondary, dict) or secondary.get("model") != SECONDARY_VMAF_MODEL:
        raise ValueError("Unqualified secondary VMAF evidence")
    weak1 = count(secondary.get("weak_frames"), frames)
    metrics = FULL_METRICS + ("vmaf_v1",)
    counts = report.get("negative_second_windows")
    indices = report.get("negative_window_indices")
    if (not isinstance(counts, dict) or not isinstance(indices, dict)
            or set(counts) != set(metrics) or set(indices) != set(metrics)):
        raise ValueError("Incomplete retention local metric evidence")
    means = report.get("mean_delta")
    worst = report.get("worst_second_delta")
    if (not isinstance(means, dict) or not isinstance(worst, dict)
            or set(means) != set(metrics) or set(worst) != set(metrics)):
        raise ValueError("Incomplete retention metric deltas")
    for key in metrics:
        if count(counts[key], 4) != windows(indices[key]):
            raise ValueError("Mismatched retention metric-window evidence")
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (means[key], worst[key])):
            raise ValueError("Unqualified retention metric delta")
        # The raw decisions use exact Decimal sums. Float summaries can round
        # very small negative losses to -0.0, but cannot reverse their signs.
        if (not counts[key] and (means[key] < 0 or worst[key] < 0)) or (counts[key] and worst[key] > 0):
            raise ValueError("Mismatched retention metric delta")
    negative = sum(counts.values())
    banding = report.get("banding")
    if not isinstance(banding, dict):
        raise ValueError("Incomplete retention full-reference banding evidence")
    band_ok = windows(banding.get("positive_window_indices")) == 0
    if banding.get("status") != ("passed" if band_ok else "rejected"):
        raise ValueError("Mismatched retention banding gate")
    for key in ("mean_delta", "worst_second_delta"):
        value = banding.get(key)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Unqualified retention banding delta")
        # Positive rounded output cannot contradict an exact non-positive gate.
        if band_ok and value > 0:
            raise ValueError("Mismatched retention banding delta")
    relative = report.get("relative_banding")
    if not isinstance(relative, dict):
        raise ValueError("Incomplete retention relative banding evidence")
    raw_windows = windows(relative.get("positive_window_indices"))
    peak_increased = relative.get("peak_increased")
    if type(peak_increased) is not bool:
        raise ValueError("Unqualified retention banding peak")
    relative_ok = raw_windows == 0 and not peak_increased
    if relative.get("status") != ("passed" if relative_ok else "rejected"):
        raise ValueError("Mismatched retention relative banding gate")
    for key in ("mean_delta", "worst_second_delta", "peak_delta"):
        value = relative.get(key)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Unqualified retention relative banding delta")
    if (not raw_windows and (relative["mean_delta"] > 0 or relative["worst_second_delta"] > 0)
            or raw_windows and relative["worst_second_delta"] < 0
            or (peak_increased and relative["peak_delta"] < 0)
            or (not peak_increased and relative["peak_delta"] > 0)):
        raise ValueError("Mismatched retention relative banding delta")
    fidelity_ok = weak0 == weak1 == negative == 0
    quality_ok = fidelity_ok and band_ok and relative_ok
    size_ok = cand <= ref
    if container == "mp4":
        ref_packets = report.get("reference_packet_bytes")
        cand_packets = report.get("candidate_packet_bytes")
        if (type(ref_packets) is not int or type(cand_packets) is not int
                or not 0 < ref_packets <= ref or not 0 < cand_packets <= cand):
            raise ValueError("Unqualified MP4 packet evidence")
        packet_ok = cand_packets <= ref_packets
        if report.get("packet_size_status") != ("passed" if packet_ok else "rejected"):
            raise ValueError("Mismatched MP4 packet gate")
        size_ok = size_ok and packet_ok
    passed = "full_sample_passed"
    rejected = "rejected"
    if (report.get("five_metric_status") != (passed if fidelity_ok else rejected)
            or report.get("quality_status") != (passed if quality_ok else rejected)
            or report.get("size_status") != ("passed" if size_ok else rejected)
            or report.get("status") != (passed if quality_ok and size_ok else rejected)):
        raise ValueError("Mismatched retention quality/size gate status")
    labels = {
        "vmaf": "VMAF v0", "vmaf_v1": "VMAF v1", "float_ssim": "SSIM",
        "psnr_y": "PSNR-Y", "psnr_cb": "PSNR-Cb", "psnr_cr": "PSNR-Cr",
    }
    reasons = []
    if weak0 or weak1:
        reasons.append("weak frames")
    reasons.extend(labels[k] for k in metrics if counts[k])
    if not band_ok:
        reasons.append("FR CAMBI")
    if not relative_ok:
        reasons.append("CAMBI vs x265")
    if cand > ref:
        reasons.append("file size" if container == "mp4" else "size")
    if container == "mp4" and cand_packets > ref_packets:
        reasons.append("video packet size")
    return weak0, weak1, negative, band_ok, relative_ok, reasons


def format_retention_report(report):
    if report.get("report_only") is not True:
        raise ValueError("Unqualified retention report")
    if report["status"] not in ("full_sample_passed", "rejected"):
        raise ValueError("Unknown retention proof status")
    from bot.utils.av1_resolution_preview import retention_candidate_settings, retention_reference_settings
    from bot.utils.av1_resolution_stage import retention_fps, retention_source_settings
    from bot.utils.av1_retention_clock import DEFAULT_RETENTION_CONTAINER, retention_container

    metric_workers = report.get("metric_workers")
    if type(metric_workers) is not int or metric_workers not in (1, 2):
        raise ValueError("Invalid retention metric workers")
    fps = retention_fps(report.get("fps"))
    source_profile = report.get("source_profile")
    codec, fmt, _ = retention_source_settings(source_profile, fps)
    container = retention_container(report.get("container", DEFAULT_RETENTION_CONTAINER), fps, source_profile)
    ref_crf, lookahead, ref_filters = retention_reference_settings(report.get("reference_profile"))
    crf = retention_candidate_settings(report.get("candidate_profile"), fps=fps, source_profile=source_profile,
                                       reference_profile=report.get("reference_profile"), container=container)
    if report.get("candidate_crf") != crf:
        raise ValueError("Mismatched retention candidate identity")
    if (report.get("sample_seconds") != 4 or type(report.get("sample_frames")) is not int
            or report["sample_frames"] != 4 * fps or report.get("reference_crf") != ref_crf
            or type(report.get("reference_lookahead")) is not int or report["reference_lookahead"] != lookahead
            or type(report.get("reference_filter_threads")) is not int or report["reference_filter_threads"] != ref_filters):
        raise ValueError("Mismatched retention reference/cadence identity")
    ref, cand = report["reference_bytes"], report["candidate_bytes"]
    if any(type(x) is not int or x <= 0 for x in (ref, cand)):
        raise ValueError("Invalid retention sample bytes")
    delta = report["mean_delta"]
    if any(type(delta[k]) not in (float, int) or not math.isfinite(delta[k]) for k in ("vmaf", "vmaf_v1")):
        raise ValueError("Invalid retention quality measures")
    weak0, weak1, negative, band_ok, relative_ok, reasons = _retention_gate_summary(report, 4 * fps, ref, cand, container=container)
    offset = report["sample_offset"]
    if type(offset) is not int or not 0 <= offset <= 604800:
        raise ValueError("Invalid retention sample offset")
    status = "PASS: sample quality and size gates" if report["status"] == "full_sample_passed" else "REJECT: sample did not pass every gate"
    return "\n".join([
        "<b>AV1 original-display retention — report only</b>",
        f"Window: {offset}–{offset + 4}s · {4 * fps} frames · {fps}fps",
        f"Native source: {codec.upper()} / {fmt}",
        *(["Sample container: MP4 · exact rational clock"] if container == "mp4" else []),
        f"x265 Q{ref_crf}/LA{lookahead} 720p: {ref / 1024:.1f} KiB",
        f"AV1 P4 Q{crf} 900p: {cand / 1024:.1f} KiB ({100 * (cand / ref - 1):+.2f}%)",
        *([f"Video packet bytes: {report['reference_packet_bytes']} → {report['candidate_packet_bytes']}"]
          if container == "mp4" else []),
        f"VMAF workers: {metric_workers}",
        f"Mean VMAF delta: {delta['vmaf']:+.2f} / {delta['vmaf_v1']:+.2f}",
        f"Weak frames (v0/v1): {weak0}/{weak1}",
        f"Negative metric-window cells: {negative}",
        f"Full-reference banding: {'pass' if band_ok else 'reject'}",
        f"Banding vs x265: {'pass' if relative_ok else 'reject'} · CAMBI peak delta {report['relative_banding']['peak_delta']:+.4f}",
        *([f"Rejected gates: {', '.join(reasons)}"] if reasons else []),
        f"Encode time: {report['reference_encode_seconds']:.2f}s / {report['candidate_encode_seconds']:.2f}s",
        f"<b>{status}</b>",
        "Four-second evidence only; not full-video qualification. Active encoder and preset unchanged.",
    ])


async def run_retention_command(event, args, client, facade):
    """Use only the existing authorized media acquisition path; no Apply."""
    from bot.utils.av1_resolution_preview import run_av1_resolution_window
    from bot.utils.av1_resolution_stage import RetentionSourceProfileError
    from bot.utils.av1_retention_clock import DEFAULT_RETENTION_CONTAINER

    try:
        offset, pos, candidate_profile, metric_workers, fps, reference_profile, source_profile, container = parse_retention_options(args)
    except ValueError:
        return await facade.reply_message(event, "Invalid retention arguments. " + _USAGE)
    work_dir = facade.os.path.join("temp", f"av1ret_{facade.uuid.uuid4().hex[:10]}")
    download_obj = None
    status_msg = await facade.reply_message(event, "`Checking optional AV1 retention headroom…`")

    async def show(text):
        await facade.edit_message(status_msg, text, force=True, min_interval=0.0, parse_mode="html",
                                  buttons=[[facade.ui_button("❌ Close", data="crfd", style="danger")]],
                                  disable_preview=True)

    try:
        await require_retention_preview_headroom()
        src, _, download_obj, _ = await facade._acquire_media_source(event, pos, client, work_dir, status_msg)
        if not src:
            return
        await facade.edit_message(status_msg, "`Measuring original-display 900p retention…`",
                                  force=True, min_interval=0.0)
        container_options = {"container": container} if container == "mp4" else {}
        report = await run_av1_resolution_window(src, work_dir, offset, candidate_profile=candidate_profile,
                                                 metric_workers=metric_workers, fps=fps, reference_profile=reference_profile,
                                                 source_profile=source_profile, **container_options)
        if (report.get("candidate_profile") != candidate_profile or report.get("metric_workers") != metric_workers
                or report.get("fps") != fps or report.get("reference_profile") != reference_profile
                or report.get("sample_offset") != offset or report.get("source_profile") != source_profile
                or report.get("container", DEFAULT_RETENTION_CONTAINER) != container):
            raise ValueError("Mismatched retention measurement options")
        await show(format_retention_report(report))
    except ProbeHeadroomError:
        await show("<b>AV1 retention deferred.</b> Insufficient verified optional-probe RAM. Active encoder unchanged.")
    except TimeoutError:
        await show("<b>AV1 retention timed out.</b> Incomplete evidence is not a pass. Active encoder unchanged.")
    except RetentionSourceProfileError as exc:
        reasons = {
            "aspect_missing": "Original source does not explicitly declare its sample aspect ratio.",
            "aspect_not_square": "Original source does not declare square pixels (1:1).",
            "color_unqualified": "Original source lacks complete, consistent color range, matrix, transfer and primaries.",
            "mp4_clock_unqualified": "Original source does not provide an exact supported MP4 clock and display proof.",
        }
        reason = reasons.get(exc.reason, "Original source profile was not qualified.")
        await show("<b>AV1 retention unavailable.</b> " + reason + " Active encoder unchanged.")
    except (OSError, ValueError):
        await show("<b>AV1 retention unavailable.</b> Source or measurement witness was not qualified. Active encoder unchanged.")
    except Exception:
        await show("<b>AV1 retention unavailable.</b> Active encoder unchanged.")
    finally:
        if download_obj:
            try:
                await download_obj.clean_download()
            except Exception:
                pass
        await facade.async_rmtree(work_dir)

