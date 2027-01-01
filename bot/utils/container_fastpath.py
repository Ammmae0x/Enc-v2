"""Conservative Telegram MP4 admission for an already compatible video track."""

import math
import re
from pathlib import Path

from bot.workers.encoders.encode_fallback import maybe_prepare_smart_remux

# Options with unambiguous stream-selection and codec semantics in a one-input recipe.
_OPTIONS = {
    "-i", "-map", "-c:v", "-vcodec", "-codec:v", "-c:a", "-acodec",
    "-codec:a", "-codec:s", "-c:s", "-b:a", "-ac", "-ar", "-crf", "-preset",
    "-pix_fmt", "-movflags", "-threads", "-threads:v", "-threads:a",
    "-filter_threads", "-filter_complex_threads", "-loglevel", "-map_metadata",
    "-map_chapters", "-metadata", "-disposition:a", "-disposition:s",
}
_SWITCHES = {"-an", "-sn", "-dn", "-hide_banner", "-nostdin", "-y", "-nostats"}


def _selected_audio(maps, video, audio, *, disabled):
    """Resolve only well-understood one-input audio maps; otherwise decline."""
    if disabled:
        return []
    if not maps:
        return audio if len(audio) <= 1 else None

    by_index = {str(stream["index"]): stream for stream in audio if "index" in stream}
    selected = []
    for mapping in maps:
        optional = mapping.endswith("?")
        spec = mapping[2:].removesuffix("?")
        if spec in ("v", "v:0", "V:0", str(video[0].get("index"))):
            continue
        if spec == "a":
            if not audio and not optional:
                return None
            selected.extend(audio)
        elif spec.startswith("a:"):
            ordinal = int(spec[2:])
            if ordinal < len(audio):
                selected.append(audio[ordinal])
            elif not optional:
                return None
        elif spec in by_index:
            selected.append(by_index[spec])
        elif not optional:
            return None
    if len({stream.get("index") for stream in selected}) != len(selected):
        return None
    return selected


def prepare_container_fastpath(cmd, profile, *, source, output, max_ratio=1.0):
    original = cmd
    if isinstance(cmd, list) and len(cmd) > 1 and cmd[-1] == "-y":
        cmd = [cmd[0], "-y", *cmd[1:-1]]
    if (
        not isinstance(cmd, list) or len(cmd) < 5 or cmd[-1] != output
        or Path(cmd[0]).name != "ffmpeg" or not str(output).lower().endswith(".mp4")
        or cmd.count("-i") != 1 or cmd[cmd.index("-i") + 1] != source
    ):
        return original, False, ""

    video = profile.get("video_streams") or []
    audio = profile.get("audio_streams") or []
    if (
        len(video) != 1 or len(audio) > 2 or profile.get("subtitle_streams")
        or len(profile.get("streams") or []) != len(video) + len(audio)
        or profile.get("vcodec") != "h264" or profile.get("pix_fmt") != "yuv420p"
        or profile.get("rotation") or profile.get("hdr")
        or profile.get("color_transfer") in ("smpte2084", "arib-std-b67")
        or not 0 < (profile.get("width") or 0) <= 1920
        or not 0 < (profile.get("height") or 0) <= 1080
        or not 0 < (profile.get("fps") or 0) <= 60
        or any(stream.get("disposition", {}).get("attached_pic") for stream in video)
    ):
        return original, False, ""

    pairs = []
    i = 1
    while i < len(cmd) - 1:
        flag = cmd[i]
        if flag in _SWITCHES:
            pairs.append((flag, None))
            i += 1
        elif flag in _OPTIONS and i + 1 < len(cmd) - 1:
            pairs.append((flag, cmd[i + 1]))
            i += 2
        else:
            return original, False, ""
    if any(v != "1" for k, v in pairs if k.startswith(("-threads", "-filter_threads", "-filter_complex_threads"))):
        return original, False, ""
    maps = [value for flag, value in pairs if flag == "-map"]
    if maps and (
        sum(m in ("0:v", "0:v:0", "0:V:0", f"0:{video[0].get('index')}") for m in maps) != 1
        or len(maps) != len(set(maps))
        or any(not re.fullmatch(r"0:(?:[vVas](?::\d+)?|\d+)\??", m) for m in maps)
        or sum(m.startswith(("0:v", "0:V")) or m == f"0:{video[0].get('index')}" for m in maps) != 1
    ):
        return original, False, ""
    # Flash-free progressive MP4. Keep existing flags only if they request faststart.
    if any(v != "+faststart" for k, v in pairs if k == "-movflags"):
        return original, False, ""
    ac = [v for k, v in pairs if k in ("-c:a", "-codec:a", "-acodec")]
    vc = [v for k, v in pairs if k in ("-c:v", "-codec:v", "-vcodec")]
    if len(vc) != 1 or len(ac) > 1 or (ac and ac[0] not in ("aac", "copy")):
        return original, False, ""
    # An implicit video selection is safe on a proven single-video source.
    if any(p in ("-an", "-sn") for p in cmd[:cmd.index("-i")]):
        return original, False, ""
    audio = _selected_audio(maps, video, audio, disabled="-an" in cmd)
    if audio is None or len(audio) > 2:
        return original, False, ""
    channel_counts = [value for flag, value in pairs if flag == "-ac"]
    if channel_counts and (len(channel_counts) != 1 or channel_counts[0] not in ("1", "2")):
        return original, False, ""
    copying_audio = ac == ["copy"]
    # The fast path must never silently replace an explicit lossless copy
    # with lossy AAC, or force a mono/stereo conversion not requested.
    if copying_audio and audio and (
        channel_counts or any(flag == "-ar" for flag, _ in pairs)
        or any(stream.get("codec_name") != "aac" or stream.get("channels") not in (1, 2)
               for stream in audio)
    ):
        return original, False, ""
    if not copying_audio and not channel_counts and any(
        stream.get("channels") not in (1, 2) for stream in audio
    ):
        return original, False, ""
    transcode = bool(audio and not copying_audio)
    duration = profile.get("duration") or 0
    source_bytes = profile.get("size_bytes") or 0
    video_bps = profile.get("vbitrate_bps") or profile.get("bitrate_bps") or 0
    if not (0 < duration <= 4 * 3600 and 0 < source_bytes <= 2_000_000_000 and video_bps > 0):
        return original, False, ""
    audio_rates = [v for k, v in pairs if k == "-b:a"]
    rate = 192_000
    if audio_rates:
        if len(audio_rates) != 1 or not re.fullmatch(r"[1-9]\d{1,2}k", audio_rates[0]):
            return original, False, ""
        rate = int(audio_rates[0][:-1]) * 1000
    stream_rates = [
        int(stream["bit_rate"]) if str(stream.get("bit_rate", "")).isdigit() else 0
        for stream in audio
    ]
    audio_bps = len(audio) * rate if transcode else sum(stream_rates)
    if not transcode and audio and not all(stream_rates):
        audio_bps = max(audio_bps, source_bytes * 8 / duration - video_bps)
    projected = (video_bps + audio_bps) * duration / 8 * 1.04
    if not math.isfinite(projected) or projected > min(2_000_000_000, source_bytes * max_ratio):
        return original, False, ""
    planned, enabled, note = maybe_prepare_smart_remux(cmd, profile)
    if not enabled:
        return original, False, ""
    if transcode:
        if not ac:
            planned[-1:-1] = ["-c:a", "aac"]
        if not audio_rates:
            planned[-1:-1] = ["-b:a", "192k"]
    if "-movflags" not in planned:
        planned[-1:-1] = ["-movflags", "+faststart"]
    planned[1:1] = ["-filter_threads", "1", "-filter_complex_threads", "1"]
    input_pos = planned.index("-i")
    planned[input_pos:input_pos] = ["-threads", "1"]
    if transcode:
        planned[-1:-1] = ["-threads:a", "1"]
    return planned, True, note + (" · AAC compatibility" if transcode else " · MP4 faststart")
