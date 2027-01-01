"""Opt-in research window for original-display 900p AV1 retention.

This internal preview measures one explicit four-second source window only.
It is not part of normal encoding or automatic codec selection.
"""
from __future__ import annotations

from pathlib import Path

from bot.utils.av1_full_scout import MAX_FULL_STATS_BYTES
from bot.utils.av1_resolution_scout import (
    _exact_profile, retention_decision, retention_stats_name, retention_vmaf_argv,
)
from bot.utils.av1_resolution_stage import verified_retention_stage
from bot.utils.av1_shared_scout import _FILTER, quality_first_display_color_qualified, read_bounded_scout_stats
from bot.utils.file_io import file_io

_MIB = 1024**2
_MAX_ENCODE_BYTES = 32 * _MIB


def retention_encode_argv(source, output, *, candidate=False):
    """Fixed Q28/LA12 reference vs measured 900p P4 Q43.75 candidate."""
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
        "-filter_threads", "1", "-g", "120",
    ]
    if candidate:
        argv += ["-c:v", "libsvtav1", "-preset", "4", "-svtav1-params",
                 "crf=43.75:lp=1:lookahead=8:hierarchical-levels=4:tune=1:"
                 "qp-scale-compress-strength=3:luminance-qp-bias=10"]
    else:
        argv += ["-c:v", "libx265", "-preset", "fast", "-crf", "28", "-x265-params",
                 "pools=2:frame-threads=1:rc-lookahead=12:aq-mode=2:no-sao=1:"
                 "deblock=-1,-1:strong-intra-smoothing=0"]
    return argv + ["-fps_mode", "passthrough", "-enc_time_base", "demux",
                   "-threads", "2", "-fs", str(_MAX_ENCODE_BYTES), "-f", "matroska", dst]


async def run_av1_resolution_window(source, work_dir, start, *, runner=None):
    """Evaluate a single exact-quality/size sample, never activate a codec.

    Source-stage context owns the exclusive media slot and 210s total
    deadline. Output identity, exact samples and bounded stats are verified
    before the quality decision. Inconclusive/deferred probes raise, allowing
    opt-in command integration to report them rather than promote the result.
    """
    from bot.utils.av1_adaptive_preview import _run_bounded, _sample_witness, _source_identity
    from bot.utils.av1_probe_admission import prepare_av1_optional_probe
    from bot.utils.sample_utils import run_subprocess_exec

    if runner is None:
        runner = run_subprocess_exec

    async with verified_retention_stage(source, work_dir, start, runner=runner) as proof:
        stage = proof["stage"]
        scratch = stage.parent
        reference, candidate = scratch / "reference.mkv", scratch / "candidate.mkv"
        identities = {stage: await file_io(_source_identity, stage)}
        profiles = {}
        points = {}
        elapsed = {}

        async def unchanged():
            for path, identity in identities.items():
                if await file_io(_source_identity, path) != identity:
                    raise ValueError("Retention encode changed")

        for is_candidate, path in ((False, reference), (True, candidate)):
            argv = retention_encode_argv(stage, path, candidate=is_candidate)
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
            profiles[is_candidate], points[is_candidate] = await _sample_witness(path, runner, 30)
            expected_shape = (1600, 900) if is_candidate else (1280, 720)
            expected_codec = "av1" if is_candidate else "hevc"
            if (points[is_candidate] != proof["source_pts"]
                    or not _exact_profile(profiles[is_candidate], expected_shape, expected_codec, "yuv420p10le")):
                raise ValueError("Retention output profile or cadence differs")
            await unchanged()

        if not quality_first_display_color_qualified(
                proof["original_profile"], proof["stage_profile"], profiles[False], profiles[True]):
            raise ValueError("Retention output color differs")
        texts = []
        for is_candidate, path in ((False, reference), (True, candidate)):
            for secondary in (False, True):
                await unchanged()
                argv = retention_vmaf_argv(stage, path, candidate=is_candidate, secondary=secondary)
                await _run_bounded(argv, runner, floor=768, timeout=35, cwd=scratch, strict_stderr=True)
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
            reference_bytes=identities[reference][2], candidate_bytes=identities[candidate][2],
        )
        await unchanged()
        return dict(report, sample_offset=start, sample_seconds=4,
                    reference_bytes=identities[reference][2], candidate_bytes=identities[candidate][2],
                    reference_encode_seconds=elapsed[False], candidate_encode_seconds=elapsed[True],
                    stage_bytes=proof["stage_bytes"], report_only=True)
