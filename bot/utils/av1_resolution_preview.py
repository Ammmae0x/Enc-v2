"""Opt-in research window for original-display 900p AV1 retention.

This internal preview measures one explicit four-second source window only.
It is not part of normal encoding or automatic codec selection.
"""
from __future__ import annotations

from pathlib import Path

from bot.utils.av1_full_scout import MAX_FULL_STATS_BYTES
from bot.utils.av1_retention_clock import (
    DEFAULT_RETENTION_CONTAINER, mp4_clock_witness, mp4_packet_bytes, retention_container, retention_mux_args,
)
from bot.utils.av1_resolution_scout import (
    _exact_profile, retention_decision, retention_stats_name, retention_vmaf_argv,
)
from bot.utils.av1_resolution_stage import (
    DEFAULT_RETENTION_FPS, DEFAULT_RETENTION_SOURCE, retention_fps,
    retention_source_settings, verified_retention_stage,
)
from bot.utils.av1_shared_scout import _FILTER, quality_first_display_color_qualified, read_bounded_scout_stats
from bot.utils.file_io import file_io

_MIB = 1024**2
_MAX_ENCODE_BYTES = 32 * _MIB
DEFAULT_RETENTION_PROFILE = "q43.75"
_RETENTION_CRFS = {"q43.75": "43.75", "q40": "40", "q38.5": "38.5"}
DEFAULT_RETENTION_REFERENCE = "q28-la12"
_RETENTION_REFERENCES = {"q28-la12": ("28", 12, 1), "q26-la14": ("26", 14, 2)}


def retention_reference_settings(profile):
    if not isinstance(profile, str) or profile not in _RETENTION_REFERENCES:
        raise ValueError("Unknown retention reference profile")
    return _RETENTION_REFERENCES[profile]


def retention_candidate_crf(profile: str) -> str:
    if not isinstance(profile, str) or profile not in _RETENTION_CRFS:
        raise ValueError("Unknown retention candidate profile")
    return _RETENTION_CRFS[profile]


def retention_candidate_settings(profile, *, fps, source_profile, reference_profile, container):
    """Validate the complete explicit candidate identity before acquiring media."""
    crf = retention_candidate_crf(profile)
    if profile == "q38.5" and (type(fps) is not int or
            (fps, source_profile, reference_profile, container) != (25, "h264-8bit", "q26-la14", "mp4")):
        raise ValueError("Q38.5 retention requires native H.264 25fps MP4 and Q26/LA14 reference")
    return crf


def retention_encode_argv(source, output, *, candidate=False, candidate_profile=DEFAULT_RETENTION_PROFILE,
                         fps=DEFAULT_RETENTION_FPS, reference_profile=DEFAULT_RETENTION_REFERENCE,
                         container=DEFAULT_RETENTION_CONTAINER, source_profile=DEFAULT_RETENTION_SOURCE):
    """Fixed reference and explicitly selected, bounded report-only candidate."""
    crf = retention_candidate_settings(candidate_profile, fps=fps, source_profile=source_profile,
                                        reference_profile=reference_profile, container=container)
    fps = retention_fps(fps)
    retention_container(container, fps, source_profile)
    ref_crf, lookahead, ref_filters = retention_reference_settings(reference_profile)
    if type(candidate) is not bool:
        raise ValueError("Unknown retention encode role")
    src, dst = str(source), str(output)
    if not src or not dst or "://" in src or "://" in dst or Path(src) == Path(dst):
        raise ValueError("Distinct local retention paths required")
    argv = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-n",
        "-threads", "2", "-protocol_whitelist", "file", "-noautorotate", "-i", src,
        "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
        "-vf", "scale=1600:900:flags=lanczos" if candidate else _FILTER,
        "-filter_threads", "1" if candidate else str(ref_filters), "-g", str(4 * fps),
    ]
    if candidate:
        argv += ["-c:v", "libsvtav1", "-preset", "4", "-svtav1-params",
                 f"crf={crf}:lp=1:lookahead=8:hierarchical-levels=4:tune=1:"
                 "qp-scale-compress-strength=3:luminance-qp-bias=10"]
    else:
        argv += ["-c:v", "libx265", "-preset", "fast", "-crf", ref_crf, "-x265-params",
                 f"pools=2:frame-threads=1:rc-lookahead={lookahead}:aq-mode=2:no-sao=1:"
                 "deblock=-1,-1:strong-intra-smoothing=0"]
    return argv + ["-fps_mode", "passthrough", "-enc_time_base", "demux",
                   "-threads", "2", "-fs", str(_MAX_ENCODE_BYTES)] + retention_mux_args(container) + [dst]


async def run_av1_resolution_window(source, work_dir, start, *, runner=None,
                                    candidate_profile=DEFAULT_RETENTION_PROFILE, metric_workers=2,
                                    fps=DEFAULT_RETENTION_FPS, reference_profile=DEFAULT_RETENTION_REFERENCE,
                                    source_profile=DEFAULT_RETENTION_SOURCE, container=DEFAULT_RETENTION_CONTAINER):
    """Evaluate a single exact-quality/size sample, never activate a codec.

    Source-stage context owns the exclusive media slot and 210s total
    deadline. Output identity, exact samples and bounded stats are verified
    before the quality decision. Inconclusive/deferred probes raise, allowing
    opt-in command integration to report them rather than promote the result.
    """
    crf = retention_candidate_settings(candidate_profile, fps=fps, source_profile=source_profile,
                                        reference_profile=reference_profile, container=container)
    fps = retention_fps(fps)
    ref_crf, lookahead, ref_filters = retention_reference_settings(reference_profile)
    retention_source_settings(source_profile, fps)
    retention_container(container, fps, source_profile)
    if type(metric_workers) is not int or metric_workers not in (1, 2):
        raise ValueError("Unknown retention metric worker count")
    # One metric worker deliberately trades throughput for lower memory.
    # Keep the enclosing 210-second stage deadline and the two-worker limit.
    metric_timeout = 55 if metric_workers == 1 else 35
    from bot.utils.av1_adaptive_preview import _run_bounded, _sample_witness, _source_identity
    from bot.utils.av1_probe_admission import prepare_av1_optional_probe
    from bot.utils.sample_utils import run_subprocess_exec

    if runner is None:
        runner = run_subprocess_exec

    stage_options = {"container": container} if container == "mp4" else {}
    async with verified_retention_stage(source, work_dir, start, runner=runner, fps=fps,
                                        source_profile=source_profile, **stage_options) as proof:
        stage = proof["stage"]
        scratch = stage.parent
        reference, candidate = scratch / f"reference.{container}", scratch / f"candidate.{container}"
        identities = {stage: await file_io(_source_identity, stage)}
        profiles = {}
        points = {}
        elapsed = {}
        packet_sizes = {}

        async def unchanged():
            for path, identity in identities.items():
                if await file_io(_source_identity, path) != identity:
                    raise ValueError("Retention encode changed")

        for is_candidate, path in ((False, reference), (True, candidate)):
            argv = retention_encode_argv(stage, path, candidate=is_candidate, candidate_profile=candidate_profile,
                                         fps=fps, reference_profile=reference_profile, container=container,
                                         source_profile=source_profile)
            floor = 768
            if is_candidate:
                argv, required = await prepare_av1_optional_probe(argv)
                if required is not None:
                    floor = max(floor, (required + _MIB - 1) // _MIB)
            await unchanged()
            # SVT emits its normal version/config banner directly to stderr
            # even under -v error. Require exit success plus full decoded proof.
            _, elapsed[is_candidate] = await _run_bounded(
                argv, runner, floor=floor, timeout=80 if is_candidate else 40)
            identity = await file_io(_source_identity, path)
            if not 0 < identity[2] <= _MAX_ENCODE_BYTES:
                raise ValueError("Retention output exceeds byte budget")
            identities[path] = identity
            if container == "mp4":
                profiles[is_candidate], points[is_candidate] = await mp4_clock_witness(
                    path, runner, fps, source_profile=source_profile)
            else:
                profiles[is_candidate], points[is_candidate] = await _sample_witness(path, runner, fps)
            expected_shape = (1600, 900) if is_candidate else (1280, 720)
            expected_codec = "av1" if is_candidate else "hevc"
            if (points[is_candidate] != proof["source_pts"]
                    or not _exact_profile(profiles[is_candidate], expected_shape, expected_codec, "yuv420p10le")):
                raise ValueError("Retention output profile or cadence differs")
            await unchanged()
            if container == "mp4":
                packet_sizes[is_candidate] = await mp4_packet_bytes(
                    path, runner, fps=fps, file_bytes=identity[2], source_profile=source_profile)
                await unchanged()

        if not quality_first_display_color_qualified(
                proof["original_profile"], proof["stage_profile"], profiles[False], profiles[True]):
            raise ValueError("Retention output color differs")
        texts = []
        for is_candidate, path in ((False, reference), (True, candidate)):
            for secondary in (False, True):
                await unchanged()
                argv = retention_vmaf_argv(stage, path, candidate=is_candidate, secondary=secondary,
                                           metric_workers=metric_workers)
                await _run_bounded(argv, runner, floor=768, timeout=metric_timeout, cwd=scratch, strict_stderr=True)
                stats = scratch / retention_stats_name(candidate=is_candidate, secondary=secondary)
                texts.append(await file_io(read_bounded_scout_stats, stats, limit=MAX_FULL_STATS_BYTES))
                await unchanged()

        report = retention_decision(
            *texts,
            original_profile=proof["original_profile"], stage_profile=proof["stage_profile"],
            reference_profile=profiles[False], candidate_profile=profiles[True],
            source_pts=proof["source_pts"], stage_pts=proof["stage_pts"],
            reference_pts=points[False], candidate_pts=points[True],
            source_frame_hashes=proof["source_frame_hashes"], stage_frame_hashes=proof["stage_frame_hashes"],
            reference_bytes=identities[reference][2], candidate_bytes=identities[candidate][2], fps=fps,
            source_profile=source_profile, container=container,
            reference_packet_bytes=packet_sizes.get(False), candidate_packet_bytes=packet_sizes.get(True),
        )
        await unchanged()
        return dict(report, sample_offset=start, sample_seconds=4,
                    reference_bytes=identities[reference][2], candidate_bytes=identities[candidate][2],
                    reference_encode_seconds=elapsed[False], candidate_encode_seconds=elapsed[True],
                    stage_bytes=proof["stage_bytes"], report_only=True, candidate_profile=candidate_profile,
                    candidate_crf=crf, metric_workers=metric_workers, fps=fps, sample_frames=4 * fps,
                    reference_profile=reference_profile, reference_crf=ref_crf,
                    reference_lookahead=lookahead, reference_filter_threads=ref_filters,
                    source_profile=source_profile, container=container)

