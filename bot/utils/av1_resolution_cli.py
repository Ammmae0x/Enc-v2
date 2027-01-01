"""Explicit, report-only Telegram entry for one original-display retention window."""
from __future__ import annotations

import math
import shlex

from bot.utils.file_io import file_io
from bot.utils.probe_memory import ProbeHeadroomError

_MIB = 1024**2
_USAGE = "`/crftest retention --offset 16 [--candidate q40] [--metric-workers 1] [--fps 25 | --fps 24 --source-profile hevc10] [--reference q26-la14] [local path]` (or reply to a video)."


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
        DEFAULT_RETENTION_PROFILE, DEFAULT_RETENTION_REFERENCE, retention_candidate_crf,
        retention_reference_settings,
    )
    from bot.utils.av1_resolution_stage import (
        DEFAULT_RETENTION_FPS, DEFAULT_RETENTION_SOURCE, retention_source_settings,
    )

    remaining = tokens[2:]
    candidate_profile = DEFAULT_RETENTION_PROFILE
    metric_workers = 2
    fps = DEFAULT_RETENTION_FPS
    reference_profile = DEFAULT_RETENTION_REFERENCE
    source_profile = DEFAULT_RETENTION_SOURCE
    seen = set()
    while remaining and remaining[0] in ("--candidate", "--metric-workers", "--fps", "--reference", "--source-profile"):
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
        else:
            retention_reference_settings(value)
            reference_profile = value
    if remaining and remaining[0] == "--":
        remaining = remaining[1:]
    if len(remaining) > 1 or (remaining and remaining[0].startswith("--")):
        raise ValueError("Invalid retention source")
    retention_source_settings(source_profile, fps)
    return offset, remaining, candidate_profile, metric_workers, fps, reference_profile, source_profile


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


def format_retention_report(report):
    if report.get("report_only") is not True:
        raise ValueError("Unqualified retention report")
    if report["status"] not in ("full_sample_passed", "rejected"):
        raise ValueError("Unknown retention proof status")
    from bot.utils.av1_resolution_preview import retention_candidate_crf, retention_reference_settings
    from bot.utils.av1_resolution_stage import retention_fps, retention_source_settings

    crf = retention_candidate_crf(report.get("candidate_profile"))
    if report.get("candidate_crf") != crf:
        raise ValueError("Mismatched retention candidate identity")
    metric_workers = report.get("metric_workers")
    if type(metric_workers) is not int or metric_workers not in (1, 2):
        raise ValueError("Invalid retention metric workers")
    fps = retention_fps(report.get("fps"))
    source_profile = report.get("source_profile")
    codec, fmt, _ = retention_source_settings(source_profile, fps)
    ref_crf, lookahead, ref_filters = retention_reference_settings(report.get("reference_profile"))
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
    offset = report["sample_offset"]
    if type(offset) is not int or not 0 <= offset <= 604800:
        raise ValueError("Invalid retention sample offset")
    status = "PASS: sample quality and size gates" if report["status"] == "full_sample_passed" else "REJECT: sample did not pass every gate"
    return "\n".join([
        "<b>AV1 original-display retention — report only</b>",
        f"Window: {offset}–{offset + 4}s · {4 * fps} frames · {fps}fps",
        f"Native source: {codec.upper()} / {fmt}",
        f"x265 Q{ref_crf}/LA{lookahead} 720p: {ref / 1024:.1f} KiB",
        f"AV1 P4 Q{crf} 900p: {cand / 1024:.1f} KiB ({100 * (cand / ref - 1):+.2f}%)",
        f"VMAF workers: {metric_workers}",
        f"Mean VMAF delta: {delta['vmaf']:+.2f} / {delta['vmaf_v1']:+.2f}",
        f"Weak frames (v0/v1): {int(report['weak_frames'])}/{int(report['secondary_vmaf']['weak_frames'])}",
        f"Negative metric-window cells: {sum(int(x) for x in report['negative_second_windows'].values())}",
        f"Full-reference banding: {'pass' if report['banding']['status'] == 'passed' else 'reject'}",
        f"Encode time: {report['reference_encode_seconds']:.2f}s / {report['candidate_encode_seconds']:.2f}s",
        f"<b>{status}</b>",
        "Four-second evidence only; not full-video qualification. Active encoder and preset unchanged.",
    ])


async def run_retention_command(event, args, client, facade):
    """Use only the existing authorized media acquisition path; no Apply."""
    from bot.utils.av1_resolution_preview import run_av1_resolution_window

    try:
        offset, pos, candidate_profile, metric_workers, fps, reference_profile, source_profile = parse_retention_options(args)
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
        report = await run_av1_resolution_window(src, work_dir, offset, candidate_profile=candidate_profile,
                                                 metric_workers=metric_workers, fps=fps, reference_profile=reference_profile,
                                                 source_profile=source_profile)
        if (report.get("candidate_profile") != candidate_profile or report.get("metric_workers") != metric_workers
                or report.get("fps") != fps or report.get("reference_profile") != reference_profile
                or report.get("sample_offset") != offset or report.get("source_profile") != source_profile):
            raise ValueError("Mismatched retention measurement options")
        await show(format_retention_report(report))
    except ProbeHeadroomError:
        await show("<b>AV1 retention deferred.</b> Insufficient verified optional-probe RAM. Active encoder unchanged.")
    except TimeoutError:
        await show("<b>AV1 retention timed out.</b> Incomplete evidence is not a pass. Active encoder unchanged.")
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
