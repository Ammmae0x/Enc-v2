"""Compile optional media policies into a single FFmpeg argument vector."""

import asyncio
import logging
import re
from pathlib import Path

from bot.utils import media_sampling as sampling
from bot.utils.content_classifier import RULES, detect
from bot.utils.media_profile import parse_ffprobe_payload, probe_media_profile, visual_track_seek_window
from bot.utils.target_size import _extract_numeric_crf, replace_crf_in_command, software_crf_upper_bound

LOG = logging.getLogger(__name__)
MP4 = {".mp4", ".mov", ".m4v"}
COLOR_VALUES = {
    "color_range": {"tv", "pc"},
    "color_primaries": {
        "bt709",
        "bt470m",
        "bt470bg",
        "smpte170m",
        "smpte240m",
        "film",
        "bt2020",
        "smpte428",
        "smpte431",
        "smpte432",
        "jedec-p22",
        "ebu3213",
    },
    "color_transfer": {
        "bt709",
        "gamma22",
        "gamma28",
        "smpte170m",
        "smpte240m",
        "linear",
        "log",
        "log_sqrt",
        "iec61966-2-4",
        "bt1361e",
        "iec61966-2-1",
        "bt2020-10",
        "bt2020-12",
        "smpte2084",
        "smpte428",
        "arib-std-b67",
    },
    "color_space": {
        "rgb",
        "gbr",
        "bt709",
        "fcc",
        "bt470bg",
        "smpte170m",
        "smpte240m",
        "ycgco",
        "bt2020nc",
        "bt2020c",
        "smpte2085",
        "chroma-derived-nc",
        "chroma-derived-c",
        "ictcp",
    },
}
BITMAP = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}
TRANSFORMS = (
    "smart_fps_cap",
    "auto_rotation_fix",
    "preserve_color_tags",
    "stream_faststart_gop",
    "auto_deinterlace",
    "auto_edge_trim",
    "smart_low_bitrate_bypass",
    "audio_lang_filter",
    "subtitle_hygiene",
    "sample_crf_tuner",
)


def enabled(s):
    return (
        bool(s.get("classifier_overrides"))
        or any(s[k] for k in TRANSFORMS)
        or s["content_classifier_mode"] != "off"
    )


def language(code):
    import pycountry

    value = str(code or "und").strip().lower().split("-")[0]
    for key in ("alpha_2", "alpha_3", "bibliographic"):
        lang = pycountry.languages.get(**{key: value})
        if lang:
            return lang.alpha_3
    return value


def select(streams, codes, audio=False):
    allow = {language(c) for c in codes.split(",")} if codes else set()
    found = [
        t
        for t in streams
        if not allow
        or language((t.get("tags") or {}).get("language", t.get("language"))) in allow
    ]
    if audio and streams and not found:
        return [
            next(
                (t for t in streams if (t.get("disposition") or {}).get("default")),
                streams[0],
            )
        ]
    return found


def tracks(args, p, s, ext, *, audio_selected=False, preserve_implicit_subtitles=True):
    audio = bool(s["audio_lang_filter"]) and "-an" not in args and not audio_selected
    subs = s["subtitle_hygiene"] and "-sn" not in args
    if not (audio or subs):
        return args
    maps = [args[i + 1].rstrip("?") for i, x in enumerate(args) if x == "-map"]
    known = {"0", "0:a", "0:v", "0:V", "0:s", "0:t", "0:d", "0:v:0", "0:V:0"}
    if ext in MP4:
        known.update(("-0:t", "-0:d"))
    if audio_selected:
        known.add("-0:a")
        known.update(f"0:{st['index']}" for st in p["audio_streams"])
    if any(x not in known for x in maps):
        return args
    if maps and "0" not in maps:
        # Explicitly mapped presets choose which stream types to output.
        # Language handling may narrow a requested type, not reintroduce it.
        audio = audio and "0:a" in maps
        subs = subs and "0:s" in maps
        if not (audio or subs):
            return args
    original = list(args)
    while "-map" in args:
        i = args.index("-map")
        del args[i : i + 2]
    if not maps:
        selected = _implicit_source_video(args, p)
        raw = p.get("streams")
        streams = raw if isinstance(raw, (list, tuple)) else p.get("video_streams") or ()
        first = next(
            (st for st in streams if isinstance(st, dict) and st.get("codec_type") == "video"),
            None,
        )
        # Preserve the existing first-stream mapping when it is already correct.
        # Otherwise, use the exact automatically selected stream (including when
        # an attached cover precedes the real video).
        video_map = selected[1] if selected and first is not None and selected[0] != first else "0:v:0"
        maps = [video_map, "0:a"]
        # Audio filtering replaces implicit FFmpeg maps. Retain the single
        # text subtitle that FFmpeg would otherwise select for Matroska.
        if preserve_implicit_subtitles and audio and not subs and "-sn" not in args and ext.lower() == ".mkv":
            from bot.utils.sub_utils import TEXT_SUB_CODECS

            subtitles = p.get("subtitle_streams") or []
            if len(subtitles) == 1 and subtitles[0].get("codec_name") in TEXT_SUB_CODECS:
                maps.append("0:s:0")
    _MP4_INCOMPAT_EXTRA_SUBS = {
        "ttml", "eia_608", "eia_708", "arib_caption", "jacosub", "sami",
        "realtext", "microdvd", "mpl2", "subviewer", "subviewer1",
    }
    for spec in maps:
        if spec == "0":
            args += ["-map", "0"]
            for flag, kind in ((audio, "a"), (subs, "s")):
                if flag:
                    args += ["-map", f"-0:{kind}?"]
            if ext in MP4:
                args += ["-map", "-0:t?", "-map", "-0:d?"]
        elif ext in MP4 and spec in ("0:t", "0:d", "-0:t", "-0:d"):
            continue
        elif not ((audio and spec == "0:a") or (subs and spec == "0:s")):
            args += ["-map", spec + "?"]
    if audio:
        for st in select(p["audio_streams"], s["audio_lang_filter"], True):
            args += ["-map", f"0:{st['index']}"]
    if subs:
        kept = select(p["subtitle_streams"], s["subtitle_lang_filter"])
        n = 0
        for st in kept:
            codec = st.get("codec_name")
            if ext in MP4 and (codec in BITMAP or codec in _MP4_INCOMPAT_EXTRA_SUBS):
                LOG.warning(
                    "Dropping incompatible MP4 subtitle stream %s (%s)", st["index"], codec
                )
                continue
            args += ["-map", f"0:{st['index']}"]
            if codec in BITMAP:
                args += [f"-c:s:{n}", "copy"]
            elif codec in ("mov_text", "subrip", "srt", "text", "webvtt") or (
                codec in ("ass", "ssa") and ext in MP4
            ):
                args += [f"-c:s:{n}", "mov_text" if ext in MP4 else "srt"]
            n += 1
    return args if "-map" in args else original


def option(a, *keys):
    return next((a[i + 1] for i in reversed(range(len(a) - 1)) if a[i] in keys), "")


def low_rate(p, s):
    h = min(p["width"], p["height"])
    tier = 480 if h <= 480 else 720 if h <= 720 else 1080 if h <= 1080 else 2160
    limit = s["low_bitrate_4k_kbps" if tier == 2160 else f"low_bitrate_{tier}p_kbps"]
    codecs = {"hevc", "av1", "vp9"}
    if s["low_bitrate_codecs"] != "modern_only":
        codecs.add("h264")
    if s["low_bitrate_codecs"] == "any":
        codecs.add("mpeg4")
    return (
        0 < h <= 2160
        and max(p["width"], p["height"]) <= 4096
        and 0 < p["vbitrate_bps"] <= limit * 1000
        and p["vcodec"] in codecs
        and p["pix_fmt"] in ("yuv420p", "yuvj420p")
        and all(x.get("codec_name") == "aac" for x in p["audio_streams"])
    )


def copy_streams(args):
    """Retain maps, metadata and mux options. Decline unknown transformations."""
    start = args.index("-i") + 2
    kept = list(args[:start])
    discard = {
        "-c:v",
        "-codec:v",
        "-vcodec",
        "-c:a",
        "-codec:a",
        "-acodec",
        "-c:s",
        "-c",
        "-codec",
        "-crf",
        "-preset",
        "-pix_fmt",
        "-b:a",
        "-ab",
        "-vbr",
        "-threads",
        "-threads:v",
        "-tune",
        "-q:a",
        "-profile:a",
        "-compression_level",
        "-application",
    }
    i = start
    while i < len(args):
        arg = args[i]
        if arg in ("-y", "-sn", "-dn", "-hide_banner", "-nostdin"):
            kept.append(arg)
            i += 1
            continue
        if i + 1 >= len(args):
            return None
        if arg in (
            "-map",
            "-map_metadata",
            "-map_chapters",
            "-movflags",
            "-f",
            "-max_muxing_queue_size",
        ) or arg.startswith(("-metadata", "-disposition")):
            kept.extend(args[i : i + 2])
        elif arg not in discard:
            return None
        i += 2
    if "-map" not in kept:
        kept += ["-map", "0:V:0", "-map", "0:a?"]
    return kept + ["-c", "copy"]


def _explicit_single_video(args, profile):
    """Resolve only an unambiguous, positive source-0 video mapping."""
    if "-vn" in args:
        return None
    raw = profile.get("streams")
    raw = raw if isinstance(raw, (list, tuple)) else []
    videos = [st for st in raw if isinstance(st, dict) and st.get("codec_type") == "video"]
    if not videos:
        videos = [st for st in (profile.get("video_streams") or ()) if isinstance(st, dict)]
    if not raw:
        raw = videos + list(profile.get("audio_streams") or ()) + list(profile.get("subtitle_streams") or ())
    by_index = {str(st.get("index")): st for st in raw if isinstance(st, dict) and st.get("index") is not None}

    def picture(st):
        disp = st.get("disposition")
        return isinstance(disp, dict) and disp.get("attached_pic") in (1, "1")

    visual = [st for st in videos if not picture(st)]
    selected = []
    for i, token in enumerate(args[:-1]):
        if token != "-map":
            continue
        spec = str(args[i + 1]).rstrip("?")
        match = re.fullmatch(r"0:([vV])(?::([0-9]+))?", spec)
        if match:
            candidates = videos if match.group(1) == "v" else visual
            ordinal = match.group(2)
            if ordinal is None:
                if len(candidates) != 1:
                    return None
                stream = candidates[0]
            else:
                try:
                    stream = candidates[int(ordinal)]
                except (IndexError, ValueError):
                    return None
        elif re.fullmatch(r"0:[0-9]+", spec):
            stream = by_index.get(spec[2:])
            if stream is None:
                return None
            if stream not in videos:
                continue
        elif re.fullmatch(r"-?[0-9]+:[astd](?::[0-9]+)?", spec):
            continue
        else:
            # Do not guess for map-all, negative video, graphs or other inputs.
            return None
        if picture(stream):
            return None
        selected.append((stream, spec))
    return selected[0] if len(selected) == 1 else None


def _implicit_source_video(args, profile):
    """Recognize unambiguous automatic selections without guessing on ties."""
    if any(flag in args for flag in ("-map", "-vn", "-filter_complex")) or args.count("-i") != 1:
        return None
    videos = [
        st for st in (profile.get("video_streams") or ())
        if isinstance(st, dict) and (st.get("disposition") or {}).get("attached_pic") not in (1, "1")
    ]
    if not videos:
        return None
    defaults = [st for st in videos if (st.get("disposition") or {}).get("default") in (1, "1")]
    if len(videos) == 1:
        stream = videos[0]
    elif len(defaults) == 1:
        stream = defaults[0]
    elif defaults:
        return None
    else:
        areas = []
        for st in videos:
            try:
                width, height = int(st["width"]), int(st["height"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return None
            if min(width, height) <= 0:
                return None
            areas.append(width * height)
        largest = max(areas)
        if areas.count(largest) != 1:
            return None
        stream = videos[areas.index(largest)]
    index = str(stream.get("index"))
    return (stream, "0:" + index) if re.fullmatch(r"[0-9]+", index) else None


def _alternate_video_profile(args, profile):
    selection = _explicit_single_video(args, profile) if "-map" in args else _implicit_source_video(args, profile)
    if selection is None:
        return None
    stream, spec = selection
    primary = next(iter(profile.get("video_streams") or ()), None)
    if stream is primary or stream == primary:
        return None
    # Derive display geometry, rotation, color tags and frame rate from the
    # selected raw stream, without changing the caller's complete track list.
    selected = parse_ffprobe_payload(
        {"format": profile.get("format") or {}, "streams": [dict(stream, codec_type="video")]},
        str(profile.get("path") or ""),
    )
    return selected, spec



def _early_fps_for_downscale(vf, profile, stream):
    """Only reorder a simple spatial downscale with a small, known source frame."""
    w, h = profile.get("width"), profile.get("height")
    if (
        type(w) is not int or type(h) is not int or min(w, h) <= 0
        or w * h > 1920 * 1080
        or profile.get("rotation") != 0
        or stream.get("pix_fmt") != "yuv420p"
        or stream.get("field_order") != "progressive"
        or stream.get("sample_aspect_ratio") != "1:1"
    ):
        return False
    # Placing fps first means it buffers source-size instead of scaled
    # frames. Bound that cost to 8-bit <=1080p input; do not reorder any
    # time-dependent, multi-filter, or uncertain scale expression.
    match = re.fullmatch(
        r"scale=(-2|[1-9][0-9]{0,4}):(-2|[1-9][0-9]{0,4}|'min\([1-9][0-9]{0,4},ih\)')"
        r"(?::flags=(?:lanczos|bicubic|bilinear|fast_bilinear))?",
        vf,
    )
    if not match:
        return False
    width, height = match.groups()
    if height.startswith("'min("):
        height = height[5:].split(",", 1)[0]
    tw, th = int(width), int(height)
    if tw == -2 and th > 0:
        return th < h
    if th == -2 and tw > 0:
        return tw < w
    return 0 < tw <= w and 0 < th <= h and (tw < w or th < h)


def transform(cmd, out, p, s, info):
    pos = cmd.index(out)
    a = cmd[:pos]
    ext = Path(out).suffix.lower()
    a = tracks(a, p, s, ext, audio_selected=info.get("audio_selected", False))
    alternate = _alternate_video_profile(a, p)
    visual_profile = alternate[0] if alternate is not None else p
    v = next(
        (
            v
            for v in visual_profile["video_streams"]
            if not (v.get("disposition") or {}).get("attached_pic")
        ),
        {},
    )
    fps = visual_profile["fps"]
    codec = option(a, "-c:v", "-codec:v", "-vcodec", "-c", "-codec")
    vf = option(a, "-vf", "-filter:v")
    filters = []
    if codec != "copy":
        if info.get("interlaced") and not any(x in vf for x in ("yadif", "bwdif")):
            filters.append("bwdif=mode=0:parity=-1:deint=1")
        if s["auto_rotation_fix"] and "-noautorotate" not in a:
            # FFmpeg already autorotates and inverts SAR for quarter turns.
            sar_filters: list[str] = []
            if (
                v.get("sample_aspect_ratio") not in (None, "0:1", "1:1", "N/A")
                and "setsar" not in vf
            ):
                sar_filters = ["scale=trunc(iw*sar/2)*2:trunc(ih/2)*2", "setsar=1"]
            if (visual_profile["rotation"] % 180 or sar_filters) and "scale=" in vf:
                vf = re.sub(
                    r"scale=(\d+):(\d+)(?=,|$)",
                    lambda m: (
                        f"scale={min(map(int, m.groups()))}:-2"
                        if visual_profile["height"] > visual_profile["width"]
                        else f"scale=-2:{min(map(int, m.groups()))}"
                    ),
                    vf,
                )
            if sar_filters:
                # Insert SAR normalization AFTER any leading crop= filter and BEFORE target scale=.
                if vf:
                    from bot.utils.video_filters import _split_top_level_commas

                    parts = _split_top_level_commas(vf)
                    insert_at = 0
                    for idx_p, seg in enumerate(parts):
                        if seg.strip().lower().startswith("crop="):
                            insert_at = idx_p + 1
                    parts[insert_at:insert_at] = sar_filters
                    vf = ",".join(parts)
                else:
                    filters += sar_filters
        if vf:
            filters.append(vf)
        if (
            s["smart_fps_cap"]
            and fps > s["smart_fps_max"]
            and "-r" not in a
            and "fps=" not in vf
        ):
            fps = s["smart_fps_max"]
            cap = f"fps={fps}"
            if (
                codec in ("libx264", "libx265")
                and "-hwaccel" not in a
                and filters == [vf]
                and _early_fps_for_downscale(vf, visual_profile, v)
            ):
                filters.insert(0, cap)
            else:
                filters.append(cap)
        if filters:
            for key in ("-vf", "-filter:v"):
                if key in a:
                    a[a.index(key) + 1] = ",".join(filters)
                    break
            else:
                a += ["-vf", ",".join(filters)]
        if s["preserve_color_tags"] and "tonemap" not in vf and "colorspace=" not in vf:
            for field, flag in (
                ("color_primaries", "-color_primaries"),
                ("color_transfer", "-color_trc"),
                ("color_space", "-colorspace"),
                ("color_range", "-color_range"),
            ):
                val = v.get(field)
                if (
                    val
                    and val not in ("unknown", "unspecified", "reserved", "N/A")
                    and not any(x == flag or x.startswith(flag + ":") for x in a)
                    and val in COLOR_VALUES[field]
                ):
                    a += [flag, val]
        if (
            s["content_classifier_mode"] == "auto_tune"
            and codec == "libx265"
            and (
                info.get("category", "general") != "general"
                or "general" in s.get("classifier_overrides", {})
            )
            and "-tune" not in a
        ):
            category = info.get("category", "general")
            profile = s.get("classifier_overrides", {}).get(category, {})
            _, aq, db = RULES.get(category, RULES["general"])
            aq = profile.get("aq_mode", aq)
            db = str(profile.get("deblock", db))
            if "," not in db:
                db += "," + db
            if "-x265-params" in a:
                p_idx = a.index("-x265-params")
                if p_idx + 1 < len(a):
                    from bot.workers.encoders.encode_cmd import _merge_colon_params

                    merged_x265, _ = _merge_colon_params(
                        str(a[p_idx + 1]), [("aq-mode", str(aq)), ("deblock", db)]
                    )
                    a[p_idx + 1] = merged_x265
            else:
                a += ["-x265-params", f"aq-mode={aq}:deblock={db}"]
        if (
            s["content_classifier_mode"] == "auto_tune"
            and not info.get("explicit_preset")
            and "-pass" not in a
            and "-b:v" not in a
        ):
            delta = (
                s.get("classifier_overrides", {})
                .get(info.get("category"), {})
                .get("crf_delta", 0)
            )
            quality = _extract_numeric_crf(a)
            if delta and quality and quality[0] == "-crf":
                quality_codec = option(
                    a, "-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0", "-c", "-codec"
                )
                ceiling = software_crf_upper_bound(quality_codec)
                a = replace_crf_in_command(a, max(0, min(ceiling, quality[1] + delta)))
        if (
            s["smart_low_bitrate_bypass"]
            and alternate is None
            and low_rate(p, s)
            and ext in MP4 | {".mkv"}
            and (
                (ext != ".mov" or p["vcodec"] in {"h264", "hevc", "mpeg4"})
                and (ext != ".m4v" or p["vcodec"] in {"h264", "mpeg4"})
            )
            and not filters
            and not any(
                x in a
                for x in (
                    "-af",
                    "-filter:a",
                    "-b:v",
                    "-pass",
                    "-fs",
                    "-ss",
                    "-t",
                    "-to",
                    "-x265-params",
                )
            )
            and "-an" not in a
            and not p["subtitle_streams"]
            and not info.get("trim")
        ):
            copied = copy_streams(a)
            if copied:
                a = copied
                codec = "copy"
                info["bypass_reason"] = "Telegram-safe low bitrate"
    if s["stream_faststart_gop"]:
        if ext in MP4:
            if "-movflags" not in a:
                a += ["-movflags", "+faststart"]
            elif "faststart" not in option(a, "-movflags"):
                a[a.index("-movflags") + 1] += "+faststart"
        if (
            codec != "copy"
            and fps
            and not any(x in a for x in ("-g", "-g:v", "-keyint_min"))
            and "keyint=" not in " ".join(a)
        ):
            a += ["-g", str(max(24, min(300, round(fps * 4))))]
    if info.get("trim"):
        start, end = info["trim"]
        a += ["-ss", str(start), "-t", str(p["duration"] - start - end)]
    return a + cmd[pos:]


async def prepare(cmd, src, out, name, s, info):
    if (
        not enabled(s)
        or not isinstance(cmd, list)
        or out not in cmd
        or cmd.count("-i") != 1
        or "-filter_complex" in cmd
    ):
        return cmd
    p = await probe_media_profile(src)
    d = p["duration"]
    if not p["has_video"]:
        return cmd
    alternate = _alternate_video_profile(cmd, p)
    if s["content_classifier_mode"] != "off" and "category" not in info:
        nsfw_mode = s.get("nsfw_visual_mode", "off")
        scan_options = {}
        if nsfw_mode != "off":
            nsfw_outcome = {"status": "unavailable", "reason": "incomplete", "mode": nsfw_mode}
            info["nsfw_scan"] = nsfw_outcome
            scan_options = {"nsfw_mode": nsfw_mode, "nsfw_outcome": nsfw_outcome}
        try:
            async with asyncio.timeout(20):
                info["category"], info["confidence"] = await detect(
                    src,
                    name,
                    p,
                    s.get("classifier_overrides"),
                    s.get("classifier_visual_probe", True),
                    **scan_options,
                )
        except (OSError, ValueError, RuntimeError, TimeoutError):
            info["category"] = "general"
    if s["auto_deinterlace"] and d:
        video_start, video_duration = visual_track_seek_window(alternate[0] if alternate else p)
        if alternate:
            info.pop("interlaced", None)
        if video_duration > 0:
            try:
                LOG.info("[preflight] Interlace analysis started")
                info["interlaced"] = await sampling.idet(
                    src, video_duration, start_time=video_start,
                    **({"video_map": alternate[1]} if alternate else {}),
                )
            except (ValueError, RuntimeError, OSError) as e:
                LOG.warning("idet skipped: %s", e)
    if (
        s["auto_edge_trim"]
        and alternate is None
        and (
            len(p["video_streams"]) == 1
            or (_explicit_single_video(cmd, p) if "-map" in cmd else _implicit_source_video(cmd, p)) is not None
        )
        and len(p["audio_streams"]) == 1
        and option(cmd, "-c:v", "-codec:v", "-vcodec", "-c", "-codec") != "copy"
        and not any(k in cmd for k in ("-ss", "-t", "-to", "-an"))
    ):
        try:
            LOG.info("[preflight] Edge analysis started")
            trim = await sampling.edges(src, d, s.get("edge_trim_max_pct", 15))
            if any(trim):
                info["trim"] = trim
        except (ValueError, RuntimeError, OSError) as e:
            LOG.warning("Edge probe skipped: %s", e)
    cmd = transform(cmd, out, p, s, info)
    crf = _extract_numeric_crf(cmd)
    if (
        crf
        and crf[0] == "-crf"
        and s["sample_crf_tuner"]
        and alternate is None
        and not info.get("trim")
        and "-b:v" not in cmd
    ):
        try:
            video_start, video_duration = visual_track_seek_window(p)
            LOG.info("[preflight] Sample CRF analysis started")
            delta = await sampling.crf_delta(
                cmd, out, video_duration, p["bitrate_bps"], s, start_time=video_start,
            )
            if delta:
                vcodec_opt = option(cmd, "-c:v", "-codec:v", "-vcodec", "-c:v:0", "-codec:v:0").lower()
                ceiling = 63 if "av1" in vcodec_opt else 51
                cmd = replace_crf_in_command(cmd, max(0, min(ceiling, crf[1] + delta)))
        except (ValueError, RuntimeError, OSError) as e:
            LOG.warning("CRF samples skipped: %s", e)
    if crf:
        info["crf"] = _extract_numeric_crf(cmd)[1]
    LOG.info("Media decisions: %s", info)
    return cmd
