"""Report-only, bounded per-source AV1 preview.

Do not use its result as an encoder selection or a production quality guarantee.
The default preview stops at the first definite size/speed/PSNR rejection; a successful
scout still needs independent full fidelity evidence.
"""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from decimal import Decimal
from fractions import Fraction
import json
import math
import time
from pathlib import Path

from bot.utils.file_io import file_io, temporary_directory
from bot.utils.av1_full_scout import (
    MAX_FULL_STATS_BYTES, full_scout_decision, full_vmaf_argv, full_vmaf_stats_name,
)
from bot.utils.av1_lossless_stage import (
    MAX_STAGE_BYTES, hd_lossless_stage_argv, hd_stage_decode_hash_argv,
    measured_hd_stage_source, read_stage_hash, verify_hd_stage_hashes,
)
from bot.utils.av1_retention_clock import parse_sample_video_packet_bytes
from bot.utils.av1_shared_scout import (
    _FILTER, _profile_stream_consistent, _shape, _unqualified_display_matrix, direct_source_shape,
    measured_stage_metadata, measured_native720_hevc8_metadata, portrait_aspect_verified,
    quality_first_display_color_qualified, read_bounded_scout_stats, run_shared_psnr_scout,
    sample_cadence,
)
from bot.utils.probe_memory import ProbeHeadroomError

_MIB = 1024**2
_SAMPLE_SECONDS = 4
_QUICK_PREVIEW_TIMEOUT_SECONDS = 90
_FULL_PREVIEW_TIMEOUT_SECONDS = 120
_NATIVE720_QUALITY_FIRST_PREVIEW_TIMEOUT_SECONDS = 210
_NATIVE720_H264_REF28_PREVIEW_TIMEOUT_SECONDS = 330
_NATIVE720_H264_REF28_SAMPLE_TIMEOUT_SECONDS = 60
_NATIVE720_H264_REF26_PREVIEW_TIMEOUT_SECONDS = 480
_NATIVE720_H264_REF26_SAMPLE_TIMEOUT_SECONDS = 120
_NATIVE720_H264_REF28_60_PREVIEW_TIMEOUT_SECONDS = 420
_NATIVE720_H264_REF28_60_SAMPLE_TIMEOUT_SECONDS = 90
_NATIVE720_H264_REF26_60_PREVIEW_TIMEOUT_SECONDS = 540
_NATIVE720_H264_REF26_60_SAMPLE_TIMEOUT_SECONDS = 120
_NATIVE720_H264_REF28_60_SIZE_RETRY_TIMEOUT_SECONDS = 150
_NATIVE720_H264_REF28_60_SIZE_RETRY_BUDGET_SECONDS = 780
_NATIVE720_H264_REF28_60_QUALITY_RETRY_BUDGET_SECONDS = 600


def _preview_budget_seconds(recipe, *, full, quality_first):
    """Give only the measured slower, opt-in original-detail trial more time."""
    if (full is True and quality_first is True
            and recipe.get("quality_first_native720_h264_ref28_60_quality_retry") is True):
        return _NATIVE720_H264_REF28_60_QUALITY_RETRY_BUDGET_SECONDS
    if (full is True and quality_first is True
            and recipe.get("quality_first_native720_h264_ref28_60_size_retry") is True):
        return _NATIVE720_H264_REF28_60_SIZE_RETRY_BUDGET_SECONDS
    if (full is True and quality_first is True
            and recipe.get("quality_first_native720_h264_ref26_60") is True):
        return _NATIVE720_H264_REF26_60_PREVIEW_TIMEOUT_SECONDS
    if (full is True and quality_first is True
            and recipe.get("quality_first_native720_h264_ref28_60") is True):
        return _NATIVE720_H264_REF28_60_PREVIEW_TIMEOUT_SECONDS
    if (full is True and quality_first is True
            and recipe.get("quality_first_native720_h264_ref26") is True):
        return _NATIVE720_H264_REF26_PREVIEW_TIMEOUT_SECONDS
    if (full is True and quality_first is True
            and recipe.get("quality_first_native720_h264_ref28") is True):
        return _NATIVE720_H264_REF28_PREVIEW_TIMEOUT_SECONDS
    if (full is True and quality_first is True
            and recipe.get("quality_first_native720") is True):
        return _NATIVE720_QUALITY_FIRST_PREVIEW_TIMEOUT_SECONDS
    return _FULL_PREVIEW_TIMEOUT_SECONDS if full else _QUICK_PREVIEW_TIMEOUT_SECONDS


def _preview_source_shape(profile):
    if not _profile_stream_consistent(profile):
        return None, False
    shape = _shape(profile)
    if shape is not None:
        # The narrow portrait sample geometry is verified only after the
        # lossless shared prefilter, not as a native-input preview family.
        return (None, False) if shape == (406, 720) else (shape, False)
    # Only enumerated H.264 8-bit source families get this disposable
    # path. Portrait width is measured scale=-2 output of those exact
    # shapes, not a general aspect ratio assumption.
    if (not isinstance(profile, dict) or profile.get("vcodec") != "h264"
            or profile.get("pix_fmt") != "yuv420p"):
        return None, False
    dims = (profile.get("width"), profile.get("height"))
    if any(type(value) is not int for value in dims):
        return None, False
    if dims == (1920, 1080):
        width = 1280
    elif dims in ((1080, 1920), (720, 1280), (540, 960)):
        streams = profile.get("video_streams")
        if (isinstance(streams, list) and streams and isinstance(streams[0], dict)
                and streams[0].get("sample_aspect_ratio") not in (None, "1:1", "N/A")):
            return None, False
        width = 406
    else:
        return None, False
    shape = _shape(dict(profile, width=width, height=720))
    return shape, shape is not None


def preview_recipe(profile):
    """Select a measured-family proposal to test, never to activate."""
    shape, prefiltered = _preview_source_shape(profile)
    if isinstance(profile, dict) and (profile.get("width"), profile.get("height")) in ((720, 1280), (540, 960)):
        return None  # exact full/long proposal is selected below using the actual visual span
    if shape is None or profile.get("vcodec") not in ("h264", "hevc"):
        return None
    rate = profile.get("fps")
    if type(rate) not in (int, float) or not math.isfinite(rate):
        return None
    cadence_rate = None
    if rate in (24, 25, 30, 60):
        fps = int(rate)
    else:
        # Use exact matching nominal and average metadata, never a rounded
        # float alone. Actual decoded samples still must prove that clock.
        fps = next((n for n in (24, 30, 60)
                    if profile.get("r_frame_rate") == profile.get("avg_frame_rate") == f"{n * 1000}/1001"
                    and abs(rate - n * 1000 / 1001) <= .001), None)
        if fps is None:
            return None
        cadence_rate = (fps * 1000, 1001)
    if (prefiltered and (fps not in (25, 30) or cadence_rate not in (None, (30000, 1001)))
            or (shape == (406, 720) and fps not in (25, 30))):
        return None
    if profile.get("vcodec") == "hevc" and profile.get("pix_fmt") == "yuv420p10le" and fps == 24:
        q = 36
    elif fps == 60 or profile["height"] <= 480:
        q = 42
    else:
        q = 38
    recipe = {"fps": fps, "av1_crf": q, "reference_crf": 26, "gop": 4 * fps,
              "prefiltered": prefiltered, "cadence_rate": cadence_rate}
    # A separate, measured neutral 480p HEVC10 integer-24 family. This is
    # only a proposal to test; the per-source gates remain mandatory.
    if (shape == (854, 480) and profile.get("vcodec") == "hevc"
            and profile.get("pix_fmt") == "yuv420p10le"
            and cadence_rate is None and direct_source_shape(profile, fps)):
        recipe.update(av1_crf=32.5, av1_preset=7, av1_tune=1, av1_qpc=2)
    if prefiltered and measured_hd_stage_source(profile):
        recipe["verified_h264_stage"] = True
    # Portrait 25 fps is newly qualified only for this exact, independently
    # witnessed stage family; never broaden it to the generic FFV1 route.
    if shape == (406, 720) and fps == 25 and not recipe.get("verified_h264_stage"):
        return None
    return recipe


def _long_portrait_full_proposal(profile, recipe, duration, *, full):
    """Only propose the measured P8 candidate for long verified full previews."""
    if (full is True and recipe.get("verified_h264_stage") is True
            and recipe.get("fps") == 30 and recipe.get("cadence_rate") is None
            and (profile.get("width"), profile.get("height")) == (1080, 1920)
            and type(duration) in (int, float) and math.isfinite(duration) and duration >= 600):
        return dict(recipe, av1_crf=38.25, av1_preset=8, av1_tune=4, av1_qpc=0)
    return recipe


def _long_native480_full_qualified(profile, recipe, duration, video_start, *, full):
    """Only an exact native progressive square-pixel H2648 480p24 full preview."""
    if not (full is True and recipe.get("fps") == 24
            and recipe.get("cadence_rate") is None and not recipe.get("prefiltered")
            and type(duration) in (int, float) and math.isfinite(duration) and duration >= 600
            and video_start == 0 and isinstance(profile.get("format"), dict)
            and str(profile["format"].get("start_time")) in ("0", "0.0", "0.000000")
            and profile.get("r_frame_rate") == profile.get("avg_frame_rate") == "24/1"
            and measured_stage_metadata(profile, "left", dims=(854, 480),
                                        codec="h264", pix_fmt="yuv420p")):
        return False
    stream = profile["video_streams"][0]
    disposition = stream.get("disposition")
    if (stream.get("r_frame_rate") != "24/1" or stream.get("avg_frame_rate") != "24/1"
            or not isinstance(disposition, dict) or disposition.get("attached_pic") != 0):
        return False
    return True


def _long_native480_full_proposal(profile, recipe, duration, video_start, *, full):
    if not _long_native480_full_qualified(profile, recipe, duration, video_start, full=full):
        return recipe
    return dict(recipe, av1_crf=32.5, av1_preset=7, av1_tune=1, av1_qpc=2)

def preview_offsets(duration):
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 16:
        return []
    offsets = [int(duration * p) for p in (0.15, 0.50, 0.85)]
    if offsets[-1] + _SAMPLE_SECONDS > duration:
        offsets[-1] = int(duration - _SAMPLE_SECONDS)
    if any(b - a < _SAMPLE_SECONDS for a, b in zip(offsets, offsets[1:])):
        return []
    return offsets


def _extract_argv(source, output, pix_fmt, start, *, prefiltered=False):
    # A nominal CFR header is not proof: FFmpeg's default encoder timebase
    # can round irregular source PTS back onto a constant frame grid.
    argv = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
        "-threads", "2", "-protocol_whitelist", "file", "-ss", f"{start:.3f}",
        "-i", str(source), "-t", str(_SAMPLE_SECONDS), "-map", "0:V:0",
        "-an", "-sn", "-dn", "-fps_mode", "passthrough", "-enc_time_base", "demux",
    ]
    if prefiltered:
        argv.extend(["-vf", _FILTER, "-filter_threads", "2"])
        pix_fmt = "yuv420p10le"
    return argv + ["-c:v", "ffv1", "-level", "3", "-pix_fmt", pix_fmt,
                   "-threads", "2", str(output)]


def _unique_probe_object(pairs):
    """Reject duplicate ffprobe JSON evidence rather than keeping its last value."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Ambiguous ffprobe evidence")
        obj[key] = value
    return obj


def _packet_window_bytes(stdout, offset, fps, cadence_rate=None):
    """Verify packet proxy coverage; packet bytes do not measure quality."""
    rate = sample_cadence(fps, cadence_rate)
    if rate is None:
        raise ValueError("Unsupported packet proxy cadence")
    num, den = rate
    rows = json.loads(stdout, object_pairs_hook=_unique_probe_object)["packets"]
    if not isinstance(rows, list) or not 0 < len(rows) <= 2048:
        raise ValueError("Packet proxy exceeded bound")
    selected = []
    for row in rows:
        point, size = row["pts_time"], row["size"]
        if (not isinstance(point, str) or len(point) > 40 or not isinstance(size, str)
                or not 0 < len(size) <= 8 or not size.isascii() or not size.isdecimal()):
            raise ValueError("Invalid packet proxy data")
        point, size = Decimal(point), int(size)
        if not point.is_finite() or not 0 < size <= 32 * _MIB:
            raise ValueError("Invalid packet proxy data")
        if offset <= point < offset + _SAMPLE_SECONDS:
            selected.append((point, size))
    selected.sort()
    if len(selected) != _SAMPLE_SECONDS * fps:
        raise ValueError("Incomplete packet proxy window")
    first = selected[0][0]
    if first - offset > Decimal(den) / num + Decimal(".001"):
        raise ValueError("Incomplete packet proxy start")
    if any(abs(point - first - Decimal(i) * den / num) > Decimal(".001")
           for i, (point, _) in enumerate(selected)):
        raise ValueError("Unverified packet proxy cadence")
    return sum(size for _, size in selected)


async def _order_preview_offsets(path, offsets, recipe, profile, video_start, duration, runner):
    """Cheap seek-only packet proxy orders existing samples, never admits a codec.

    A missing, damaged or unqualified packet window keeps the original order.
    The fixed-duration, zero-origin scope avoids confusing seek positions with
    absolute packet PTS on delayed or nonzero-origin sources.
    """
    fmt = profile.get("format")
    if (duration < 45 or video_start != 0 or not isinstance(fmt, dict)
            or str(fmt.get("start_time")) not in ("0", "0.0", "0.000000")):
        return offsets
    values = {}
    try:
        for offset in offsets:
            argv = [
                "ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist", "file",
                "-select_streams", "V:0", "-read_intervals", f"{offset}%{offset + 5}",
                "-show_packets", "-show_entries", "packet=pts_time,size", "-of", "json", "-i", str(path),
            ]
            stdout, _ = await _run_bounded(argv, runner, floor=320, timeout=2.0, max_stdout=131072)
            values[offset] = _packet_window_bytes(stdout, offset, recipe["fps"], recipe.get("cadence_rate"))
    except ProbeHeadroomError:
        raise  # do not attempt more work after a measured memory denial
    except (OSError, RuntimeError, TimeoutError, ValueError, TypeError, KeyError, ArithmeticError):
        return offsets
    median = sorted(values.values())[len(offsets) // 2]
    # Most different from the median first; stable order on ties. All original
    # offsets remain candidates and the strict quality/size gates are unchanged.
    return sorted(offsets, key=lambda offset: -abs(values[offset] - median))


def _reference_28_source_qualified(profile, recipe, video_start):
    """Match the two measured native HEVC8 clocks for the alternate reference."""
    dims = (profile.get("width"), profile.get("height"))
    fps = recipe.get("fps")
    if (dims, fps) not in (((854, 480), 24), ((1280, 720), 30)):
        return False
    fmt = profile.get("format")
    rate = f"{fps}/1"
    if (video_start != 0 or not isinstance(fmt, dict)
            or str(fmt.get("start_time")) not in ("0", "0.0", "0.000000")
            or recipe.get("prefiltered") or recipe.get("cadence_rate") is not None
            or profile.get("r_frame_rate") != rate or profile.get("avg_frame_rate") != rate
            or not measured_stage_metadata(profile, "left", dims=dims, codec="hevc", pix_fmt="yuv420p")):
        return False
    stream = profile["video_streams"][0]
    disposition = stream.get("disposition")
    return (stream.get("r_frame_rate") == rate and stream.get("avg_frame_rate") == rate
            and isinstance(disposition, dict) and disposition.get("attached_pic") == 0)


def _quality_first_native480_proposal(profile, recipe, duration, video_start):
    """Measured P5 quality/size proposal, never a source admission decision."""
    if (type(duration) not in (int, float) or not math.isfinite(duration) or duration < 60
            or (profile.get("width"), profile.get("height")) != (854, 480)
            or recipe.get("fps") != 24 or recipe.get("av1_crf") != 42
            or recipe.get("av1_preset", 9) != 9 or recipe.get("av1_tune", 4) != 4
            or recipe.get("av1_qpc") is not None
            or any(profile.get(k) not in (None, "", "unknown")
                   for k in ("color_space", "color_primaries", "color_transfer"))
            or profile.get("color_range") not in (None, "tv")
            or profile.get("chroma_location") not in (None, "left")
            or not _reference_28_source_qualified(profile, recipe, video_start)):
        return recipe
    # Lower speed preset is intentional. A full sampled quality/size verdict
    # is still mandatory, and other source families/recipes cannot inherit it.
    return dict(recipe, av1_crf=32.5, av1_preset=5, av1_tune=1, av1_qpc=3,
                quality_first_native480=True)


def _quality_first_native480_retry_crf(recipe, expected_shape):
    """One measured alternate after definite first-window size loss only."""
    if (expected_shape != (854, 480) or recipe.get("quality_first_native480") is not True
            or recipe.get("fps") != 24 or recipe.get("cadence_rate") is not None
            or recipe.get("prefiltered") or recipe.get("av1_preset") != 5
            or recipe.get("av1_crf") != 32.5 or recipe.get("av1_tune") != 1
            or recipe.get("av1_qpc") != 3):
        return None
    return {26: 34, 28: 36.5}.get(recipe.get("reference_crf", 26))


def _direct_preview_source(profile, recipe, video_start, duration, *, full=False):
    # Quality-first native720 must retain a decoded original lossless stage.
    # Existing staged-vs-direct parity was measured against CRF26 only.
    if recipe.get("quality_first_native720") is True or recipe.get("reference_crf", 26) != 26:
        return False
    fmt = profile.get("format")
    native720_hevc8 = (
        (profile.get("width"), profile.get("height")) == (1280, 720)
        and profile.get("vcodec") == "hevc" and profile.get("pix_fmt") == "yuv420p"
    )
    if native720_hevc8:
        # The direct HEVC8 720p30 experiment used the exact P9/Q38/T4
        # implicit-QPC recipe, one progressive square-pixel 8-bit stream
        # and integer cadence. Do not broaden other recipes or clocks.
        if (recipe.get("fps") != 30 or recipe.get("av1_crf") != 38
                or recipe.get("av1_preset", 9) != 9 or recipe.get("av1_tune", 4) != 4
                or recipe.get("av1_qpc") is not None
                or profile.get("r_frame_rate") != "30/1" or profile.get("avg_frame_rate") != "30/1"
                or not measured_native720_hevc8_metadata(profile)):
            return False
        stream = profile["video_streams"][0]
        disposition = stream.get("disposition")
        if (stream.get("r_frame_rate") != "30/1" or stream.get("avg_frame_rate") != "30/1"
                or not isinstance(disposition, dict) or disposition.get("attached_pic") != 0):
            return False
    if ((profile.get("width"), profile.get("height")) == (854, 480)
            and profile.get("vcodec") in ("h264", "hevc") and profile.get("pix_fmt") == "yuv420p"):
        # The native 8-bit quick-path measurements used integer24 only.
        # The decoded four-second witness still proves the local cadence.
        streams = profile.get("video_streams")
        if (profile.get("r_frame_rate") != "24/1" or profile.get("avg_frame_rate") != "24/1"
                or not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict)
                or streams[0].get("r_frame_rate") != "24/1"
                or streams[0].get("avg_frame_rate") != "24/1"):
            return False
    verified_long_h264 = (
        _long_native480_full_qualified(profile, recipe, duration, video_start, full=full)
        and recipe.get("av1_crf") == 32.5 and recipe.get("av1_preset") == 7
        and recipe.get("av1_tune") == 1 and recipe.get("av1_qpc") == 2
    )
    return (duration >= 45 and video_start == 0
            and isinstance(fmt, dict)
            and str(fmt.get("start_time")) in ("0", "0.0", "0.000000")
            and recipe["cadence_rate"] is None and not recipe["prefiltered"]
            # Other full H.264 variants retain staging. Six measured long
            # native 480p24 windows proved exact full-metric direct parity.
            and (not full or (profile.get("vcodec") == "hevc" and profile.get("pix_fmt") == "yuv420p10le")
                 or verified_long_h264 or native720_hevc8)
            and direct_source_shape(profile, recipe["fps"]))


def _quality_first_native720_h264_qualified(profile, recipe, duration, video_start, reference_crf, *, fps=30):
    """Report-only native H2648 BT.709 exact integer cadence source, never direct input."""
    if fps not in (30, 60):
        return False
    cadence = f"{fps}/1"
    fmt = profile.get("format")
    if not (type(duration) in (int, float) and math.isfinite(duration) and duration >= 45
            and video_start == 0 and isinstance(fmt, dict)
            and str(fmt.get("start_time")) in ("0", "0.0", "0.000000")
            and recipe.get("fps") == fps and recipe.get("cadence_rate") is None
            and not recipe.get("prefiltered") and recipe.get("reference_crf", 26) == reference_crf
            and recipe.get("av1_crf") == (42 if fps == 60 else 38) and recipe.get("av1_preset", 9) == 9
            and recipe.get("av1_tune", 4) == 4 and recipe.get("av1_qpc") is None
            and profile.get("r_frame_rate") == profile.get("avg_frame_rate") == cadence
            and measured_stage_metadata(profile, "left", dims=(1280, 720), codec="h264",
                                        pix_fmt="yuv420p", color_tags=("bt709",) * 3)
            and all(profile.get(k) in (None, "bt709")
                    for k in ("color_space", "color_transfer", "color_primaries"))):
        return False
    stream = profile["video_streams"][0]
    disposition = stream.get("disposition")
    return (stream.get("r_frame_rate") == stream.get("avg_frame_rate") == cadence
            and isinstance(disposition, dict) and disposition.get("attached_pic") == 0)


def _quality_first_native720_h264_ref28_qualified(profile, recipe, duration, video_start):
    return _quality_first_native720_h264_qualified(profile, recipe, duration, video_start, 28)


def _quality_first_native720_h264_ref26_qualified(profile, recipe, duration, video_start):
    return _quality_first_native720_h264_qualified(profile, recipe, duration, video_start, 26)


def _quality_first_native720_h264_ref28_60_qualified(profile, recipe, duration, video_start):
    return _quality_first_native720_h264_qualified(profile, recipe, duration, video_start, 28, fps=60)


def _quality_first_native720_h264_ref26_60_qualified(profile, recipe, duration, video_start):
    return _quality_first_native720_h264_qualified(profile, recipe, duration, video_start, 26, fps=60)


def _quality_first_native720_h264_ref26_60_grain_proposal(profile, recipe, duration, video_start):
    """Explicit experimental report candidate; never a default or active preset."""
    if not _quality_first_native720_h264_ref26_60_qualified(profile, recipe, duration, video_start):
        return None
    return dict(recipe, av1_crf=39, av1_preset=4, av1_tune=0, av1_qpc=3,
                quality_first_native720=True, quality_first_native720_h264_ref26_60=True,
                av1_hierarchy=2, av1_tf_strength=0,
                quality_first_native720_h264_ref26_60_grain_trial=True)


def _native720_h264_ref26_60_grain_trial(recipe):
    return (recipe.get("quality_first_native720_h264_ref26_60_grain_trial") is True
            and recipe.get("quality_first_native720_h264_ref26_60") is True
            and recipe.get("quality_first_native720") is True
            and recipe.get("reference_crf") == 26 and recipe.get("fps") == 60
            and recipe.get("av1_preset") == 4 and recipe.get("av1_crf") == 39
            and recipe.get("av1_tune") == 0 and recipe.get("av1_qpc") == 3
            and recipe.get("av1_hierarchy") == 2 and recipe.get("av1_tf_strength") == 0)


def _native720_h264_quality_trial(recipe):
    return (recipe.get("quality_first_native720_h264_ref26_60") is True
            or recipe.get("quality_first_native720_h264_ref28_60") is True
            or recipe.get("quality_first_native720_h264_ref28") is True
            or recipe.get("quality_first_native720_h264_ref26") is True)


def _quality_first_native720_proposal(profile, recipe, duration, video_start):
    """Only propose a measured bounded native720 BT.709 report-only trial."""
    if _quality_first_native720_h264_ref26_60_qualified(profile, recipe, duration, video_start):
        # Opt-in integer 60fps quality-only trial; never a production preset.
        return dict(recipe, av1_crf=38.25, av1_preset=3, av1_tune=1, av1_qpc=3,
                    quality_first_native720=True, quality_first_native720_h264_ref26_60=True,
                    av1_hierarchy=2, av1_tf_strength=0)
    if _quality_first_native720_h264_ref28_60_qualified(profile, recipe, duration, video_start):
        # Measured native integer 60fps only, not an active encoder choice.
        return dict(recipe, av1_crf=41, av1_preset=4, av1_tune=1, av1_qpc=3,
                    quality_first_native720=True, quality_first_native720_h264_ref28_60=True,
                    av1_hierarchy=2, av1_tf_strength=0)
    if _quality_first_native720_h264_ref26_qualified(profile, recipe, duration, video_start):
        # Optional report-only P2 trial, never a preset or production admission.
        return dict(recipe, av1_crf=35, av1_preset=2, av1_tune=1, av1_qpc=3,
                    quality_first_native720=True, quality_first_native720_h264_ref26=True,
                    av1_hierarchy=2, av1_tf_strength=0)
    if _quality_first_native720_h264_ref28_qualified(profile, recipe, duration, video_start):
        # Optional report-only proposal, never an active encoding recipe.
        return dict(recipe, av1_crf=37.5, av1_preset=3, av1_tune=1, av1_qpc=3,
                    quality_first_native720=True, quality_first_native720_h264_ref28=True,
                    av1_hierarchy=2, av1_tf_strength=0)
    if ((profile.get("width"), profile.get("height")) != (1280, 720)
            or profile.get("vcodec") != "hevc" or profile.get("pix_fmt") != "yuv420p"
            or recipe.get("reference_crf", 26) != 26
            or not _direct_preview_source(profile, recipe, video_start, duration, full=True)):
        return recipe
    stream = profile["video_streams"][0]
    # The independent holdout was explicitly tagged SDR BT.709. Do not extend
    # this proposal to unknown/partial color tags or other reference recipes.
    if tuple(stream.get(k) for k in ("color_space", "color_transfer", "color_primaries")) != ("bt709",) * 3:
        return recipe
    # No selection or persistence. Every sampled size, filtered and original
    # fidelity gate (including banding), deadline and memory check still applies.
    # P4 Q35.5 retains a quality margin over the more aggressive Q36
    # candidate while preserving a measured double-digit byte saving.
    return dict(recipe, av1_crf=35.5, av1_preset=4, av1_tune=1, av1_qpc=3,
                quality_first_native720=True)


def _encode_argv(source, output, recipe, *, av1, window_offset=None):
    fps = recipe["fps"]
    argv = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
        "-threads", "2", "-protocol_whitelist", "file",
    ]
    if window_offset is not None:
        argv.extend(["-ss", str(window_offset)])
    argv.extend(["-i", str(source)])
    if window_offset is not None:
        argv.extend(["-t", str(_SAMPLE_SECONDS)])
    argv.extend(["-map", "0:V:0", "-an", "-sn", "-dn"])
    if recipe.get("verified_h264_stage"):
        # Restore the measured FFV1 stage's unspecified chroma location.
        # An output flag alone did not reproduce AV1 packet/size identity.
        argv.extend(["-vf", "setparams=chroma_location=unspecified",
                     "-chroma_sample_location", "unspecified"])
    elif not recipe.get("prefiltered"):
        argv.extend(["-vf", _FILTER, "-filter_threads",
                     "1" if not av1 and recipe.get("reference_crf", 26) == 28 else "2"])
    argv.extend(["-pix_fmt", "yuv420p10le", "-g", str(4 * fps)])
    if av1:
        preset = recipe.get("av1_preset", 9)
        tune = recipe.get("av1_tune", 4)
        hierarchy = 2 if _native720_h264_quality_trial(recipe) else 4
        params = f"lp=1:lookahead=8:hierarchical-levels={hierarchy}:tune={tune}"
        argv.extend(["-c:v", "libsvtav1", "-preset", str(preset)])
        qpc = recipe.get("av1_qpc")
        if qpc is not None:
            # Match the measured dictionary order, including fractional CRF.
            params = f"crf={recipe['av1_crf']:g}:{params}:qp-scale-compress-strength={qpc}"
        else:
            argv.extend(["-crf", str(recipe["av1_crf"])])
        if _native720_h264_quality_trial(recipe):
            params += ":tf-strength=0"
        if _native720_h264_ref26_60_grain_trial(recipe):
            params += ":film-grain=4:film-grain-denoise=0"
        argv.extend(["-svtav1-params", params])
    else:
        reference_crf = recipe.get("reference_crf", 26)
        if type(reference_crf) is not int or reference_crf not in (26, 28):
            raise ValueError("Unsupported fixed reference")
        lookahead = 12 if reference_crf == 28 else 14
        argv.extend(["-c:v", "libx265", "-preset", "fast", "-crf", str(reference_crf), "-x265-params",
                     f"pools=2:frame-threads=1:rc-lookahead={lookahead}:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0"])
    argv.extend(["-fps_mode", "passthrough", "-enc_time_base", "demux"])
    return argv + ["-threads", "2", str(output)]


async def _run_bounded(argv, runner, *, floor=512, timeout=30.0, max_stdout=4096,
                       cwd=None, strict_stderr=False):
    from bot.utils.av1_admission import is_small_av1_cgroup, small_cgroup_av1_headroom
    from bot.utils.probe_memory import run_watched_probe
    from bot.utils.telemetry import read_container_memory, require_encode_probe_headroom

    memory = await file_io(read_container_memory, require_explicit_limit=True, cache_ttl_s=0.0)
    small_cgroup = is_small_av1_cgroup(memory)
    if small_cgroup:
        headroom = small_cgroup_av1_headroom(memory)
        if headroom is None or headroom < floor * _MIB:
            raise ProbeHeadroomError("Insufficient headroom for adaptive AV1 preview")
    else:
        avail = memory.get("available_bytes")
        if avail is None:
            avail = memory.get("free_bytes")
        if type(avail) not in (int, float) or not math.isfinite(avail):
            raise ProbeHeadroomError("Unknown headroom for adaptive AV1 preview")
        try:
            require_encode_probe_headroom(memory, floor)
        except RuntimeError as exc:
            raise ProbeHeadroomError("Insufficient headroom for adaptive AV1 preview") from exc

    if small_cgroup and argv[0] == "ffmpeg" and ("libx265" in argv or "libsvtav1" in argv):
        argv = list(argv)
        if "-filter_threads" in argv:
            argv[argv.index("-filter_threads") + 1] = "1"
        else:
            argv[1:1] = ["-filter_threads", "1"]

    async def operation():
        kwargs = {"timeout": timeout, "max_stdout": max_stdout, "max_stderr": 4096}
        if cwd is not None:
            kwargs["cwd"] = str(cwd)
        return await runner(argv, **kwargs)

    start = time.monotonic()
    rc, stdout, stderr = await run_watched_probe(
        operation, memory=memory, read_memory=read_container_memory, stage="av1_adaptive_preview",
        strict_av1_cgroup=small_cgroup,
    )
    if rc or not isinstance(stderr, str) or ((argv[0] == "ffprobe" or strict_stderr) and stderr.strip()):
        raise RuntimeError("Adaptive AV1 preview media tool failed")
    return stdout, max(.001, time.monotonic() - start)


async def _sample_witness(path, runner, fps, *, cadence_rate=None, window_offset=None, allow_retention_25=False,
                          retention_ffv1_10bit_stage=False):
    # Only the private, freshly generated native 10-bit FFV1 retention stage
    # may use two decoder threads. Keep every other input on the old bound.
    if type(retention_ffv1_10bit_stage) is not bool or (retention_ffv1_10bit_stage and (
            fps != 24 or window_offset is not None or cadence_rate is not None or allow_retention_25)):
        raise RuntimeError("Unqualified native retention stage witness")
    if type(allow_retention_25) is not bool or (allow_retention_25 and (fps != 25 or window_offset is None or cadence_rate is not None)):
        raise RuntimeError("Unqualified direct retention witness")
    rate = sample_cadence(fps, cadence_rate)
    if rate is None:
        raise RuntimeError("Adaptive AV1 preview sample cadence is unsupported")
    numerator, denominator = rate
    argv = [
        "ffprobe", "-v", "error", "-threads", "2" if retention_ffv1_10bit_stage else "1", "-protocol_whitelist", "file",
        "-select_streams", "V:0",
    ]
    if window_offset is not None:
        if type(window_offset) is not int or window_offset < 0 or (fps not in (24, 30) and not allow_retention_25) or cadence_rate is not None:
            raise RuntimeError("Unqualified direct AV1 witness")
        argv.extend(["-read_intervals", f"{window_offset}%{window_offset + 5}"])
    argv.extend(["-show_frames", "-show_streams", "-show_entries",
        "frame=best_effort_timestamp_time:stream=codec_name,width,height,pix_fmt,field_order,"
        "color_transfer,sample_aspect_ratio,color_range,chroma_location,color_space,color_primaries:"
        "stream_side_data=side_data_type,rotation,displaymatrix",
        "-of", "json", "-i", str(path),
    ])
    stdout, _ = await _run_bounded(argv, runner, floor=320, timeout=12.0, max_stdout=131072)
    try:
        payload = json.loads(stdout, object_pairs_hook=_unique_probe_object)
        streams = payload["streams"]
        if len(streams) != 1:
            raise ValueError("Missing primary video")
        stream = streams[0]
        # Do not silently erase a reflection or scale matrix by reducing the
        # witness to coded geometry and a normalized presentation clock.
        if not isinstance(stream, dict) or _unqualified_display_matrix(stream):
            raise ValueError("Unqualified sample display transform")
        if retention_ffv1_10bit_stage and (not isinstance(stream, dict) or stream.get("codec_name") != "ffv1"
                or stream.get("pix_fmt") != "yuv420p10le"
                or (stream.get("width"), stream.get("height")) != (1920, 1080)):
            raise ValueError("Unqualified native retention stage")
        points = [Decimal(f["best_effort_timestamp_time"]) for f in payload["frames"]]
        if any(not point.is_finite() for point in points):
            raise ValueError("Nonfinite decoded timestamp")
        if window_offset is not None:
            points = [point for point in points if window_offset <= point < window_offset + _SAMPLE_SECONDS]
            if not points or abs(points[0] - window_offset) > Decimal(".001"):
                raise ValueError("Unverified direct sample origin")
        if len(points) != _SAMPLE_SECONDS * fps:
            raise ValueError("Unverified sample frame count")
        normalized = tuple(p - points[0] for p in points)
        if any(abs(p - Decimal(i) * denominator / numerator) > Decimal(".001") for i, p in enumerate(normalized)):
            raise ValueError("Unverified sample cadence")
        profile = {
            "width": stream["width"], "height": stream["height"], "vcodec": stream["codec_name"],
            "pix_fmt": stream["pix_fmt"], "field_order": stream.get("field_order"),
            "color_transfer": stream.get("color_transfer"), "video_streams": [stream],
        }
        return profile, normalized
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError) as exc:
        raise RuntimeError("Adaptive AV1 preview sample witness failed") from exc


async def _sample_video_packet_bytes(path, runner, fps, *, cadence_rate=None, file_bytes):
    """Bounded demux-only witness; no decoded frames or packet payload returned."""
    if sample_cadence(fps, cadence_rate) is None:
        raise ValueError("Unsupported sample packet cadence")
    argv = ["ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist", "file",
            "-select_streams", "V:0", "-show_packets", "-show_entries", "packet=size",
            "-of", "json", "-i", str(path)]
    stdout, _ = await _run_bounded(argv, runner, floor=320, timeout=12.0, max_stdout=131072)
    return parse_sample_video_packet_bytes(stdout, expected_frames=_SAMPLE_SECONDS * fps,
                                           file_bytes=file_bytes)


async def _full_quality_window(source, reference, candidate, scratch, recipe, runner, *, window_offset=None):
    require_original = (recipe.get("quality_first_native480") is True
                        or recipe.get("quality_first_native720") is True)
    dual_model = _native720_h264_quality_trial(recipe)
    dual_options = {"dual_model": True} if dual_model else {}
    stage_identity = None
    if require_original:
        if recipe["prefiltered"] or window_offset is not None:
            raise ValueError("Original-detail metrics require an unfiltered lossless stage")
        stage_identity = await file_io(_source_identity, Path(source))

    async def stage_unchanged():
        if stage_identity is not None and await file_io(_source_identity, Path(source)) != stage_identity:
            raise ValueError("Original-detail source stage changed")

    async def metrics(path, is_candidate, *, original_detail=False):
        await stage_unchanged()
        argv = full_vmaf_argv(source, path, prefiltered=recipe["prefiltered"], candidate=is_candidate,
                             source_window_offset=window_offset, original_detail=original_detail,
                             banding=original_detail, **dual_options)
        await _run_bounded(argv, runner, floor=576 if dual_model else 512,
                           timeout=25, cwd=scratch, strict_stderr=True)
        stats = scratch / full_vmaf_stats_name(candidate=is_candidate, original_detail=original_detail)
        text = await file_io(read_bounded_scout_stats, stats, limit=MAX_FULL_STATS_BYTES)
        await stage_unchanged()
        return text

    async def compare(*, original_detail=False):
        ref_text = await metrics(reference, False, original_detail=original_detail)
        candidate_text = await metrics(candidate, True, original_detail=original_detail)
        return full_scout_decision(ref_text, candidate_text, recipe["fps"],
                                   banding=original_detail,
                                   **({"relative_banding": True} if original_detail else {}),
                                   **dual_options)

    fidelity = await compare()
    # The exact native480/native720 quality-first routes have unfiltered
    # lossless 4s stages. Measure the scaled decoded original as a second strict
    # target. Never let it waive the existing common-filter fidelity gate.
    if fidelity["status"] != "full_sample_passed" or not require_original:
        return fidelity
    original = await compare(original_detail=True)
    return dict(fidelity, filtered_status=fidelity["status"], original_detail=original,
                status=original["status"])


def _preview_output_qualified(profile, shape, codec):
    """A measured byte/time comparison needs the expected encoded output."""
    return (
        shape is not None and _profile_stream_consistent(profile)
        and _shape(profile) == shape
        and profile.get("vcodec") == codec and profile.get("pix_fmt") == "yuv420p10le"
        and (shape != (406, 720) or portrait_aspect_verified(profile))
    )


def _source_identity(path):
    """Cheap local identity witness; a direct source is read by several processes."""
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


async def run_av1_adaptive_preview(source, work_dir, *, runner=None, probe_profile=None, on_status=None,
                                   full=False, reference_crf=26, quality_first=False, grain_trial=False):
    """Test three 4s local samples; reject early, never activate a codec.

    The default fixed x265 CRF26 reference remains unchanged. CRF28 is an
    explicit alternate measured reference, not live settings; the narrowly
    scoped native H.264 trial requires quality-first mode.
    Quality-first is a separate full report: speed is a measured tradeoff,
    while file and video-packet size, local fidelity, deadlines and memory
    safety remain mandatory.
    """
    quality_first = quality_first is True
    grain_trial = grain_trial is True
    if quality_first:
        full = True
    from bot.utils.media_timing import visual_track_seek_window
    from bot.utils.av1_probe_admission import prepare_av1_optional_probe
    from bot.utils.sample_utils import get_media_tool_semaphore

    if runner is None:
        from bot.utils.sample_utils import run_subprocess_exec
        runner = run_subprocess_exec
    if probe_profile is None:
        from bot.utils.media_profile import probe_media_profile
        probe_profile = probe_media_profile
    started = time.monotonic()
    findings = []
    discarded_quality_retry = None
    recipe = None
    packet_ordered = False
    budget = _preview_budget_seconds({}, full=bool(full), quality_first=quality_first)
    path = None
    identity = None

    async def source_unchanged():
        if path is None or identity is None:
            return True
        try:
            return await file_io(_source_identity, path) == identity
        except OSError:
            return False

    def source_changed_result():
        # Earlier rows may no longer refer to the same source that was
        # profiled. Do not present even a rejection as reliable evidence.
        findings.clear()
        return result("inconclusive", "source_changed")

    def result(status, reason):
        report = {"status": status, "reason": reason, "recipe": recipe,
                  "findings": findings, "probe_wall_seconds": time.monotonic() - started,
                  "packet_ordered": packet_ordered, "full": bool(full), "quality_first": quality_first,
                  "packet_size_required": quality_first, "budget_seconds": budget}
        if discarded_quality_retry is not None and reason not in (
                "source_changed", "reference_changed", "candidate_changed", "stage_verification"):
            report["discarded_quality_retry"] = discarded_quality_retry
        return report

    def net_projection(duration):
        # The minimum observed saving cannot rise as more samples arrive;
        # elapsed probe cost cannot fall. Nonpositive net is conclusive for
        # this conservative model, even before spending more on quality.
        return (min(r["reference_encode_seconds"] - r["candidate_encode_seconds"] for r in findings)
                / _SAMPLE_SECONDS * duration - (time.monotonic() - started))

    def unprofitable(duration):
        if quality_first:
            return None  # Time is reported, not the quality-size decision gate.
        projected = net_projection(duration)
        if projected > 0:
            return None
        report = result("rejected", "probe_overhead")
        report["observed_projected_net_saving_seconds"] = projected
        return report

    if type(reference_crf) is not int or reference_crf not in (26, 28):
        return result("inconclusive", "unsupported_reference")
    if grain_trial and (not quality_first or reference_crf != 26):
        return result("inconclusive", "grain_trial_scope")

    try:
        loop = asyncio.get_running_loop()
        deadline_start = loop.time()
        async with AsyncExitStack() as admission:
            deadline = await admission.enter_async_context(asyncio.timeout_at(deadline_start + budget))
            path = await file_io(Path(source).resolve, strict=True)
            if not await file_io(path.is_file):
                return result("inconclusive", "local_file_required")
            identity = await file_io(_source_identity, path)
            await admission.enter_async_context(get_media_tool_semaphore())
            profile = await probe_profile(str(path), timeout=10, raise_on_error=True)
            recipe = preview_recipe(profile)
            if recipe is None:
                if not (full is True and isinstance(profile, dict)
                        and (profile.get("width"), profile.get("height")) in ((720, 1280), (540, 960))
                        and measured_hd_stage_source(profile)):
                    return result("inconclusive", "unmatched_source")
                video_start, duration = visual_track_seek_window(profile)
                fmt = profile.get("format")
                if (type(duration) not in (int, float) or not math.isfinite(duration) or duration < 600
                        or video_start != 0 or not isinstance(fmt, dict)
                        or str(fmt.get("start_time")) not in ("0", "0.0", "0.000000")):
                    return result("inconclusive", "unmatched_source")
                # The independently verified smaller portrait stages use
                # source-specific measured proposals, never production admission.
                fps = int(profile["fps"])
                q = 43 if fps == 25 else 44 if profile["width"] == 540 else 42
                recipe = {"fps": fps, "av1_crf": q, "reference_crf": 26, "gop": 4 * fps,
                          "prefiltered": True, "cadence_rate": None, "verified_h264_stage": True,
                          "av1_preset": 8, "av1_tune": 4, "av1_qpc": 0}
            else:
                video_start, duration = visual_track_seek_window(profile)
            # Verified stage research covered only zero-origin sources.
            fmt = profile.get("format")
            if recipe.get("verified_h264_stage") and (
                    video_start != 0 or not isinstance(fmt, dict)
                    or str(fmt.get("start_time")) not in ("0", "0.0", "0.000000")):
                if _preview_source_shape(profile)[0] == (406, 720) and recipe["fps"] == 25:
                    return result("inconclusive", "unmatched_source")
                recipe.pop("verified_h264_stage", None)
            recipe = _long_portrait_full_proposal(profile, recipe, duration, full=full)
            recipe = _long_native480_full_proposal(profile, recipe, duration, video_start, full=full)
            if quality_first:
                recipe = _quality_first_native480_proposal(profile, recipe, duration, video_start)
            if reference_crf == 28 and not (
                    _reference_28_source_qualified(profile, recipe, video_start)
                    or (quality_first and (
                        _quality_first_native720_h264_ref28_qualified(
                            profile, dict(recipe, reference_crf=28), duration, video_start)
                        or _quality_first_native720_h264_ref28_60_qualified(
                            profile, dict(recipe, reference_crf=28), duration, video_start)))):
                recipe = None
                return result("inconclusive", "reference_scope")
            recipe = dict(recipe, reference_crf=reference_crf)
            if grain_trial:
                recipe = _quality_first_native720_h264_ref26_60_grain_proposal(
                    profile, recipe, duration, video_start)
                if recipe is None:
                    return result("inconclusive", "grain_trial_scope")
            elif quality_first:
                recipe = _quality_first_native720_proposal(profile, recipe, duration, video_start)
            # A measured native720 recipe can extend the original deadline.
            # Charge the admission wait and metadata probe to that same budget.
            if loop.time() >= deadline_start + budget:
                return result("inconclusive", "preview_deadline")
            budget = _preview_budget_seconds(recipe, full=bool(full), quality_first=quality_first)
            deadline.reschedule(deadline_start + budget)
            offsets = preview_offsets(duration)
            if len(offsets) != 3:
                return result("inconclusive", "insufficient_sample_span")
            await file_io(Path(work_dir).mkdir, parents=True, exist_ok=True)
            root = await admission.enter_async_context(
                temporary_directory(dir=work_dir, prefix="av1-preview-")
            )
            if not await source_unchanged():
                return source_changed_result()
            ordered = await _order_preview_offsets(path, offsets, recipe, profile, video_start, duration, runner)
            packet_ordered = ordered != offsets
            for index, relative in enumerate(ordered, start=1):
                if on_status:
                    await on_status(f"Testing adaptive AV1 preview window {index}/3…")
                if not await source_unchanged():
                    return source_changed_result()
                async with temporary_directory(dir=root, prefix="window-") as scratch:
                    scratch = Path(scratch)
                    src = scratch / "source.mkv"
                    ref = scratch / "reference.mkv"
                    cand = scratch / "candidate.mkv"
                    direct_offset = None
                    if _direct_preview_source(profile, recipe, video_start, duration, full=full):
                        try:
                            sp, source_pts = await _sample_witness(path, runner, recipe["fps"], window_offset=relative)
                            if direct_source_shape(sp, recipe["fps"]):
                                src, direct_offset = path, relative
                        except ProbeHeadroomError:
                            raise
                        except (OSError, RuntimeError, ValueError):
                            # Failed seek evidence: use the established lossless route.
                            pass
                        if direct_offset is None and not await source_unchanged():
                            return source_changed_result()
                    expected_shape = _preview_source_shape(profile)[0]
                    if direct_offset is None:
                        verified = recipe.get("verified_h264_stage", False)
                        if verified:
                            original_hash = scratch / "source.sha256"
                            decoded_hash = scratch / "decoded.sha256"
                            await _run_bounded(
                                hd_lossless_stage_argv(path, src, original_hash, video_start + relative,
                                                       fps=recipe["fps"], cadence_rate=recipe["cadence_rate"],
                                                       dims=expected_shape),
                                runner, strict_stderr=True)
                            if not await source_unchanged():
                                return source_changed_result()
                            if not 0 < (await file_io(src.stat)).st_size <= MAX_STAGE_BYTES:
                                return result("inconclusive", "stage_verification")
                            await _run_bounded(hd_stage_decode_hash_argv(src, decoded_hash), runner,
                                               floor=320, strict_stderr=True)
                            try:
                                original_text = await file_io(read_stage_hash, original_hash)
                                decoded_text = await file_io(read_stage_hash, decoded_hash)
                                verified_pts = verify_hd_stage_hashes(original_text, decoded_text,
                                                                      fps=recipe["fps"],
                                                                      cadence_rate=recipe["cadence_rate"],
                                                                      dims=expected_shape)
                            except (OSError, ValueError):
                                if not await source_unchanged():
                                    return source_changed_result()
                                return result("inconclusive", "stage_verification")
                        else:
                            argv = _extract_argv(path, src, profile["pix_fmt"], video_start + relative,
                                                 prefiltered=recipe["prefiltered"])
                            await _run_bounded(argv, runner)
                        sp, source_pts = await _sample_witness(
                            src, runner, recipe["fps"], cadence_rate=recipe["cadence_rate"])
                        if verified:
                            if not await source_unchanged():
                                return source_changed_result()
                            if (not measured_stage_metadata(sp, "left", dims=expected_shape, codec="h264")
                                    or tuple(Fraction(p) for p in source_pts) != verified_pts):
                                return result("inconclusive", "stage_verification")
                    # Stop before allocating x265 when extraction or the decoded
                    # witness raced a source change. All earlier evidence is stale.
                    if not await source_unchanged():
                        return source_changed_result()
                    if (not _profile_stream_consistent(sp) or _shape(sp) != expected_shape
                            or (expected_shape == (406, 720) and not portrait_aspect_verified(sp))):
                        return result("inconclusive", "sample_alignment")
                    # Pin the staged input across a possible first-window fidelity retry.
                    retry_stage_identity = None
                    if (quality_first and full is True and index == 1 and direct_offset is None
                            and recipe.get("quality_first_native720_h264_ref28_60") is True):
                        retry_stage_identity = await file_io(_source_identity, src)

                    async def retry_stage_unchanged():
                        if retry_stage_identity is None:
                            return True
                        try:
                            return await file_io(_source_identity, src) == retry_stage_identity
                        except OSError:
                            return False

                    _, ref_time = await _run_bounded(_encode_argv(src, ref, recipe, av1=False, window_offset=direct_offset), runner)
                    # Do not allocate a candidate encoder if reference sampling
                    # or its admission probe raced a change to the original.
                    if not await source_unchanged():
                        return source_changed_result()
                    # Qualify the reference before spending memory on AV1.
                    # Its scratch file is reused for the bounded first-window
                    # retry only while its local identity remains unchanged.
                    ref_identity = await file_io(_source_identity, ref)
                    ref_size = ref_identity[2]
                    if ref_size <= 0:
                        return result("inconclusive", "empty_sample")
                    rp, ref_pts = await _sample_witness(ref, runner, recipe["fps"], cadence_rate=recipe["cadence_rate"])

                    async def reference_unchanged():
                        try:
                            return await file_io(_source_identity, ref) == ref_identity
                        except OSError:
                            return False

                    if not await source_unchanged():
                        return source_changed_result()
                    if not await reference_unchanged():
                        return result("inconclusive", "reference_changed")
                    if (source_pts != ref_pts
                            or not _preview_output_qualified(rp, expected_shape, "hevc")):
                        return result("inconclusive", "sample_alignment")
                    if recipe.get("verified_h264_stage") and not measured_stage_metadata(
                            rp, "left", dims=expected_shape, codec="hevc"):
                        return result("inconclusive", "stage_verification")
                    size_retry = None
                    while True:
                        if not await retry_stage_unchanged():
                            return result("inconclusive", "stage_verification")
                        av1_cmd, floor = await prepare_av1_optional_probe(_encode_argv(src, cand, recipe, av1=True, window_offset=direct_offset))
                        if not await source_unchanged():
                            return source_changed_result()
                        if not await reference_unchanged():
                            return result("inconclusive", "reference_changed")
                        # Measured opt-in H2/TF0 samples take 33–42s at P3
                        # and about 75s at P2. Keep the default 30s limit and
                        # each slower trial bounded by its own full deadline.
                        candidate_options = {}
                        if quality_first and recipe.get("quality_first_native720_h264_ref28_60_size_retry") is True:
                            candidate_options["timeout"] = _NATIVE720_H264_REF28_60_SIZE_RETRY_TIMEOUT_SECONDS
                        elif quality_first and recipe.get("quality_first_native720_h264_ref26_60") is True:
                            candidate_options["timeout"] = _NATIVE720_H264_REF26_60_SAMPLE_TIMEOUT_SECONDS
                        elif quality_first and recipe.get("quality_first_native720_h264_ref28_60") is True:
                            candidate_options["timeout"] = _NATIVE720_H264_REF28_60_SAMPLE_TIMEOUT_SECONDS
                        elif quality_first and recipe.get("quality_first_native720_h264_ref26") is True:
                            candidate_options["timeout"] = _NATIVE720_H264_REF26_SAMPLE_TIMEOUT_SECONDS
                        elif quality_first and recipe.get("quality_first_native720_h264_ref28") is True:
                            candidate_options["timeout"] = _NATIVE720_H264_REF28_SAMPLE_TIMEOUT_SECONDS
                        _, cand_time = await _run_bounded(av1_cmd, runner,
                                                          floor=max(512, (floor or 0) // _MIB),
                                                          **candidate_options)
                        # Bind size, cadence and any later metrics to this exact
                        # disposable encode. Same-size replacement can otherwise
                        # preserve the apparent size while invalidating fidelity.
                        cand_identity = await file_io(_source_identity, cand)
                        cand_size = cand_identity[2]
                        if cand_size <= 0:
                            return result("inconclusive", "empty_sample")

                        def changed_sample():
                            # One filesystem worker for both identities.
                            for sample, witness, reason in (
                                    (ref, ref_identity, "reference_changed"),
                                    (cand, cand_identity, "candidate_changed")):
                                try:
                                    if _source_identity(sample) == witness:
                                        continue
                                except OSError:
                                    pass
                                return reason
                            return None

                        try:
                            cp, cand_pts = await _sample_witness(
                                cand, runner, recipe["fps"], cadence_rate=recipe["cadence_rate"])
                        except (OSError, RuntimeError, TypeError, ValueError):
                            if not await source_unchanged():
                                return source_changed_result()
                            if changed := await file_io(changed_sample):
                                return result("inconclusive", changed)
                            raise
                        if not await source_unchanged():
                            return source_changed_result()
                        if changed := await file_io(changed_sample):
                            return result("inconclusive", changed)
                        if (source_pts != cand_pts
                                or not _preview_output_qualified(cp, expected_shape, "av1")):
                            return result("inconclusive", "sample_alignment")
                        if recipe.get("verified_h264_stage") and not measured_stage_metadata(
                                cp, None, dims=expected_shape, codec="av1"):
                            return result("inconclusive", "stage_verification")
                        if quality_first and not quality_first_display_color_qualified(
                                profile, sp, rp, cp):
                            return result("inconclusive", "display_color_unverified")
                        # First-window size loss is the only retry point. Never
                        # combine fidelity rows from different recipes or exclude
                        # the discarded encode from the elapsed probe cost.
                        quality_retry = (_quality_first_native480_retry_crf(recipe, expected_shape)
                                         if quality_first and full is True and index == 1
                                         and size_retry is None and not findings and direct_offset is None
                                         and cand_size > ref_size else None)
                        if quality_retry is not None:
                            size_retry = {"crf": recipe["av1_crf"], "replacement_crf": quality_retry,
                                          "candidate_bytes": cand_size, "candidate_encode_seconds": cand_time}
                            await file_io(cand.unlink)
                            if not await source_unchanged():
                                return source_changed_result()
                            recipe = dict(recipe, av1_crf=quality_retry)
                            continue
                        # Exact Q28 60fps texture evidence: P4/Q41 can be
                        # oversized despite good quality. Try the measured P3
                        # recipe once on that same staged first window only.
                        # Keep the original start time, and never mix recipes.
                        if (quality_first and full is True and index == 1
                                and size_retry is None and not findings and direct_offset is None
                                and recipe.get("quality_first_native720_h264_ref28_60") is True
                                and not recipe.get("quality_first_native720_h264_ref28_60_size_retry")
                                and recipe.get("av1_preset") == 4 and recipe.get("av1_crf") == 41
                                and recipe.get("reference_crf") == 28 and cand_size > ref_size):
                            size_retry = {"crf": recipe["av1_crf"], "preset": recipe["av1_preset"],
                                          "replacement_crf": 40.5, "replacement_preset": 3,
                                          "candidate_bytes": cand_size, "candidate_encode_seconds": cand_time}
                            await file_io(cand.unlink)
                            if not await source_unchanged():
                                return source_changed_result()
                            if not await reference_unchanged():
                                return result("inconclusive", "reference_changed")
                            recipe = dict(recipe, av1_crf=40.5, av1_preset=3,
                                          quality_first_native720_h264_ref28_60_size_retry=True)
                            budget = _preview_budget_seconds(recipe, full=full, quality_first=quality_first)
                            deadline.reschedule(deadline_start + budget)
                            continue
                        # Preserve the separately measured existing portrait rule.
                        if (index == 1 and size_retry is None and full is True
                                and expected_shape == (406, 720)
                                and recipe.get("verified_h264_stage") is True
                                and recipe.get("fps") == 30 and recipe.get("cadence_rate") is None
                                and recipe.get("av1_preset") == 8 and recipe.get("av1_crf") == 38.25
                                and recipe.get("av1_tune") == 4 and recipe.get("av1_qpc") == 0
                                and duration >= 600 and cand_size > ref_size and cand_time < ref_time):
                            size_retry = {"crf": 38.25, "candidate_bytes": cand_size,
                                          "candidate_encode_seconds": cand_time}
                            await file_io(cand.unlink)
                            if not await source_unchanged():
                                return source_changed_result()
                            recipe = dict(recipe, av1_crf=41)
                            continue
                        row = {"offset": relative, "reference_bytes": ref_size, "candidate_bytes": cand_size,
                               "reference_encode_seconds": ref_time, "candidate_encode_seconds": cand_time,
                               "direct_source": direct_offset is not None}
                        if size_retry is not None:
                            row["size_retry"] = size_retry
                        findings.append(row)
                        if cand_size > ref_size:
                            return result("rejected", "sample_size")
                        if not quality_first and cand_time >= ref_time:
                            return result("rejected", "sample_speed")
                        if rejected := unprofitable(duration):
                            return rejected
                        try:
                            verdict = await run_shared_psnr_scout(
                                src, ref, cand, work_dir=scratch, source_profile=sp,
                                reference_profile=rp, candidate_profile=cp, fps=recipe["fps"],
                                source_pts=source_pts, reference_pts=ref_pts, candidate_pts=cand_pts, runner=runner,
                                prefiltered=recipe["prefiltered"], cadence_rate=recipe["cadence_rate"],
                                source_window_offset=direct_offset,
                                **({"verified_h264_stage": True} if recipe.get("verified_h264_stage") else {}),
                            )
                        except (OSError, RuntimeError, TimeoutError, TypeError, ValueError):
                            if not await source_unchanged():
                                return source_changed_result()
                            if changed := await file_io(changed_sample):
                                findings.pop()
                                return result("inconclusive", changed)
                            raise
                        if not await source_unchanged():
                            return source_changed_result()
                        if changed := await file_io(changed_sample):
                            findings.pop()
                            return result("inconclusive", changed)
                        row["scout"] = verdict
                        if verdict["status"] == "rejected":
                            return result("rejected", "local_psnr")
                        if verdict["status"] != "full_evidence_required":
                            return result("inconclusive", "preview_unavailable")
                        if rejected := unprofitable(duration):
                            return rejected
                        if full:
                            if on_status:
                                await on_status(f"Evaluating full fidelity window {index}/3…")
                            if not await source_unchanged():
                                return source_changed_result()
                            if changed := await file_io(changed_sample):
                                findings.pop()
                                return result("inconclusive", changed)
                            try:
                                full_result = await _full_quality_window(
                                    src, ref, cand, scratch, recipe, runner, window_offset=direct_offset)
                            except (OSError, RuntimeError, TimeoutError, TypeError, ValueError) as exc:
                                if not await source_unchanged():
                                    return source_changed_result()
                                if changed := await file_io(changed_sample):
                                    findings.pop()
                                    return result("inconclusive", changed)
                                if isinstance(exc, ProbeHeadroomError):
                                    raise
                                return result("inconclusive", "full_quality_unavailable")
                            if not await source_unchanged():
                                return source_changed_result()
                            if changed := await file_io(changed_sample):
                                findings.pop()
                                return result("inconclusive", changed)
                            if not await retry_stage_unchanged():
                                findings.pop()
                                return result("inconclusive", "stage_verification")
                            row["full_quality"] = full_result
                            if full_result["status"] != "full_sample_passed":
                                original = full_result.get("original_detail", {})
                                # Controlled first-window filtered-quality retry. Never retry
                                # unavailable/malformed evidence, original detail/banding,
                                # a later window, or a recipe that already used a size retry.
                                negative = full_result.get("negative_second_windows")
                                secondary = full_result.get("secondary_vmaf")
                                hits = [full_result.get("weak_frames")]
                                if isinstance(negative, dict):
                                    hits.extend(negative.values())
                                if isinstance(secondary, dict):
                                    hits.append(secondary.get("weak_frames"))
                                measurable_loss = (
                                    full_result.get("status") == "rejected"
                                    and "original_detail" not in full_result
                                    and any(type(hit) is int and hit > 0 for hit in hits)
                                )
                                if (measurable_loss and quality_first and full is True and index == 1
                                        and len(findings) == 1 and size_retry is None
                                        and discarded_quality_retry is None and direct_offset is None
                                        and retry_stage_identity is not None
                                        and recipe.get("quality_first_native720_h264_ref28_60") is True
                                        and recipe.get("av1_preset") == 4 and recipe.get("av1_crf") == 41
                                        and recipe.get("reference_crf") == 28):
                                    if not await retry_stage_unchanged():
                                        findings.pop()
                                        return result("inconclusive", "stage_verification")
                                    if not await source_unchanged():
                                        return source_changed_result()
                                    if changed := await file_io(changed_sample):
                                        findings.pop()
                                        return result("inconclusive", changed)
                                    discarded_quality_retry = {
                                        "offset": relative, "reference_bytes": ref_size,
                                        "candidate_bytes": cand_size, "candidate_encode_seconds": cand_time,
                                        "preset": 4, "crf": 41, "replacement_preset": 2,
                                        "replacement_crf": 34.75, "filtered_quality": full_result,
                                    }
                                    findings.pop()
                                    await file_io(cand.unlink)
                                    if not await source_unchanged():
                                        return source_changed_result()
                                    if not await reference_unchanged():
                                        return result("inconclusive", "reference_changed")
                                    if not await retry_stage_unchanged():
                                        return result("inconclusive", "stage_verification")
                                    recipe = dict(recipe, av1_crf=34.75, av1_preset=2,
                                                  quality_first_native720_h264_ref28_60_quality_retry=True)
                                    budget = _preview_budget_seconds(recipe, full=full, quality_first=quality_first)
                                    deadline.reschedule(deadline_start + budget)
                                    continue
                                if (original.get("five_metric_status") == "full_sample_passed"
                                        and any((original.get(gate) or {}).get("status") == "rejected"
                                                for gate in ("banding", "relative_banding"))):
                                    return result("rejected", "local_original_banding")
                                return result("rejected", "local_original_detail"
                                              if original.get("status") == "rejected" else "local_full_quality")
                            if rejected := unprofitable(duration):
                                return rejected
                        if quality_first:
                            # The file-size and full-fidelity gates already passed.
                            # Check video payload independently: short MKV samples
                            # can appear smaller solely because of mux overhead.
                            async def changed_packet_evidence():
                                if not await source_unchanged():
                                    return "source_changed"
                                if changed := await file_io(changed_sample):
                                    return changed
                                if not await retry_stage_unchanged():
                                    return "stage_verification"
                                return None

                            packet_sizes = []
                            for media_path, file_size in ((ref, ref_size), (cand, cand_size)):
                                try:
                                    packet_sizes.append(await _sample_video_packet_bytes(
                                        media_path, runner, recipe["fps"], cadence_rate=recipe["cadence_rate"],
                                        file_bytes=file_size))
                                except (OSError, RuntimeError, TimeoutError, TypeError, ValueError) as exc:
                                    if changed := await changed_packet_evidence():
                                        if changed == "source_changed":
                                            return source_changed_result()
                                        findings.pop()
                                        return result("inconclusive", changed)
                                    if isinstance(exc, ProbeHeadroomError):
                                        raise
                                    return result("inconclusive", "sample_packet_unavailable")
                                if changed := await changed_packet_evidence():
                                    if changed == "source_changed":
                                        return source_changed_result()
                                    findings.pop()
                                    return result("inconclusive", changed)
                            row["reference_packet_bytes"], row["candidate_packet_bytes"] = packet_sizes
                            if packet_sizes[1] > packet_sizes[0]:
                                return result("rejected", "sample_packet_size")
                        break
        # Positive sampled results cannot establish full-video fidelity. Also charge
        # all disposable probe time, including extraction, metadata and scout.
        conservative = net_projection(duration)
        if quality_first:
            # Distinct report status must never be mistaken for speed-qualified
            # evidence by a caller. All three fidelity, file and payload gates passed.
            report = result("quality_size_sample_evidence", "quality_size_sample_only")
        else:
            report = result(("full_sample_evidence" if full else "full_evidence_required")
                            if conservative > 0 else "rejected",
                            ("sample_only" if full else "not_admitted")
                            if conservative > 0 else "probe_overhead")
        report["observed_projected_net_saving_seconds"] = conservative
        return report
    except ProbeHeadroomError:
        if not await source_unchanged():
            return source_changed_result()
        return result("inconclusive", "memory_headroom")
    except TimeoutError:
        # A timeout may interrupt the next source identity check. Discard
        # accumulated evidence if the source changed before cancellation.
        if not await source_unchanged():
            return source_changed_result()
        return result("inconclusive", "preview_deadline")
    except (OSError, RuntimeError, TypeError, ValueError):
        if not await source_unchanged():
            return source_changed_result()
        return result("inconclusive", "preview_unavailable")


def format_av1_adaptive_preview(report):
    """Fixed, report-only Telegram HTML, without source paths or raw errors."""
    statuses = {
        "rejected": "Candidate rejected",
        "inconclusive": "Preview inconclusive",
        "full_evidence_required": "More fidelity evidence required",
        "full_sample_evidence": "Sample fidelity passed; not admitted",
        "quality_size_sample_evidence": "Sample quality and size passed; not admitted",
    }
    reasons = {
        "local_file_required": "A local video is required.",
        "unmatched_source": "The source is outside the measured preview family.",
        "unsupported_reference": "Choose fixed x265 reference CRF26 or CRF28.",
        "grain_trial_scope": "The explicit grain trial requires x265 CRF26, quality-first mode and exact native H.264 BT.709 720p60.",
        "reference_scope": "CRF28 reference is measured for exact native HEVC8 480p24 or 720p30 sources and the opt-in native H.264 BT.709 720p30/60 quality-first trial; use CRF26 elsewhere.",
        "insufficient_sample_span": "The picture is too short for three distinct samples.",
        "sample_alignment": "Sample timestamps could not be matched.",
        "display_color_unverified": "Known display-color declarations were not preserved or the outputs differ; quality evidence withheld.",
        "stage_verification": "Lossless stage pixels, timestamps or metadata could not be verified.",
        "source_changed": "The local source changed during preview; measurements discarded.",
        "reference_changed": "The temporary reference changed; affected window evidence discarded.",
        "candidate_changed": "The temporary candidate changed; affected window evidence discarded.",
        "empty_sample": "A disposable sample was empty.",
        "sample_size": "At least one AV1 sample was larger than the reference.",
        "sample_speed": "At least one AV1 sample was slower than the reference.",
        "sample_packet_size": "At least one AV1 sample had more video packet bytes despite passing the file-size gate.",
        "sample_packet_unavailable": "Complete video packet-size evidence was unavailable; compression is unverified.",
        "local_psnr": "At least one local PSNR window lost fidelity.",
        "local_full_quality": "Full sampled fidelity detected a local metric or paired frame loss.",
        "local_original_detail": "Scaled original-source fidelity detected a local metric or paired frame loss.",
        "local_original_banding": "Scaled original-source banding increased against the x265 reference (full-reference or raw CAMBI).",
        "full_quality_unavailable": "Full sampled metrics were unavailable, incomplete or exceeded a resource limit.",
        "sample_only": "All tested sample windows passed the full metric gate. The full video remains unverified.",
        "quality_size_sample_only": "All tested windows passed the full quality and size gates. The full video remains unverified.",
        "probe_overhead": "The projected speed advantage does not repay the probe cost.",
        "not_admitted": "The quick scout did not reject; full aligned quality evidence is still required.",
        "memory_headroom": "Memory headroom was insufficient or unknown; optional preview stopped safely.",
        "preview_unavailable": "Sample verification prevented a reliable result.",
        "preview_deadline": "Preview time budget expired, including time waiting for the media tool.",
    }
    lines = [
        "<b>AV1 adaptive preview</b>",
        f"<b>{statuses.get(report.get('status'), 'Preview inconclusive')}</b>",
        reasons.get(report.get("reason"), "No verified decision."),
    ]
    if report.get("quality_first"):
        lines.append("Quality-first: speed and probe cost are reported, not pass conditions. Resource limits still apply.")
        if report.get("packet_size_required") is True:
            lines.append("Compression requires both file size and video packet bytes to be no larger in each tested window.")
        lines.append("Known display-color declarations must survive staging and both encodes; unknown source tags remain unverified.")
        if (report.get("recipe") or {}).get("quality_first_native480") is True:
            lines.append("Native 480p trial requires both filtered and original-scale fidelity, plus original-scale full-reference banding; only completed metrics are shown.")
        elif (report.get("recipe") or {}).get("quality_first_native720") is True:
            lines.append("Native 720p BT.709 trial requires both filtered and original-scale fidelity, plus original-scale full-reference banding; only completed metrics are shown.")
        else:
            lines.append("Both encoders are measured against the same filtered input; this is not unfiltered-source fidelity.")
    recipe = report.get("recipe")
    if recipe:
        trial = f"SVT P{int(recipe.get('av1_preset', 9))} CRF{float(recipe['av1_crf']):g}"
        if recipe.get("av1_qpc") is not None:
            trial += f", Tune {int(recipe['av1_tune'])}, QPC {int(recipe['av1_qpc'])}"
        if _native720_h264_quality_trial(recipe):
            trial += ", hierarchy 2, temporal-filter strength 0"
            if _native720_h264_ref26_60_grain_trial(recipe):
                trial += ", film grain 4, denoise off"
                lines.append("Explicit experimental grain trial; other source types can fail the same quality and size gates.")
            lines.append("This H.264 quality-first trial requires both pinned VMAF models in each fidelity domain.")
        ref = recipe.get("reference_crf", 26)
        if ref == 28:
            lines.append(f"Fixed reference: x265 CRF28 / LA12 / filter threads 1; trial: {trial}, GOP {int(recipe['gop'])}.")
        else:
            lines.append(f"Fixed reference: x265 CRF26; trial: {trial}, GOP {int(recipe['gop'])}.")
        if recipe.get("verified_h264_stage"):
            lines.append("A verified lossless H.264 stage is shared only after complete SHA-256 and timestamp matching.")
        elif recipe.get("prefiltered"):
            lines.append("A single lossless prefiltered 720-pixel-high source is shared by both encoders.")
        if recipe.get("cadence_rate"):
            num, den = recipe["cadence_rate"]
            lines.append(f"Exact sample cadence: {int(num)}/{int(den)} fps.")
    if report.get("packet_ordered"):
        lines.append("Packet-size variation was used only to prioritize sample order.")
    if any(row.get("direct_source") for row in report.get("findings", ())):
        lines.append("Verified native source windows were sought directly without lossless staging.")
    quality_retry = report.get("discarded_quality_retry")
    if quality_retry:
        lines.append(
            f"Window {int(quality_retry['offset'])}s: P4 CRF41 failed filtered fidelity; "
            "one P2 CRF34.75 quality retry was attempted; elapsed time is charged to the preview. "
            "Discarded candidate is not included in accepted sample totals."
        )
    for row in report.get("findings", ()):
        ref = int(row["reference_bytes"])
        cand = int(row["candidate_bytes"])
        retry = row.get("size_retry")
        if retry and ref > 0:
            failed_bytes = int(retry["candidate_bytes"])
            if "replacement_preset" in retry:
                lines.append(
                    f"Window {int(row['offset'])}s: P{int(retry['preset'])} CRF{float(retry['crf']):g} "
                    f"exceeded reference by {failed_bytes - ref:+,} B ({failed_bytes:,} B); "
                    f"one P{int(retry['replacement_preset'])} CRF{float(retry['replacement_crf']):g} "
                    "retry was tested and charged to the preview."
                )
            else:
                lines.append(
                    f"Window {int(row['offset'])}s: CRF{float(retry['crf']):g} exceeded reference by "
                    f"{failed_bytes - ref:+,} B ({failed_bytes:,} B); "
                    + (f"one higher-CRF {float(retry['replacement_crf']):g} retry was tested and charged to the preview."
                       if "replacement_crf" in retry else "one higher-CRF retry was tested and charged to the preview.")
                )
        if ref > 0:
            delta = (cand / ref - 1) * 100
            lines.append(
                f"Window {int(row['offset'])}s: size {ref:,} → {cand:,} B "
                f"({cand - ref:+,} B; {delta:+.2f}%), "
                f"encode {float(row['reference_encode_seconds']):.2f}s → {float(row['candidate_encode_seconds']):.2f}s."
            )
        ref_packet = row.get("reference_packet_bytes")
        cand_packet = row.get("candidate_packet_bytes")
        if (type(ref_packet) is int and type(cand_packet) is int
                and 0 < ref_packet <= ref and 0 < cand_packet <= cand):
            lines.append(f"Window {int(row['offset'])}s video packet bytes: "
                         f"{ref_packet:,} → {cand_packet:,} B ({(cand_packet / ref_packet - 1) * 100:+.2f}%).")
        # If the paired scout rejected early, or this was quick-only, the
        # independent full VMAF metrics are absent. Report only the actual
        # finite shared-scout deltas; never imply full fidelity was tested.
        scout = row.get("scout")
        if isinstance(scout, dict) and not row.get("full_quality"):
            worst_psnr = scout.get("worst_second_psnr_delta")
            if isinstance(worst_psnr, dict):
                values = [worst_psnr.get(key) for key in ("psnr_y", "psnr_u", "psnr_v")]
                if all(type(value) in (int, float) and math.isfinite(value) for value in values):
                    lines.append(
                        f"Window {int(row['offset'])}s shared scout worst PSNR Δ Y/Cb/Cr: "
                        f"{values[0]:+.3f}/{values[1]:+.3f}/{values[2]:+.3f} dB (not full fidelity)."
                    )
    if report.get("quality_first") and report.get("findings"):
        rows = report["findings"]
        ref_total = sum(int(row["reference_bytes"]) for row in rows)
        cand_total = sum(int(row["candidate_bytes"]) for row in rows)
        if ref_total > 0:
            count = len(rows)
            lines.append(f"Measured sample totals ({count} window{'s' if count != 1 else ''}, not full video): "
                         f"{ref_total:,} → {cand_total:,} B ({(cand_total / ref_total - 1) * 100:+.2f}%).")
        # Byte totals may include a window encoded before the deadline but not
        # fully quality-tested, or one that was explicitly rejected. State the
        # coverage separately; positive total compression never implies a pass.
        if len(rows) <= 3:
            requires_original = bool(recipe and (recipe.get("quality_first_native480") is True
                                                 or recipe.get("quality_first_native720") is True))
            passed = rejected = 0
            for row in rows:
                fidelity = row.get("full_quality")
                if not isinstance(fidelity, dict):
                    continue
                if fidelity.get("status") == "rejected":
                    rejected += 1
                elif fidelity.get("status") == "full_sample_passed":
                    original = fidelity.get("original_detail")
                    if not requires_original or (isinstance(original, dict)
                                                 and original.get("status") == "full_sample_passed"):
                        passed += 1
            lines.append(f"Full quality coverage: {passed}/3 passed; {rejected} rejected; "
                         f"{3 - passed - rejected} not completed.")
            if report.get("packet_size_required") is True:
                packet_passed = packet_rejected = 0
                for row in rows:
                    rp, cp = row.get("reference_packet_bytes"), row.get("candidate_packet_bytes")
                    if (type(rp) is int and type(cp) is int
                            and 0 < rp <= row["reference_bytes"] and 0 < cp <= row["candidate_bytes"]):
                        if cp <= rp:
                            packet_passed += 1
                        else:
                            packet_rejected += 1
                lines.append(f"Video packet coverage: {packet_passed}/3 passed; {packet_rejected} rejected; "
                             f"{3 - packet_passed - packet_rejected} not completed.")
    if type(report.get("budget_seconds")) in (int, float):
        lines.append(f"Preview deadline: {float(report['budget_seconds']):g}s, including source profiling and media-tool wait.")
    lines.append(f"Total preview wall time: {float(report.get('probe_wall_seconds', 0)):.1f}s.")
    def append_tail_examples(label, fidelity):
        examples = fidelity.get("weak_frame_examples")
        if isinstance(examples, list) and 0 < len(examples) <= 3 and all(
            isinstance(item, dict) and type(item.get("frame")) is int and 0 <= item["frame"] < 240
            and type(item.get("delta")) in (int, float) and math.isfinite(item["delta"])
            and item["delta"] < -2.0 for item in examples
        ):
            lines.append(f"{label} weakest local decoded frames (0-based): " + ", ".join(
                f"#{item['frame']} ({item['delta']:+.2f} VMAF)" for item in examples
            ) + ".")
        indices = fidelity.get("negative_window_indices")
        if isinstance(indices, dict):
            metric_labels = {"vmaf": "VMAF", "vmaf_v1": "VMAF-v1", "float_ssim": "SSIM", "psnr_y": "Y",
                             "psnr_cb": "Cb", "psnr_cr": "Cr"}
            parts = []
            for key, name in metric_labels.items():
                values = indices.get(key)
                if (isinstance(values, list) and 0 < len(values) <= 4
                        and all(type(i) is int and 0 <= i < 4 for i in values)):
                    parts.append(name + " " + ",".join(str(i) for i in values))
            if parts:
                lines.append(f"{label} negative local 1s blocks (0-based): " + "; ".join(parts) + ".")

    def append_secondary_vmaf(label, fidelity):
        secondary = fidelity.get("secondary_vmaf")
        means = fidelity.get("mean_delta")
        worsts = fidelity.get("worst_second_delta")
        mean = means.get("vmaf_v1") if isinstance(means, dict) else None
        worst = worsts.get("vmaf_v1") if isinstance(worsts, dict) else None
        if (isinstance(secondary, dict) and type(secondary.get("weak_frames")) is int
                and all(type(v) in (int, float) and math.isfinite(v) for v in (mean, worst))):
            lines.append(f"{label} VMAF-v1: {secondary['weak_frames']} weak; "
                         f"mean Δ {mean:+.2f}, worst local Δ {worst:+.2f}.")
            append_tail_examples(label + " VMAF-v1", {"weak_frame_examples": secondary.get("weak_frame_examples")})

    if report.get("full"):
        for row in report.get("findings", ()):
            fidelity = row.get("full_quality")
            if fidelity:
                lines.append(f"Window {int(row['offset'])}s full fidelity: {int(fidelity['weak_frames'])} weak VMAF frames.")
                if report.get("quality_first"):
                    mean = fidelity.get("mean_delta")
                    negative = fidelity.get("negative_second_windows")
                    keys = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr")
                    if isinstance(mean, dict) and all(type(mean.get(k)) in (int, float)
                                                      and math.isfinite(mean[k]) for k in keys):
                        lines.append(f"Mean sampled Δ: VMAF {mean['vmaf']:+.2f}, SSIM {mean['float_ssim']:+.6f}, "
                                     f"PSNR Y/Cb/Cr {mean['psnr_y']:+.2f}/{mean['psnr_cb']:+.2f}/{mean['psnr_cr']:+.2f} dB.")
                    if isinstance(negative, dict) and all(type(negative.get(k)) is int and 0 <= negative[k] <= 4
                                                           for k in keys):
                        lines.append("Negative 1s windows VMAF/SSIM/Y/Cb/Cr: "
                                     + "/".join(str(negative[k]) for k in keys) + ".")
                worst = fidelity.get("worst_second_delta")
                if worst:
                    lines.append(
                        f"Worst local Δ: VMAF {worst['vmaf']:+.2f}, SSIM {worst['float_ssim']:+.6f}, "
                        f"PSNR Y/Cb/Cr {worst['psnr_y']:+.2f}/{worst['psnr_cb']:+.2f}/{worst['psnr_cr']:+.2f} dB."
                    )
                if report.get("quality_first"):
                    append_tail_examples("Filtered", fidelity)
                    append_secondary_vmaf("Filtered", fidelity)
                original = fidelity.get("original_detail")
                if isinstance(original, dict):
                    ow = original.get("worst_second_delta")
                    if isinstance(ow, dict):
                        lines.append(
                            f"Original-scale: {int(original['weak_frames'])} weak; worst Δ VMAF "
                            f"{ow['vmaf']:+.2f}, SSIM {ow['float_ssim']:+.6f}, "
                            f"Y/Cb/Cr {ow['psnr_y']:+.2f}/{ow['psnr_cb']:+.2f}/{ow['psnr_cr']:+.2f} dB."
                        )
                    banding = original.get("banding")
                    if isinstance(banding, dict):
                        mean = banding.get("mean_delta")
                        worst = banding.get("worst_second_delta")
                        if all(type(v) in (float, int) and math.isfinite(v) for v in (mean, worst)):
                            lines.append(f"Original-scale full-reference CAMBI Δ mean {mean:+.6f}, "
                                         f"worst local {worst:+.6f} (lower is better).")
                    relative = original.get("relative_banding")
                    if isinstance(relative, dict):
                        raw_mean = relative.get("mean_delta")
                        raw_peak = relative.get("peak_delta")
                        if all(type(v) in (float, int) and math.isfinite(v) for v in (raw_mean, raw_peak)):
                            lines.append(f"Original-scale raw CAMBI Δ mean {raw_mean:+.6f}, "
                                         f"peak {raw_peak:+.6f} (lower is better).")
                    if report.get("quality_first"):
                        append_tail_examples("Original-scale", original)
                        append_secondary_vmaf("Original-scale", original)
    if report.get("observed_projected_net_saving_seconds") is not None:
        lines.append(f"Observed projected net saving: {float(report['observed_projected_net_saving_seconds']):.1f}s (not guaranteed).")
    lines.append("<i>Report only. The active encoder and preset were not changed.</i>")
    return "\n".join(lines)


