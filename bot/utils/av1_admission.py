"""Preflight for the measured unsafe native-UHD SVT-AV1 launch."""
from __future__ import annotations

import re


def native_uhd_av1_block_reason(cmd, profile, memory):
    """Return a reason for an identified, measured unsafe UHD SVT output.

    The Railway-pinned SVT-AV1 4.3 build exceeded 1 GiB process RSS even
    with LP1, low lookahead and three hierarchical levels. This includes
    explicit native output sizes and the verified 1080p-to-4K P9 path.
    Do not infer dimensions from complex/unknown filters or override
    custom private parameters. This is a preflight, not an actual OOM.
    """
    if not isinstance(cmd, (list, tuple)) or not isinstance(profile, dict):
        return None
    if not isinstance(memory, dict) or not memory.get("explicit_limit"):
        return None
    if memory.get("source") not in ("cgroup_v1", "cgroup_v2"):
        return None
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    if type(limit) is not int or not 0 < limit <= 1024**3:
        return None
    width, height = profile.get("width"), profile.get("height")
    if type(width) is not int or type(height) is not int or min(width, height) <= 0:
        return None
    native_source = max(width, height) >= 3840 and min(width, height) >= 2160
    # The only non-UHD source measured at native-scale output allocation
    # is a landscape 1080p 8-bit H.264 upscale to 3840x2160, preset 9.
    measured_upscale_source = (
        (width, height) == (1920, 1080) and profile.get("vcodec") == "h264"
        and profile.get("pix_fmt") == "yuv420p" and profile.get("bit_depth") in (None, 8)
    )
    if not native_source and not measured_upscale_source:
        return None
    if not all(isinstance(t, str) for t in cmd) or cmd.count("-i") != 1:
        return None

    # Protect known single-video output geometry; a requested downscale
    # remains eligible for the ordinary memory governor.
    from bot.workers.encoders.encode_cmd import _find_ffmpeg_output_pos

    start = cmd.index("-i") + 2
    output_pos = _find_ffmpeg_output_pos(list(cmd))
    if not start < output_pos < len(cmd) or any(t not in ("-y", "-n") for t in cmd[output_pos + 1:]):
        return None
    after = cmd[start:output_pos]

    def values(*flags):
        return [after[i + 1] for i in range(len(after) - 1) if after[i] in flags]

    if values("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") != ["libsvtav1"]:
        return None
    # P5–P9 are measured unsafe at UHD; SVT clamps P10–P13 to P9
    # at 4K and the tested launches exceeded 1 GiB in both orientations.
    preset = values("-preset")
    if len(preset) != 1 or preset[0] not in {"5", "6", "7", "8", "9", "10", "11", "12", "13"}:
        return None
    pix = values("-pix_fmt")
    implicit_10bit = (
        not pix and native_source and profile.get("vcodec") == "hevc"
        and profile.get("pix_fmt") == "yuv420p10le" and profile.get("bit_depth") in (None, 10)
    )
    # Eight seconds of native HEVC8->SVT P8/P9 crossed 1 GiB even though
    # the one-second P9 measurement stayed below it. Do not infer
    # this finding for other source/preset/fps combinations.
    fps = profile.get("fps")
    measured_8bit = (
        pix == ["yuv420p"]
        and profile.get("pix_fmt") == "yuv420p" and profile.get("bit_depth") in (None, 8)
        and type(fps) in (int, float) and 29.9 <= fps <= 30.1
        and (
            ((width, height) == (3840, 2160) and profile.get("vcodec") == "hevc"
             and preset in (["8"], ["9"]))
            # Portrait H.264 peaked just below 1 GiB, but above Railway's
            # actual decimal 1 GB ceiling; do not generalize to 1 GiB.
            or ((width, height) == (2160, 3840) and profile.get("vcodec") == "h264"
                and preset == ["9"] and limit <= 1_000_000_000)
        )
    )
    if pix != ["yuv420p10le"] and not implicit_10bit and not measured_8bit:
        return None
    size_flags = ("-s", "-s:v", "-s:v:0")
    if any(t.startswith(("-preset:", "-preset=", "-pix_fmt:", "-pix_fmt=",
                         "-c:v=", "-codec:v=", "-vcodec=", "-c:v:1",
                         "-codec:v:1", "-filter_complex", "-lavfi", "-filter_script",
                         "-s=", "-c=", "-codec="))
           or (t.startswith("-s:") and t not in size_flags)
           or t in ("-c", "-codec", "-filter") or t.startswith("-filter=")
           for t in after):
        return None

    maps = values("-map")
    if maps and not any(m.rstrip("?") in ("0:V", "0:V:0", "0:v:0") for m in maps):
        return None
    if any(m not in ("0:V", "0:V?", "0:V:0", "0:V:0?", "0:v:0", "0:v:0?", "0:a?", "0:s?") for m in maps):
        return None

    filters = values("-vf", "-filter:v", "-filter:v:0")
    if len(filters) > 1 or any(
        t.startswith(("-vf=", "-vf:")) or (
            t.startswith("-filter:v") and t not in ("-filter:v", "-filter:v:0")
        ) for t in after
    ):
        return None
    sizes = values(*size_flags)
    if len(sizes) > 1 or sum(t in size_flags for t in after) != len(sizes):
        return None
    explicit_size = None
    if sizes:
        match = re.fullmatch(r"([1-9][0-9]{0,5})x([1-9][0-9]{0,5})", sizes[0])
        if not match:
            return None
        explicit_size = tuple(map(int, match.groups()))
    # Implicit encoder pixel format was verified only for the unfiltered
    # native HEVC 10-bit source; a filter may silently change the layout.
    if implicit_10bit and (filters or explicit_size):
        return None
    output = (width, height)
    if filters:
        from bot.utils.video_filters import _split_top_level_commas

        # A single predictable scale (e.g. ladder or upscale) is known.
        # Leave crop/pad, complex expressions and multiple scales alone.
        dimension_preserving = {"hqdn3d", "setsar", "setdar", "fps", "format", "setpts", "hflip", "vflip"}
        geometry_filters = [
            part.strip() for part in _split_top_level_commas(filters[0])
            if part.strip().partition("=")[0] not in dimension_preserving
        ]
        if geometry_filters:
            from bot.workers.encoders.encode_cmd import _scaled_dimensions

            if len(geometry_filters) != 1:
                return None
            output = _scaled_dimensions(geometry_filters[0], width, height)
            if None in output or (explicit_size and explicit_size != output):
                return None
    if explicit_size:
        output = explicit_size
    native_output = native_source and output == (width, height)
    measured_upscale = measured_upscale_source and output == (3840, 2160) and preset == ["9"]
    if not native_output and not measured_upscale:
        return None

    svt_opts = values("-svtav1-params")
    if len(svt_opts) > 1 or any(t.startswith(("-svtav1-params:", "-svtav1-params=")) for t in after):
        return None
    if svt_opts:
        # Custom hierarchy/other private modes can materially change memory.
        # Retain unmeasured custom commands rather than guessing their cost.
        parts = svt_opts[0].split(":")
        normalized = []
        for part in parts:
            key, sep, value = part.partition("=")
            key = key.strip().lower().replace("_", "-")
            if not sep or not value.isdecimal() or len(value) > 4:
                return None
            normalized.append((key, int(value)))
        parsed = dict(normalized)
        # Native landscape HEVC10 -> P9/38, mini-GOP 8 stayed above
        # 1 GiB at every lookahead value 0 through 7 even with one
        # decoder/filter/encoder thread. Do not treat shorter lookahead
        # as a safe native path.
        before = cmd[:start]
        decoder = [before[i + 1] for i in range(len(before) - 1)
                   if before[i] in ("-threads", "-threads:v", "-threads:v:0")]
        measured_short_hierarchy = (
            native_output and (width, height) == (3840, 2160)
            and profile.get("vcodec") == "hevc"
            and profile.get("pix_fmt") == "yuv420p10le"
            and profile.get("bit_depth") in (None, 10) and pix == ["yuv420p10le"]
            and type(fps) in (int, float) and 29.9 <= fps <= 30.1
            and preset == ["9"] and values("-crf") == ["38"]
            and values("-g", "-g:v", "-g:v:0") == ["120"]
            and not filters and len(parts) == 3
            and set(parsed) == {"lp", "lookahead", "hierarchical-levels"}
            and parsed["lp"] == 1 and parsed["hierarchical-levels"] == 3
            and 0 <= parsed["lookahead"] <= 7
            and decoder in (["1"], ["2"])
            and values("-threads", "-threads:v", "-threads:v:0") in (["1"], ["2"])
            and values("-filter_threads") in (["1"], ["2"])
            and not any(t == flag or t.startswith((flag + ":", flag + "="))
                        for t in cmd
                        for flag in ("-r", "-framerate", "-fps_mode", "-vsync", "-keyint_min",
                                     "-b:v", "-maxrate", "-minrate", "-bufsize", "-qp", "-cq",
                                     "-global_quality"))
        )
        for key, n in normalized:
            if not ((key == "lp" and 0 <= n <= 6)
                    or (key == "lookahead" and (n >= 8 or measured_short_hierarchy))
                    or (key == "hierarchical-levels" and 3 <= n <= 5)):
                return None

    return (
        f"UHD {'8-bit' if measured_8bit else '10-bit'} SVT-AV1 output (preset {preset[0]}) exceeds the measured memory "
        f"budget of this {limit // 1048576} MiB container. Choose a 720p AV1 preset "
        "(av1_railway720 or av1_railway720_hq) or a "
        "larger memory limit. No codec or resolution was changed."
    )


_AV1_720_SCALE_FILTER = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos"
_AV1_720_FILTER = _AV1_720_SCALE_FILTER + ",hqdn3d=1.2:1.2:4:4"
_AV1_VMAF_TRIAL_PARAMS = {"lp": "1", "lookahead": "8", "hierarchical-levels": "4", "tune": "5"}
_MIB = 1024**2


def single_av1_video_output(after, profile):
    """Recognize one selected video, not duplicate/wildcard multi-encodes.

    A measured single-stream budget cannot be shared by two simultaneous
    encoders. Unknown mappings are not evidence of a measured path.
    """
    if any(t.startswith(("-map=", "-map:")) for t in after):
        return False
    if any(t == "-map" and i + 1 == len(after) for i, t in enumerate(after)):
        return False
    maps = [after[i + 1] for i, t in enumerate(after[:-1]) if t == "-map"]
    streams = profile.get("video_streams")
    if not maps:
        # With no map FFmpeg can select a different primary video from
        # a multi-video source. Keep legacy metadata-only callers.
        return not isinstance(streams, list) or len(streams) == 1

    selected = []
    for mapping in maps:
        spec = mapping.removesuffix("?")
        if spec in ("0:V", "0:V:0", "0:v:0"):
            selected.append(spec)
            continue
        parts = spec.split(":")
        if (len(parts) not in (2, 3) or parts[0] != "0"
                or parts[1] not in {"a", "s", "t", "d"}
                or (len(parts) == 3 and not parts[2].isdecimal())):
            return False
    if len(selected) != 1:
        return False
    if selected[0] == "0:V":
        return isinstance(streams, list) and len(streams) == 1
    if selected[0] == "0:v:0":
        # Lowercase v includes attached cover art. When the complete
        # stream list is known, it must still point at the same video.
        all_streams = profile.get("streams")
        if isinstance(all_streams, list):
            first = next((x for x in all_streams if isinstance(x, dict)
                          and x.get("codec_type") == "video"), None)
            if first is None:
                return False
            disposition = first.get("disposition")
            if isinstance(disposition, dict) and disposition.get("attached_pic"):
                return False
            if isinstance(streams, list) and (
                not streams or not isinstance(streams[0], dict) or streams[0].get("index") != first.get("index")
            ):
                return False
    return True


def is_hd_hevc10_bt709_source(profile):
    """Recognize the measured landscape 10-bit BT.709 HEVC source family."""
    if not isinstance(profile, dict):
        return False
    sdr_tags = ("", "unknown", "unspecified", "bt709")
    return (
        (profile.get("width"), profile.get("height")) == (1920, 1080)
        and profile.get("vcodec") == "hevc"
        and profile.get("pix_fmt") == "yuv420p10le"
        and profile.get("bit_depth") in (None, 10)
        and profile.get("rotation") in (None, 0)
        and not profile.get("is_hdr")
        and str(profile.get("color_space") or "").lower() == "bt709"
        and str(profile.get("color_transfer") or "").lower() in sdr_tags
        and str(profile.get("color_primaries") or "").lower() in sdr_tags
    )


def _trial_reported_rates(profile, field):
    """Yield bounded positive FFprobe rationals from flat and selected raw metadata."""
    raw_values = [profile.get(field)]
    streams = profile.get("video_streams")
    if isinstance(streams, list) and streams and isinstance(streams[0], dict):
        raw_values.append(streams[0].get(field))
    for raw in raw_values:
        if not isinstance(raw, str) or len(raw) > 32:
            continue
        rate = re.fullmatch(r"([0-9]{1,9})/([0-9]{1,9})", raw.strip())
        if rate is not None:
            num, den = map(int, rate.groups())
            if num > 0 and den > 0:
                yield num, den


def _trial_nominal_rate_exceeds_30(profile):
    """Reject a positive nominal rate above the measured range, including raw metadata."""
    return any(num > 30 * den for num, den in _trial_reported_rates(profile, "r_frame_rate"))


def _trial_average_rate_outside_range(profile):
    """Reject explicit average metadata contradicting the measured 29.9–30 fps scope."""
    return any(10 * num < 299 * den or num > 30 * den
               for num, den in _trial_reported_rates(profile, "avg_frame_rate"))


def _trial_source_has_unmeasured_field_order(profile):
    """Check the selected raw video stream as well as optional flattened fields."""
    allowed = ("", "unknown", "progressive")
    if profile.get("interlaced") or str(profile.get("field_order") or "").lower() not in allowed:
        return True
    streams = profile.get("video_streams")
    if isinstance(streams, list) and streams and isinstance(streams[0], dict):
        primary = streams[0]
        return bool(primary.get("interlaced")) or str(primary.get("field_order") or "").lower() not in allowed
    return False

def _trial_raw_source_rejection(profile):
    """Reject explicit selected-stream contradictions of the measured H2648 SDR geometry."""
    # The measured VMAF trial used square pixels. Keep missing/unknown
    # FFprobe aspect metadata compatible, but do not admit a known
    # anamorphic source just because coded width/height happen to match.
    square_or_unknown = (None, "", "N/A", "0:1", "1:1")
    if profile.get("sample_aspect_ratio") not in square_or_unknown:
        return "aspect_ratio"
    streams = profile.get("video_streams")
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        return None  # retain the existing optional-metadata compatibility
    primary = streams[0]
    if primary.get("sample_aspect_ratio") not in square_or_unknown:
        return "aspect_ratio"
    for field, expected in (("width", 1920), ("height", 1080)):
        value = primary.get(field)
        if value is not None and (type(value) is not int or value != expected):
            return "geometry"
    if primary.get("codec_name") not in (None, "h264"):
        return "codec"
    if primary.get("pix_fmt") not in (None, "yuv420p"):
        return "pixel_format_or_depth"
    raw_depth = primary.get("bits_per_raw_sample")
    if type(raw_depth) is int and raw_depth > 0 and raw_depth != 8:
        return "pixel_format_or_depth"
    if (isinstance(raw_depth, str) and len(raw_depth) <= 3
            and raw_depth.isascii() and raw_depth.isdecimal()
            and int(raw_depth) not in (0, 8)):
        return "pixel_format_or_depth"
    if primary.get("is_hdr") or str(primary.get("color_transfer") or "").strip().lower() in (
        "smpte2084", "arib-std-b67"
    ):
        return "hdr"

    def unmeasured_rotation(value):
        if value is None:
            return False
        if type(value) not in (int, float, str) or (isinstance(value, str) and len(value) > 32):
            return True
        try:
            return float(value) != 0
        except (TypeError, ValueError, OverflowError):
            return True

    tags = primary.get("tags")
    if isinstance(tags, dict) and unmeasured_rotation(tags.get("rotate")):
        return "rotation"
    side_data = primary.get("side_data_list")
    if isinstance(side_data, list) and any(
        isinstance(row, dict) and unmeasured_rotation(row.get("rotation")) for row in side_data
    ):
        return "rotation"
    disposition = primary.get("disposition")
    if (primary.get("codec_type") not in (None, "video")
            or (isinstance(disposition, dict) and disposition.get("attached_pic") not in (None, 0))):
        return "stream_layout_or_recipe"
    return None



def _trial_cadence_source_scope(profile):
    """The independently measured millisecond-timebase Matroska source family."""
    if not isinstance(profile, dict):
        return False
    fmt = profile.get("format")
    streams = profile.get("video_streams")
    return (
        isinstance(fmt, dict) and fmt.get("format_name") == "matroska,webm"
        and isinstance(streams, list) and bool(streams) and isinstance(streams[0], dict)
        and streams[0].get("time_base") == "1/1000"
        and profile.get("r_frame_rate") == "30/1"
        and profile.get("avg_frame_rate") == "30/1"
        and streams[0].get("r_frame_rate") in (None, "30/1")
        and streams[0].get("avg_frame_rate") in (None, "30/1")
    )


def measured_scaled_av1_floor(cmd, profile):
    """Recognize measured 1080p/UHD source paths to 10-bit 720p AV1.

    Process RSS on the pinned build varied by codec, decoder and LP,
    from ~270 MiB (1080p P9 LP1) to ~614 MiB (10-bit UHD LP2). Include
    headroom for allocation growth and
    concurrent pipeline activity. Do not estimate unknown input geometry,
    filters or encoder options.
    """
    if not isinstance(cmd, (list, tuple)) or not isinstance(profile, dict):
        return None
    if not all(isinstance(t, str) for t in cmd) or cmd.count("-i") != 1:
        return None
    width, height = profile.get("width"), profile.get("height")
    geometry = (width, height)
    if geometry not in ((1920, 1080), (3840, 2160), (2160, 3840)):
        return None
    source_codec = profile.get("vcodec")
    depth = profile.get("bit_depth")
    deep_uhd = (
        geometry == (3840, 2160) and source_codec == "hevc"
        and profile.get("pix_fmt") == "yuv420p10le" and depth in (None, 10)
    )
    av1_uhd = (
        geometry == (3840, 2160) and source_codec == "av1"
        and profile.get("pix_fmt") == "yuv420p" and depth in (None, 8)
    )
    deep_hd = is_hd_hevc10_bt709_source(profile)
    if not deep_uhd and not av1_uhd and not deep_hd and (
        source_codec not in ("h264", "hevc")
        or profile.get("pix_fmt") != "yuv420p" or depth not in (None, 8)
    ):
        return None
    # The portrait downscale was measured from H.264, not HEVC.
    if geometry == (2160, 3840) and source_codec != "h264":
        return None
    fps = profile.get("fps")
    if type(fps) not in (int, float) or not 23.9 <= fps <= 30:
        return None
    if (av1_uhd or deep_hd) and not 29.9 <= fps <= 30:
        return None
    from bot.workers.encoders.encode_cmd import _find_ffmpeg_output_pos

    start = cmd.index("-i") + 2
    output_pos = _find_ffmpeg_output_pos(list(cmd))
    if not start < output_pos < len(cmd) or any(t not in ("-y", "-n") for t in cmd[output_pos + 1:]):
        return None
    after = cmd[start:output_pos]
    before = cmd[:start]

    def values(*flags):
        return [after[i + 1] for i in range(len(after) - 1) if after[i] in flags]

    def flag_variants(tokens, flags):
        return [t for t in tokens if any(t == f or t.startswith((f + ":", f + "=")) for f in flags)]

    # Source fps alone does not identify output fps: e.g. -r 60 on a
    # measured 30fps source produces 60fps. Do not apply the lower measured
    # allocation floor to alternate cadence, GOP, or rate-control modes.
    if flag_variants(cmd, ("-r", "-framerate", "-vsync", "-keyint_min")):
        return None
    timing_flags = ("-fps_mode", "-enc_time_base")
    explicit_timing = flag_variants(cmd, timing_flags)
    cadence_trial = bool(explicit_timing)
    if cadence_trial and (
        flag_variants(before, timing_flags)
        or sorted(explicit_timing) != ["-enc_time_base:v:0", "-fps_mode:v:0"]
        or values("-fps_mode:v:0") != ["passthrough"]
        or values("-enc_time_base:v:0") != ["demux"]
        or not _trial_cadence_source_scope(profile)
        or (cmd[output_pos] != "{}" and not cmd[output_pos].lower().endswith(".mkv"))
        or flag_variants(after, ("-f",))
        or flag_variants(cmd, ("-copyts", "-start_at_zero", "-copytb", "-itsoffset", "-itsscale",
                               "-ss", "-t", "-to", "-sseof", "-avoid_negative_ts", "-shortest"))
    ):
        return None
    if flag_variants(after, ("-b:v", "-maxrate", "-minrate", "-bufsize", "-qp", "-cq", "-global_quality")):
        return None
    gop_flags = ("-g", "-g:v", "-g:v:0")
    all_gop = flag_variants(after, ("-g",))
    gop = values(*gop_flags)
    if (flag_variants(before, ("-g",)) or len(all_gop) != len(gop) or len(gop) > 1
            or (gop and gop[0] not in (str(round(fps * 4)), "120"))):
        return None
    # The HEVC10 HD allocation was measured with an explicit four-second
    # GOP. Keep implicit or customized cadence in the existing policy.
    if deep_hd and gop != ["120"]:
        return None

    if values("-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0") != ["libsvtav1"]:
        return None
    # All measured landscape CRFs 34–42 had similar allocation, and
    # ordinary content tuning can move the chosen CRF by one or two.
    # Preserve the selected quality value; only the admission range changes.
    crfs = (
        {"38"} if deep_hd
        else {str(q) for q in range(38, 43)} if deep_uhd
        else {"38", "39", "40"} if geometry == (2160, 3840)
        else {str(q) for q in range(34, 43)}
    )
    quality = values("-crf")
    preset = values("-preset")
    trial_vmaf = (
        geometry == (1920, 1080) and source_codec == "h264"
        and profile.get("pix_fmt") == "yuv420p" and depth in (None, 8)
        and fps >= 29.9 and not _trial_nominal_rate_exceeds_30(profile)
        and not _trial_average_rate_outside_range(profile)
        and _trial_raw_source_rejection(profile) is None
        and profile.get("rotation") in (None, 0)
        and not profile.get("is_hdr") and not _trial_source_has_unmeasured_field_order(profile)
        and str(profile.get("color_transfer") or "").lower() not in ("smpte2084", "arib-std-b67")
        and not gop and quality == ["43"] and preset == ["8"]
        and values("-vf", "-filter:v", "-filter:v:0") == [_AV1_720_SCALE_FILTER]
    )
    if cadence_trial and not trial_vmaf:
        return None
    if preset == ["9"]:
        # P9/CRF38 has a one-minute 1080p H.264 measurement, plus
        # shorter neutral UHD HEVC 8/10-bit and portrait H.264 tests.
        # The latter retain conservative UHD margins; no lower boost
        # threshold is inferred for those sources.
        measured_codecs = {
            (1920, 1080): "h264",
            (3840, 2160): "hevc",
            (2160, 3840): "h264",
        }
        if av1_uhd or deep_hd:
            # These additional source families were measured only at P9/38.
            crfs = {"38"}
        else:
            if source_codec != measured_codecs[geometry]:
                return None
            crfs = {str(q) for q in range(36, 42)}
    elif preset != ["8"] or av1_uhd:
        return None
    if not trial_vmaf and (len(quality) != 1 or quality[0] not in crfs):
        return None
    if values("-pix_fmt") != ["yuv420p10le"]:
        return None
    if not trial_vmaf and values("-vf", "-filter:v", "-filter:v:0") != [_AV1_720_FILTER]:
        return None
    if any(
        t.startswith(("-filter_complex", "-lavfi", "-filter_script", "-vf=", "-vf:",
                      "-s:", "-s=", "-preset:", "-preset=", "-crf:", "-crf=",
                      "-pix_fmt:", "-pix_fmt=", "-c:v=", "-codec:v=", "-vcodec=",
                      "-c:v:1", "-codec:v:1", "-c=", "-codec=", "-filter=",
                      "-svtav1-params:", "-svtav1-params="))
        or t in ("-s", "-c", "-codec", "-filter")
        or (t.startswith("-filter:v") and t not in ("-filter:v", "-filter:v:0"))
        for t in after
    ):
        return None
    if any(t.startswith("-hwaccel") for t in cmd[:start]):
        return None
    maps = values("-map")
    if (not single_av1_video_output(after, profile)
            or any(m not in ("0:V", "0:V?", "0:V:0", "0:V:0?", "0:v:0", "0:v:0?", "0:a?", "0:s?") for m in maps)):
        return None

    # Require known bounded concurrency, not a generic -threads value
    # subsequently overridden by an unmeasured output stream specifier.
    dec = [before[i + 1] for i in range(len(before) - 1)
           if before[i] in ("-threads", "-threads:v", "-threads:v:0")]
    if (dec not in (["1"], ["2"]) or len(flag_variants(before, ("-threads",))) != 1
            or flag_variants(after, ("-threads",)) != ["-threads"]
            or values("-threads") != ["2"]):
        return None
    if (flag_variants(after, ("-filter_threads",)) != ["-filter_threads"]
            or values("-filter_threads") not in (["1"], ["2"])):
        return None
    params = values("-svtav1-params")
    if len(params) != 1:
        return None
    pairs = params[0].split(":")
    if len(pairs) not in ((4,) if trial_vmaf else (2, 3)) or any(part.count("=") != 1 for part in pairs):
        return None
    options = dict(part.split("=") for part in pairs)
    if len(options) != len(pairs):
        return None
    if trial_vmaf:
        # Foreground-only trial: independent 24/60/90s H.264 clips on
        # the pinned build peaked around 288 MiB; retain >=288 MiB margin.
        # The additional matched 1/1 decoder/filter pair was verified with
        # identical complete neutral outputs; neither mixed pair was qualified.
        # This is not a general tune5, UHD, high-frame-rate or HDR floor.
        if (options != _AV1_VMAF_TRIAL_PARAMS
                or (dec, values("-filter_threads")) not in ((["2"], ["2"]), (["1"], ["1"]))
                or "0:V:0" not in maps
                or flag_variants(after, ("-pix_fmt",)) != ["-pix_fmt"]
                or any(t in ("-q", "-qscale", "-b") for t in after)
                or flag_variants(after, ("-q:v", "-qscale:v", "-b:v", "-g",
                                         "-tune", "-pass", "-passlogfile", "-profile",
                                         "-level", "-refs", "-bf", "-rc", "-aq-mode"))):
            return None
        return 576 * _MIB
    if set(options) == {"lp", "lookahead", "hierarchical-levels"}:
        # Opt-in HQ mini-GOP 16 was measured for P8/38, 1080p30
        # H.264 SDR and the separately scoped HEVC10 BT.709 path.
        if (geometry != (1920, 1080) or (source_codec != "h264" and not deep_hd)
                or fps < 29.9 or preset != ["8"] or quality != ["38"]
                or options["hierarchical-levels"] != "4"):
            return None
    elif set(options) != {"lp", "lookahead"} or (deep_hd and preset != ["9"]):
        return None
    if options["lp"] not in ("1", "2") or options["lookahead"] not in ("8", "10"):
        return None
    lp = int(options["lp"])
    if deep_hd:
        # Independent 30s and 60s HEVC10 SDR tests peaked at about
        # 309 MiB (LP1) and 466 MiB (LP2). Keep an extra source-specific
        # margin over both, without lowering other floors or enabling
        # boost. LP2 used filter2/lookahead10; LP1 retains the lookahead
        # and filter settings if automatic preflight reduces LP2.
        if dec != ["2"] or (lp == 2 and (
            options["lookahead"] != "10" or values("-filter_threads") != ["2"]
        )):
            return None
        return (576, 768)[lp - 1] * _MIB
    if av1_uhd:
        # 60s native 4K AV1 input -> 720p P9/38 LP1: ~378 MiB with
        # decoder1 versus ~453 MiB with decoder2, identical output.
        # Keep substantial headroom, and a much larger floor for LP2
        # (only a short test). Never rewrite an explicit decoder choice.
        if lp == 1:
            return (640 if dec == ["1"] else 704) * _MIB
        return 896 * _MIB
    if deep_uhd:
        # 10-bit UHD decoder surfaces increased the P8 test peak to
        # ~546 MiB at LP1 and ~627 MiB at LP2. P9 was lower, but use the
        # same cushion until longer UHD runs establish a tighter bound.
        return (768, 896)[lp - 1] * _MIB
    if preset == ["9"] and geometry == (1920, 1080):
        # Peak ~270 MiB (LP1) and ~421 MiB (LP2) in the one-minute
        # synthetic comparison. Keep >200 MiB of additional headroom.
        return (512, 640)[lp - 1] * _MIB
    floors = {
        (1920, 1080): (512, 704),
        (3840, 2160): (640, 768),
        # Portrait UHD scaled to 720-height peaked ~248 MiB at LP1 and
        # ~295 MiB at LP2 on the pinned build. Keep a large safety margin.
        (2160, 3840): (400, 512),
    }
    return floors[geometry][lp - 1] * _MIB


def is_small_av1_cgroup(memory):
    """Identify a measured finite small cgroup independently of stat completeness."""
    if (not isinstance(memory, dict) or memory.get("source") != "cgroup_v2"
            or not memory.get("explicit_limit")):
        return False
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    return type(limit) is int and 0 < limit <= 1024**3


def small_cgroup_av1_headroom(memory):
    """Headroom from a fresh raw or adjusted sample of a verified small v2 cgroup."""
    if not is_small_av1_cgroup(memory) or not memory.get("stat_complete", True):
        return None
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    available = memory.get("available_bytes")
    if type(available) is not int or not 0 <= available <= limit:
        return None
    return available


def lower_measured_av1_parallelism(cmd, profile):
    """Lower only automatic LP2 to LP1, preserving lookahead and all quality options."""
    floor = measured_scaled_av1_floor(cmd, profile)
    if floor is None:
        return None
    result = list(cmd)
    index = result.index("-svtav1-params", result.index("-i") + 2) + 1
    opts = result[index].split(":")
    if "lp=2" not in opts:
        return None
    result[index] = ":".join("lp=1" if item == "lp=2" else item for item in opts)
    return result


def selected_source_metadata_conflicts(profile):
    """Known raw selected-stream contradictions of flattened memory evidence."""
    if not isinstance(profile, dict):
        return False
    streams = profile.get("video_streams")
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        return False
    raw = streams[0]
    # MediaProfile reports display-oriented dimensions, while the selected
    # raw FFprobe stream retains coded dimensions. Orthogonal rotation can
    # swap them without any inconsistency.
    rotation = profile.get("rotation")
    swapped = type(rotation) is int and rotation % 180 == 90
    coded = (profile.get("height"), profile.get("width")) if swapped else (
        profile.get("width"), profile.get("height"))
    for field, expected in zip(("width", "height"), coded):
        value = raw.get(field)
        if value is not None and (type(value) is not int or value != expected):
            return True
    if (raw.get("codec_name") not in (None, profile.get("vcodec"))
            or raw.get("pix_fmt") not in (None, profile.get("pix_fmt"))
            or raw.get("codec_type") not in (None, "video")):
        return True
    disposition = raw.get("disposition")
    if isinstance(disposition, dict) and disposition.get("attached_pic") not in (None, 0):
        return True
    depth = raw.get("bits_per_raw_sample")
    if isinstance(depth, str) and len(depth) <= 3 and depth.isascii() and depth.isdecimal():
        depth = int(depth)
    fmt = profile.get("pix_fmt")
    expected = 8 if fmt == "yuv420p" else 10 if fmt == "yuv420p10le" else None
    return type(depth) is int and depth > 0 and expected is not None and depth != expected


def unverified_av1_display_transform(argv, profile):
    """The default orthogonal autorotation is known; overrides are not.

    Geometry estimates use the display-oriented MediaProfile and default
    FFmpeg autorotation. Do not estimate a different arbitrary transform.
    """
    rotation = profile.get("rotation") if isinstance(profile, dict) else None
    if rotation not in (None, 0) and (type(rotation) is not int or rotation % 90):
        return True
    # MediaProfile retains raw ffprobe evidence but its legacy flattened
    # display angle truncates fractional values and defaults malformed
    # values to zero. The optional memory estimate must not treat those
    # values as an exact orthogonal transform.
    if isinstance(profile, dict):
        from decimal import Decimal, InvalidOperation

        tracks = profile.get("video_streams")
        if isinstance(tracks, list) and tracks and isinstance(tracks[0], dict):
            raw = tracks[0]
            tags = raw.get("tags")
            matrices = raw.get("side_data_list")
            tag_angle = tags.get("rotate") if isinstance(tags, dict) else None
            side_angles = [
                item["rotation"] for item in matrices
                if isinstance(item, dict) and item.get("rotation") is not None
            ] if isinstance(matrices, list) else []
            declarations = [(True, tag_angle)] + [(False, v) for v in side_angles]
            for is_tag, value in declarations:
                if value is None:
                    continue
                if type(value) not in (int, float, str):
                    return True
                try:
                    raw_text = str(value)
                    if len(raw_text) > 32:
                        return True
                    angle = Decimal(raw_text)
                    if not angle.is_finite() or abs(angle) > 3600 or angle % 90:
                        return True
                    # A zero rotation tag is the parser's documented fallback
                    # to a present display matrix; preserve that valid case.
                    if is_tag and angle == 0 and side_angles:
                        continue
                    if int(angle) % 360 != (rotation or 0) % 360:
                        return True
                except (ValueError, TypeError, InvalidOperation, OverflowError):
                    return True
    flags = ("-display_rotation", "-display_hflip", "-display_vflip")
    if rotation not in (None, 0):
        flags += ("-autorotate", "-noautorotate")
    return any(
        isinstance(token, str)
        and any(token == flag or token.startswith((flag + ":", flag + "=")) for flag in flags)
        for token in argv
    )


def _optional_retry_source_conflict(profile):
    """An optional full-length retry must retain the valid artifact when unverified."""
    if not isinstance(profile, dict):
        return False
    return (
        _trial_nominal_rate_exceeds_30(profile)
        or any(10 * num < 239 * den or num > 30 * den
               for num, den in _trial_reported_rates(profile, "avg_frame_rate"))
        or selected_source_metadata_conflicts(profile)
    )


def optional_av1_retry_command(cmd, profile, memory, *, auto_tune):
    """Do not risk a completed encode for an optional full-length AV1 retry.

    Unlike main admission this makes no queue/durability decision: callers
    retain the already validated artifact when launching isn't safe.
    """
    if not isinstance(cmd, (list, tuple)) or "libsvtav1" not in cmd:
        return cmd, None
    if not isinstance(memory, dict):
        return None, "AV1 quality retry skipped: memory telemetry unavailable"
    limit = memory.get("effective_limit_bytes") or memory.get("limit_bytes")
    if (memory.get("source") != "cgroup_v2" or not memory.get("explicit_limit")
            or type(limit) is not int or not 0 < limit <= 1024**3):
        return cmd, None
    available = small_cgroup_av1_headroom(memory)
    # Adding a foreground HEVC10 HD safety gate does not opt this newly
    # measured source family into additional full-length quality retries.
    if is_hd_hevc10_bt709_source(profile) or any(
        t == "-svtav1-params" and i + 1 < len(cmd)
        and isinstance(cmd[i + 1], str) and "tune=5" in cmd[i + 1].split(":") for i, t in enumerate(cmd)
    ):
        return None, "AV1 quality retry skipped: unverified encoder memory requirements"
    if _optional_retry_source_conflict(profile):
        return None, "AV1 quality retry skipped: conflicting source metadata"
    if unverified_av1_display_transform(cmd, profile):
        return None, "AV1 quality retry skipped: unverified display transform"
    floor = measured_scaled_av1_floor(cmd, profile)
    if floor is None:
        return None, "AV1 quality retry skipped: unverified encoder memory requirements"
    if available is not None and available >= floor:
        return cmd, None
    if auto_tune:
        lowered = lower_measured_av1_parallelism(cmd, profile)
        if lowered is not None:
            floor = measured_scaled_av1_floor(lowered, profile)
            if available is not None and floor is not None and available >= floor:
                return lowered, None
    return None, (
        f"AV1 quality retry skipped: {available // _MIB if available is not None else 'unknown'} MiB "
        f"raw headroom; {floor // _MIB if floor is not None else 'unknown'} MiB required"
    )


