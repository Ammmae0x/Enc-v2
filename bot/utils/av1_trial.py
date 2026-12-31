"""Opt-in, source-scoped trial for the measured AV1 VMAF profile."""
from __future__ import annotations

import re
import shlex

from bot.utils.av1_admission import (
    _trial_average_rate_outside_range,
    _trial_cadence_source_scope,
    _trial_nominal_rate_exceeds_30,
    _trial_raw_source_rejection,
    _trial_source_has_unmeasured_field_order,
    measured_scaled_av1_floor,
    single_av1_video_output,
)

TRIAL_NAME = "av1_railway720_vmaf_trial"
TRIAL_LOW_WORKERS_NAME = "av1_railway720_vmaf_workers1"
TRIAL_CADENCE_NAME = "av1_railway720_vmaf_cadence"
TRIAL_FLOOR = 576 * 1024**2
TRIAL_TEMPLATE = """ffmpeg -threads:v 2 -i "{}" -vf "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos" -filter_threads 2 -c:v libsvtav1 -preset 8 -crf 43 -pix_fmt yuv420p10le -threads 2 -svtav1-params lp=1:lookahead=8:hierarchical-levels=4:tune=5 -map 0:V:0 -map 0:a? -map 0:s? -c:a libopus -b:a 64k -vbr on -ac 2 -c:s copy "{}" -y"""
TRIAL_LOW_WORKERS_TEMPLATE = TRIAL_TEMPLATE.replace("-threads:v 2", "-threads:v 1", 1).replace(
    "-filter_threads 2", "-filter_threads 1", 1
)
TRIAL_CADENCE_TEMPLATE = TRIAL_LOW_WORKERS_TEMPLATE.replace(
    '"{}" -y', '-fps_mode:v:0 passthrough -enc_time_base:v:0 demux "{}" -y', 1
)
_REFERENCE_PARAMS = "pools=2:frame-threads=1:rc-lookahead=15:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0"


def is_trial_template(name, template):
    """Do not reinterpret an owner's custom override with the same name."""
    if not isinstance(template, str):
        return False
    return (name, template.strip()) in (
        (TRIAL_NAME, TRIAL_TEMPLATE),
        (TRIAL_LOW_WORKERS_NAME, TRIAL_LOW_WORKERS_TEMPLATE),
        (TRIAL_CADENCE_NAME, TRIAL_CADENCE_TEMPLATE),
    )


def source_qualifies(profile, template=TRIAL_TEMPLATE):
    """Use the exact foreground admission recognizer, not source dimensions alone."""
    return measured_scaled_av1_floor(shlex.split(template), profile) == TRIAL_FLOOR


def trial_source_geometry_class(profile):
    """Coarse fixed geometry labels for a rejected source, never raw dimensions."""
    if not isinstance(profile, dict):
        return "unknown"
    width, height = profile.get("width"), profile.get("height")
    if (type(width) is not int or type(height) is not int
            or not 0 < min(width, height) <= max(width, height) <= 16384):
        return "unknown"
    if width < height:
        return "portrait_hd" if height <= 1920 else "portrait_large"
    if width == height:
        return "square"
    if height <= 720:
        return "landscape_720_or_less"
    if height <= 1080:
        return "landscape_hd_wide" if width * 9 > height * 16 else "landscape_hd_other"
    if height <= 1440:
        return "landscape_qhd"
    if height <= 2160:
        return "landscape_uhd"
    return "landscape_larger"


def trial_source_research_classes(profile):
    """Fixed source buckets for geometry-rejected research, not admission."""
    if not isinstance(profile, dict):
        return "unknown", "unknown", "unknown"
    geometry = trial_source_geometry_class(profile)
    low_height = "other_geometry"
    if geometry == "landscape_720_or_less":
        height = profile["height"]
        low_height = "up_to_360" if height <= 360 else "up_to_480" if height <= 480 else "up_to_720"
    elif geometry == "unknown":
        low_height = "unknown"

    fps = profile.get("fps")
    if type(fps) in (int, float) and 0 < fps <= 240:
        rate = "above_30" if fps > 30 else "around_30" if fps >= 29.9 else "below_30"
    else:
        rate = "unknown"
    if rate != "above_30" and _trial_nominal_rate_exceeds_30(profile):
        rate = "nominal_above_30"

    codec = profile.get("vcodec")
    if not isinstance(codec, str) or codec not in ("h264", "hevc", "av1", "vp9"):
        codec_class = "other" if isinstance(codec, str) and codec else "unknown"
    elif profile.get("pix_fmt") == "yuv420p" and profile.get("bit_depth") in (None, 8):
        codec_class = codec + "_8bit"
    elif profile.get("pix_fmt") == "yuv420p10le" and profile.get("bit_depth") in (None, 10):
        codec_class = codec + "_10bit"
    else:
        codec_class = codec + "_other_format"
    return low_height, rate, codec_class


def trial_source_cadence_classes(profile):
    """Fixed average/nominal rate buckets for prioritizing AV1 research only."""
    def bucket(rate):
        if type(rate) not in (int, float) or not 0 < rate <= 240:
            return "unknown"
        for value, label in (
            (15, "fps15"), (20, "fps20"), (24000 / 1001, "fps23_976"), (24, "fps24"),
            (25, "fps25"), (30000 / 1001, "fps29_97"), (30, "fps30"),
            (48, "fps48"), (50, "fps50"), (60000 / 1001, "fps59_94"), (60, "fps60"),
            (120000 / 1001, "fps119_88"), (120, "fps120"),
        ):
            if abs(rate - value) <= 0.006:
                return label
        return "other_below_30" if rate <= 30 else "other_above_30"

    if not isinstance(profile, dict):
        return "unknown", "unknown"
    nominal = profile.get("r_frame_rate")
    nominal_rate = None
    if isinstance(nominal, str) and len(nominal) <= 19:
        pair = re.fullmatch(r"([0-9]{1,9})/([0-9]{1,9})", nominal)
        if pair:
            num, den = map(int, pair.groups())
            if den:
                nominal_rate = num / den
    return bucket(profile.get("fps")), bucket(nominal_rate)


def trial_source_rejection_detail(profile, template=TRIAL_TEMPLATE):
    """Bounded diagnostic for an already-rejected trial; not an admission check.

    Return fixed labels only: never expose source metadata, captions or paths.
    Keep the authoritative decision in source_qualifies.
    """
    if not isinstance(profile, dict):
        return "profile_unavailable"
    if (profile.get("width"), profile.get("height")) != (1920, 1080):
        return "geometry"
    if profile.get("vcodec") != "h264":
        return "codec"
    if profile.get("pix_fmt") != "yuv420p" or profile.get("bit_depth") not in (None, 8):
        return "pixel_format_or_depth"
    fps = profile.get("fps")
    if (type(fps) not in (int, float) or not 29.9 <= fps <= 30
            or _trial_average_rate_outside_range(profile)):
        return "frame_rate"
    if _trial_nominal_rate_exceeds_30(profile):
        return "nominal_frame_rate"
    if profile.get("rotation") not in (None, 0):
        return "rotation"
    if profile.get("is_hdr") or str(profile.get("color_transfer") or "").lower() in (
        "smpte2084", "arib-std-b67"
    ):
        return "hdr"
    if _trial_source_has_unmeasured_field_order(profile):
        return "field_order"
    raw_rejection = _trial_raw_source_rejection(profile)
    if raw_rejection is not None:
        return raw_rejection
    if template == TRIAL_CADENCE_TEMPLATE and not _trial_cadence_source_scope(profile):
        return "cadence_scope"
    return "stream_layout_or_recipe"


def build_reference_hevc_fallback(cmd, profile):
    """Translate one qualified trial output without modifying stream maps or filters.

    Used only when a late transform makes an explicitly selected trial recipe
    unqualified for SVT. Unknown/multiple codec or rate-control overrides are
    not rewritten. The caller reapplies the existing cgroup governor.
    """
    if not isinstance(cmd, (list, tuple)) or not all(isinstance(t, str) for t in cmd):
        return None
    if cmd.count("-i") != 1 or not isinstance(profile, dict):
        return None
    from bot.workers.encoders.encode_cmd import _find_ffmpeg_output_pos

    start = cmd.index("-i") + 2
    stop = _find_ffmpeg_output_pos(list(cmd))
    if not start < stop < len(cmd):
        return None
    after = list(cmd[start:stop])
    timing = [t for t in cmd if t in ("-fps_mode", "-enc_time_base")
              or t.startswith(("-fps_mode:", "-fps_mode=", "-enc_time_base:", "-enc_time_base="))]
    if timing and (
        sorted(timing) != ["-enc_time_base:v:0", "-fps_mode:v:0"]
        or not _trial_cadence_source_scope(profile)
        or not cmd[stop].lower().endswith(".mkv")
        or [after[i + 1] for i, tok in enumerate(after[:-1]) if tok == "-fps_mode:v:0"] != ["passthrough"]
        or [after[i + 1] for i, tok in enumerate(after[:-1]) if tok == "-enc_time_base:v:0"] != ["demux"]
    ):
        return None
    if not single_av1_video_output(after, profile):
        return None
    codecs = ("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0")
    codec_indices = [i for i, t in enumerate(after[:-1]) if t in codecs]
    if len(codec_indices) != 1 or after[codec_indices[0] + 1] != "libsvtav1":
        return None
    if any(
        (t.startswith(("-c:v:", "-codec:v:", "-c:v=", "-codec:v=", "-svtav1-params:", "-svtav1-params=",
                       "-crf:", "-crf=", "-preset:", "-preset=", "-pix_fmt:", "-pix_fmt="))
         and t not in codecs)
        or t in ("-c", "-codec", "-q", "-qscale", "-b", "-qp", "-cq", "-global_quality",
                 "-x265-params", "-x264-params", "-pass", "-passlogfile")
        or t.startswith(("-b:v", "-q:v", "-qscale:v", "-maxrate", "-minrate", "-bufsize"))
        for t in after
    ):
        return None
    for flag in ("-preset", "-crf", "-svtav1-params", "-pix_fmt"):
        if after.count(flag) != 1 or after.index(flag) + 1 >= len(after):
            return None
    if after[after.index("-pix_fmt") + 1] != "yuv420p10le":
        return None
    result = list(cmd[:start])
    i = 0
    while i < len(after):
        token = after[i]
        if i == codec_indices[0]:
            result += ["-c:v", "libx265", "-preset", "fast", "-crf", "28",
                       "-x265-params", _REFERENCE_PARAMS]
            i += 2
        elif token in ("-preset", "-crf", "-svtav1-params"):
            i += 2
        else:
            result.append(token)
            i += 1
    return result + list(cmd[stop:])


