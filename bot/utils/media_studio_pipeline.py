"""Unified Media Studio pipeline: audio EBU R128 profiles, 5.1->stereo dialogue boost, ISO-639 & subtitle hygiene."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from bot.utils import audio_utils, preprocess_studio, sub_utils, track_utils

LOUDNESS_PROFILES: dict[str, dict[str, float] | None] = {
    "passthrough": None,
    "cinema": {"I": -24.0, "LRA": 11.0, "TP": -2.0},
    "streaming": {"I": -14.0, "LRA": 11.0, "TP": -1.0},
    "voice": {"I": -16.0, "LRA": 7.0, "TP": -1.5},
}

DIALOGUE_BOOST_DOWNMIX = (
    "pan=stereo|FL<0.5*FC+0.707*FL+0.35*BL+0.35*SL+0.25*LFE|"
    "FR<0.5*FC+0.707*FR+0.35*BR+0.35*SR+0.25*LFE,alimiter=limit=0.95"
)


@dataclass(frozen=True)
class StudioPlan:
    preprocess: dict[str, Any]
    audio_filters: list[str]
    audio_codec_args: list[str]
    subtitle_args: list[str]
    metadata_args: list[str]
    disposition_args: list[str]
    warnings: list[str]

    def to_ffmpeg_args(self) -> list[str]:
        args: list[str] = []
        vf = self.preprocess.get("video_filters") or []
        if vf:
            args.extend(["-vf", ",".join(vf)])
        if self.audio_filters:
            args.extend(["-af", ",".join(self.audio_filters)])
        args.extend(self.audio_codec_args)
        args.extend(self.subtitle_args)
        args.extend(self.metadata_args)
        args.extend(self.disposition_args)
        return args

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_streams(streams: list[dict[str, Any]] | None, label: str) -> None:
    if streams is None:
        return
    if not isinstance(streams, list):
        raise ValueError(f"{label} must be a list")
    for stream in streams:
        if not isinstance(stream, dict):
            raise ValueError(f"{label} entries must be objects")
        for field in ("tags", "disposition"):
            if stream.get(field) is not None and not isinstance(stream[field], dict):
                raise ValueError(f"{label} {field} must be an object")


def _channel_count(value: Any) -> int:
    # FFprobe can omit channels for an unknown layout. Do not coerce booleans
    # or truncate floating point input into an apparently valid layout.
    if value is None:
        return 0
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 <= value <= 64:
        raise ValueError("channels must be an integer between 0 and 64")
    return value


def build_audio_hygiene_args(
    *,
    loudness_profile: str = "passthrough",
    loudness_stats: dict[str, Any] | None = None,
    channels: int | None = None,
    dialogue_boost_downmix: bool = False,
    audio_streams: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Build (af_filters, metadata_args, disposition_args, warnings) for audio hygiene."""
    prof_name = str(loudness_profile or "passthrough").strip().lower()
    if prof_name not in LOUDNESS_PROFILES:
        raise ValueError(f"Unsupported loudness profile: {loudness_profile!r}")

    af: list[str] = []
    meta_args: list[str] = []
    disp_args: list[str] = []
    warnings: list[str] = []

    _validate_streams(audio_streams, "audio_streams")
    effective_channels = _channel_count(channels)
    if not effective_channels and audio_streams:
        effective_channels = _channel_count(audio_streams[0].get("channels"))
    if dialogue_boost_downmix:
        if effective_channels >= 6:
            af.append(DIALOGUE_BOOST_DOWNMIX)
        elif effective_channels > 0:
            warnings.append(
                f"Dialogue-boost downmix skipped for {effective_channels}ch input (requires >= 6ch surround)"
            )

    target = LOUDNESS_PROFILES[prof_name]
    if target is not None:
        if isinstance(loudness_stats, dict) and loudness_stats:
            ln_filter = audio_utils.build_loudnorm_filter(
                loudness_stats,
                target_i=target["I"],
                target_lra=target["LRA"],
                target_tp=target["TP"],
            )
        else:
            ln_filter = (
                f"loudnorm=I={target['I']:.1f}:LRA={target['LRA']:.1f}"
                f":TP={target['TP']:.1f}:print_format=summary"
            )
        af.append(ln_filter)
        # FFmpeg loudnorm can emit non-finite samples on very short silent
        # clips. Preserve all finite samples and silence only invalid ones.
        af.append("aeval='if(isnan(val(ch))+isinf(val(ch)),0,val(ch))':channel_layout=same")

    if audio_streams:
        default_assigned = False
        for idx, st in enumerate(audio_streams):
            tags = st.get("tags") or {}
            raw_lang = tags.get("language") or st.get("language") or ""
            canon = track_utils.normalize_lang_code(raw_lang, preserve_unknown=True)
            if canon:
                meta_args.extend([f"-metadata:s:a:{idx}", f"language={canon}"])
            disp = st.get("disposition") or {}
            is_default = bool(disp.get("default"))
            if is_default and not default_assigned:
                disp_args.extend([f"-disposition:a:{idx}", "default"])
                default_assigned = True
            elif is_default and default_assigned:
                disp_args.extend([f"-disposition:a:{idx}", "0"])
        if not default_assigned and audio_streams:
            disp_args.extend(["-disposition:a:0", "default"])

    return af, meta_args, disp_args, warnings


def build_subtitle_hygiene_args(
    subtitle_streams: list[dict[str, Any]] | None,
    *,
    container: str = "mkv",
    preserve_subtitles: bool = False,
    burn_subtitles: bool = False,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Build container-safe subtitle codec, ISO-639 language, and default/forced flag args."""
    cont = str(container or "mkv").strip().lower().lstrip(".")
    sub_args: list[str] = []
    meta_args: list[str] = []
    disp_args: list[str] = []
    warnings: list[str] = []
    _validate_streams(subtitle_streams, "subtitle_streams")
    if not subtitle_streams:
        return sub_args, meta_args, disp_args, warnings

    has_bitmap = False
    has_text = False
    for idx, st in enumerate(subtitle_streams):
        codec_name = str(st.get("codec_name") or "").strip().lower()
        kind = sub_utils.classify_subtitle_codec(codec_name)
        if kind == "bitmap":
            has_bitmap = True
        elif kind == "text":
            has_text = True
        tags = st.get("tags") or {}
        raw_lang = tags.get("language") or st.get("language") or ""
        canon = track_utils.normalize_lang_code(raw_lang, preserve_unknown=True)
        if canon:
            meta_args.extend([f"-metadata:s:s:{idx}", f"language={canon}"])
        disp = st.get("disposition") or {}
        flags: list[str] = []
        if disp.get("forced"):
            flags.append("forced")
        if disp.get("default") and idx == 0:
            flags.append("default")
        disp_args.extend([f"-disposition:s:{idx}", "+".join(flags) if flags else "0"])

    if cont in ("mp4", "m4v", "mov"):
        if has_bitmap:
            if burn_subtitles or preserve_subtitles:
                warnings.append(
                    "Bitmap subtitles detected for MP4; -sn suppressed because subtitle burn-in/preservation is active"
                )
                # mov_text cannot encode bitmap tracks, including a mix
                # of bitmap and text. Do not silently override explicit maps.
                warnings.append("Use MKV or select only text subtitle tracks for MP4")
                meta_args.clear()
                disp_args.clear()
            else:
                # Never emit conflicting -metadata:s:s:* / -disposition:s:* alongside -sn
                sub_args.extend(["-sn"])
                meta_args.clear()
                disp_args.clear()
                warnings.append("Bitmap subtitles omitted because MP4 does not support them safely")
        elif has_text:
            if burn_subtitles:
                meta_args.clear()
                disp_args.clear()
            else:
                sub_args.extend(["-c:s", "mov_text"])
    else:
        if burn_subtitles:
            meta_args.clear()
            disp_args.clear()
        else:
            sub_args.extend(["-c:s", "copy"])
    return sub_args, meta_args, disp_args, warnings


def build_studio_plan(
    *,
    profile: dict[str, Any] | None = None,
    container: str = "mkv",
    hdr_mode: str = "off",
    denoise_preset: str = "off",
    auto_deinterlace: bool = False,
    interlaced_detected: bool = False,
    deinterlace_filter: str = "bwdif",
    scale_filter: str | None = None,
    loudness_profile: str = "passthrough",
    dialogue_boost_downmix: bool = False,
    channels: int | None = None,
    audio_streams: list[dict[str, Any]] | None = None,
    subtitle_streams: list[dict[str, Any]] | None = None,
    hygiene_tags: bool = False,
    preserve_subtitles: bool = False,
    burn_subtitles: bool = False,
    available_filters: frozenset[str] | None = None,
    stereo_mode: str = "off",
    loudness_mode: str = "off",
) -> StudioPlan:
    """Assemble full video + audio + subtitle studio plan (no-op when options are off)."""
    _validate_streams(audio_streams, "audio_streams")
    _validate_streams(subtitle_streams, "subtitle_streams")
    inferred_channels = _channel_count(channels)
    if not inferred_channels and audio_streams:
        inferred_channels = _channel_count(audio_streams[0].get("channels"))
    pp = preprocess_studio.plan_preprocessing(
        profile,
        hdr_mode=hdr_mode,
        denoise_preset=denoise_preset,
        auto_deinterlace=auto_deinterlace,
        interlaced_detected=interlaced_detected,
        deinterlace_filter=deinterlace_filter,
        scale_filter=scale_filter,
        available_filters=available_filters,
    )
    af, a_meta, a_disp, a_warn = build_audio_hygiene_args(
        loudness_profile=loudness_profile if loudness_mode == "off" else "passthrough",
        channels=inferred_channels,
        dialogue_boost_downmix=dialogue_boost_downmix and stereo_mode == "off",
        audio_streams=audio_streams if hygiene_tags else None,
    )
    polish = audio_utils.build_studio_audio_filters(stereo_mode, loudness_mode, audio_streams)
    af = [*polish, *af]
    sub_args, s_meta, s_disp, s_warn = build_subtitle_hygiene_args(
        subtitle_streams if hygiene_tags else None,
        container=container,
        preserve_subtitles=preserve_subtitles,
        burn_subtitles=burn_subtitles,
    )
    audio_codec_args = ["-c:a", "aac", "-b:a", "192k"] if af else []
    return StudioPlan(
        preprocess=pp.to_dict(),
        audio_filters=af,
        audio_codec_args=audio_codec_args,
        subtitle_args=sub_args,
        metadata_args=a_meta + s_meta,
        disposition_args=a_disp + s_disp,
        warnings=[*pp.warnings, *a_warn, *s_warn],
    )
