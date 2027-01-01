"""Opt-in offline English STT Auto-Sub wrapper around scripts/transcribe_video.py."""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from bot import LOGS
from bot.utils.file_io import advise_clean_file_cache as _advise_source_cache
from bot.utils.file_io import await_worker_completion, file_io
from bot.utils.sample_utils import run_subprocess_exec
from bot.utils.sub_utils import build_text_sub_filter, classify_subtitle_codec

VALID_AUTO_SUB_MODES = frozenset({"off", "soft", "hard"})
_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "transcribe_video.py"
_MP4_EXTS = frozenset({".mp4", ".m4v", ".mov"})


def normalize_auto_sub_mode(value: Any) -> str:
    """Normalize auto-sub mode to 'off', 'soft', or 'hard'."""
    if value is None or isinstance(value, bool):
        return "off"
    low = str(value).strip().lower()
    if low in ("soft", "softsub", "srt", "mux"):
        return "soft"
    if low in ("hard", "hardsub", "burn", "burnin"):
        return "hard"
    return "off"


def resolve_effective_auto_sub_mode(
    policies: dict[str, Any] | None = None,
    job_meta: dict[str, Any] | None = None,
) -> str:
    """Prefer per-job auto_sub_mode override over global studio_auto_sub_mode setting."""
    if isinstance(job_meta, dict) and job_meta.get("auto_sub_mode") is not None:
        return normalize_auto_sub_mode(job_meta.get("auto_sub_mode"))
    if isinstance(policies, dict):
        return normalize_auto_sub_mode(policies.get("studio_auto_sub_mode", "off"))
    return "off"


def describe_auto_sub_effective(
    policies: dict[str, Any] | None = None,
    job_meta: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Small, sanitized policy evidence even when no STT work is requested."""
    mode = resolve_effective_auto_sub_mode(policies, job_meta)
    if isinstance(job_meta, dict) and job_meta.get("auto_sub_mode") is not None:
        origin = "job"
    elif isinstance(policies, dict) and "studio_auto_sub_mode" in policies:
        origin = "global"
    else:
        origin = "default"
    effective = {"mode": mode, "origin": origin}
    if mode != "off":
        effective["profile"] = resolve_auto_sub_profile(job_meta)
    return effective


def has_audio_stream(profile: dict[str, Any] | None) -> bool:
    """Return True if the probed media profile contains at least one audio stream."""
    if not isinstance(profile, dict):
        return False
    for key in ("audio_streams", "audio_tracks"):
        items = profile.get(key)
        if isinstance(items, list) and len(items) > 0:
            return True
    streams = profile.get("streams")
    if isinstance(streams, list):
        return any(
            isinstance(s, dict) and str(s.get("codec_type") or "").lower() == "audio"
            for s in streams
        )
    return False


def resolve_auto_sub_profile(job_meta: dict[str, Any] | None = None) -> str:
    value = job_meta.get("auto_sub_profile") if isinstance(job_meta, dict) else None
    return value if value in ("low_ram", "ultra_low_ram") else "standard"


def resolve_stt_config(model_profile: str = "standard") -> dict[str, Any]:
    """Read optional local STT CLI configuration from environment/config without network calls."""
    from bot.config import conf

    backend = str(
        os.environ.get("AUTOSUB_BACKEND")
        or getattr(conf, "AUTOSUB_BACKEND", "faster-whisper")
        or "faster-whisper"
    ).strip().lower()
    if backend not in ("faster-whisper", "whispercpp"):
        backend = "faster-whisper"
    model = str(
        os.environ.get("AUTOSUB_MODEL")
        or getattr(conf, "AUTOSUB_MODEL", "")
        or ""
    ).strip()
    whisper_cli = str(
        os.environ.get("AUTOSUB_WHISPER_CLI")
        or getattr(conf, "AUTOSUB_WHISPER_CLI", "")
        or ""
    ).strip()
    vad_model = str(
        os.environ.get("AUTOSUB_VAD_MODEL")
        or getattr(conf, "AUTOSUB_VAD_MODEL", "")
        or ""
    ).strip()
    raw_mem = os.environ.get("AUTOSUB_MEMORY_MIB") or getattr(conf, "AUTOSUB_MEMORY_MIB", 512)
    try:
        memory_mib = max(128, min(2048, int(raw_mem or 512)))
    except (TypeError, ValueError):
        memory_mib = 512
    raw_max_dur = os.environ.get("AUTOSUB_MAX_DURATION") or getattr(conf, "AUTOSUB_MAX_DURATION", 14400)
    try:
        max_duration = max(1, min(14400, int(raw_max_dur or 14400)))
    except (TypeError, ValueError):
        max_duration = 14400
    native_threads = 1
    if model_profile == "low_ram":
        # Independent, explicitly selected smaller model; never fall back to
        # the standard model or increase an operator's configured worker cap.
        backend = "faster-whisper"
        model = str(os.environ.get("AUTOSUB_LOW_RAM_MODEL") or "").strip()
        memory_mib = min(memory_mib, 416)
    elif model_profile == "ultra_low_ram":
        # An independently selected quantized native Tiny.en backend with
        # measured smaller worker RSS; the supervisor reserve is unchanged.
        backend = "whispercpp"
        model = str(os.environ.get("AUTOSUB_ULTRA_MODEL") or "").strip()
        whisper_cli = str(os.environ.get("AUTOSUB_ULTRA_WHISPER_CLI") or "").strip()
        vad_model = str(os.environ.get("AUTOSUB_ULTRA_VAD_MODEL") or "").strip()
        memory_mib = min(memory_mib, 256)
        native_threads = 2
    return {
        "backend": backend,
        "model": model,
        "model_profile": model_profile,
        "whisper_cli": whisper_cli,
        "vad_model": vad_model,
        "memory_mib": memory_mib,
        "max_duration": max_duration,
        "native_threads": native_threads,
        # Explicit operator opt-in only; no change to model or ordinary jobs.
        "staged_vad_requested": (model_profile == "low_ram"
                                 and os.environ.get("AUTOSUB_LOW_RAM_STAGED_VAD") == "1"),
    }


def _select_stt_profile(cfg: dict[str, Any]) -> str:
    # The model profile controls worker memory, not automatic accuracy loss.
    # Preserve the established accurate plan unless a validated alternate
    # profile was explicitly selected by the caller (short CT plan, etc.).
    return str(cfg.get("profile") or "accurate")


def _build_transcribe_argv(
    video_path: str,
    out_dir: str,
    cfg: dict[str, Any],
    *,
    preflight: bool = False,
) -> list[str]:
    stt_profile = _select_stt_profile(cfg)
    argv = [
        sys.executable,
        str(_SCRIPT_PATH),
        str(video_path),
        "--model",
        str(cfg["model"]),
        "--backend",
        str(cfg["backend"]),
        "--output-dir",
        str(out_dir),
        # Preserve the default accurate beam, independent of model RAM profile.
        # Explicit bounded alternative plans are passed through unchanged.
        "--profile",
        stt_profile,
        "--memory-mib",
        str(cfg["memory_mib"]),
        "--max-duration",
        str(cfg["max_duration"]),
    ]
    if cfg["backend"] == "whispercpp":
        argv.extend(
            [
                "--whisper-cli",
                str(cfg["whisper_cli"]),
                "--vad-model",
                str(cfg["vad_model"]),
            ]
        )
        if cfg.get("native_threads") == 2:
            argv.extend(["--native-threads", "2"])
    if cfg.get("staged_pcm"):
        argv.extend(["--staged-pcm", "--staging-reserve-mib", str(cfg["staging_reserve_mib"])])
        if (cfg.get("staged_vad") is True and cfg.get("model_profile") == "low_ram"
                and cfg["backend"] == "faster-whisper"):
            argv.append("--staged-vad")
    if preflight:
        argv.append("--preflight")
    elif cfg.get("model_profile") in ("low_ram", "ultra_low_ram"):
        argv.append("--stage-memory")
    return argv



_STAGE_MEMORY_PHASES = (
    "startup_or_unknown", "probe", "audio_preparation", "vad_preparation", "model_load",
    "recognition", "recognition_and_decode", "finalize", "transition",
)


def _log_stage_memory(stdout: str | None) -> None:
    """Log only bounded, known numeric telemetry from a successful local worker."""
    if not isinstance(stdout, str) or len(stdout) > 8192:
        return
    try:
        report = json.loads(stdout)
    except (ValueError, RecursionError):
        return
    rows = report.get("sampled_stage_memory") if isinstance(report, dict) else None
    if not isinstance(rows, dict):
        return

    def valid_number(value: Any) -> bool:
        # Bounds also avoid float conversion overflow for arbitrary JSON integers.
        return type(value) in (int, float) and 0 <= value <= 1e9

    parts = []
    for phase in _STAGE_MEMORY_PHASES:
        row = rows.get(phase)
        if not isinstance(row, dict):
            continue
        peak = row.get("sampled_tree_peak_mib")
        headroom = row.get("minimum_raw_headroom_mib")
        samples = row.get("samples")
        if (not valid_number(peak)
                or (headroom is not None and not valid_number(headroom))
                or type(samples) is not int or not 1 <= samples <= 1_000_000):
            continue
        raw = "unknown" if headroom is None else f"{headroom:.1f}"
        parts.append(f"{phase}: peak={peak:.1f} MiB raw_headroom={raw} samples={samples}")
    if parts:
        LOGS.info("[autosub] Sampled stage memory | %s", " | ".join(parts))


def _output_index(cmd: list[str], output_path: str) -> int | None:
    matches = [i for i, tok in enumerate(cmd) if str(tok) == str(output_path)]
    return matches[0] if output_path and len(matches) == 1 else None


def _mapped_subtitle_streams(
    output_opts: list[str], src_profile: dict[str, Any] | None,
) -> list[dict[str, Any] | None]:
    """Resolve the existing subtitle mappings in FFmpeg output order."""
    maps: list[str] = []
    for i, tok in enumerate(output_opts):
        if tok == "-map" and i + 1 < len(output_opts):
            maps.append(str(output_opts[i + 1]))
        elif str(tok).startswith("-map="):
            maps.append(str(tok).split("=", 1)[1])
    if "-sn" in output_opts:
        return []
    subtitles = None
    if isinstance(src_profile, dict):
        subtitles = src_profile.get("subtitle_streams")
        if not isinstance(subtitles, list):
            streams = src_profile.get("streams")
            subtitles = [
                stream for stream in streams
                if isinstance(stream, dict) and stream.get("codec_type") == "subtitle"
            ] if isinstance(streams, list) else None
    absolute_indices = {
        str(stream["index"]): index
        for index, stream in enumerate(subtitles or [])
        if isinstance(stream, dict) and stream.get("index") is not None
    }

    selected: list[tuple[int, int]] = []
    for spec in maps:
        spec = spec.lower().removesuffix("?")
        negative = spec.startswith("-")
        source, _, selector = spec.removeprefix("-").partition(":")
        if not source.isdecimal():
            continue
        input_idx = int(source)
        all_subtitles = selector in ("", "s")
        if negative and all_subtitles:
            selected = [mapping for mapping in selected if mapping[0] != input_idx]
            continue
        if all_subtitles:
            count = len(subtitles) if input_idx == 0 and subtitles is not None else int(selector == "s")
            indices = range(count)
        elif selector.startswith("s:") and selector[2:].isdecimal():
            index = int(selector[2:])
            if input_idx == 0 and subtitles is not None and index >= len(subtitles):
                continue
            indices = (index,)
        elif input_idx == 0 and selector in absolute_indices:
            indices = (absolute_indices[selector],)
        else:
            continue
        if negative:
            selected = [mapping for mapping in selected if mapping[0] != input_idx or mapping[1] not in indices]
        else:
            selected.extend((input_idx, index) for index in indices)
    return [
        subtitles[index] if input_idx == 0 and subtitles is not None and index < len(subtitles) else None
        for input_idx, index in selected
    ]


def _count_mapped_subtitle_streams(output_opts: list[str], src_profile: dict[str, Any] | None) -> int:
    return len(_mapped_subtitle_streams(output_opts, src_profile))


def build_softsub_mux_args(
    cmd: list[str],
    srt_path: str,
    output_path: str,
    *,
    src_profile: dict[str, Any] | None = None,
) -> list[str]:
    """Inject an external English SRT as a soft subtitle stream without re-encoding video."""
    if not isinstance(cmd, list) or not srt_path or not output_path:
        return cmd
    out_idx = _output_index(cmd, output_path)
    if out_idx is None:
        return cmd

    result = list(cmd)
    # Count existing inputs before output so our new subtitle input gets the exact next index.
    input_indices = [i for i, tok in enumerate(result[:out_idx]) if tok == "-i" and i + 1 < out_idx]
    if not input_indices:
        return cmd
    sub_input_idx = len(input_indices)
    output_start = input_indices[-1] + 2
    output_opts = result[output_start:out_idx]
    if "-sn" in output_opts:
        return cmd

    ext = os.path.splitext(str(output_path))[1].lower()
    sub_codec = "mov_text" if ext in _MP4_EXTS else "srt"
    has_explicit_map = any(
        tok == "-map" or str(tok).startswith("-map=") for tok in output_opts
    )
    mapped_subtitles = _mapped_subtitle_streams(output_opts, src_profile)
    out_sub_idx = len(mapped_subtitles)

    # Insert `-i <srt_path>` right after the last existing input pair.
    result[output_start:output_start] = ["-i", str(srt_path)]
    new_out_idx = out_idx + 2

    extra_args: list[str] = []
    if not has_explicit_map:
        extra_args.extend(["-map", "0:v:0", "-map", "0:a?"])
    if mapped_subtitles:
        from bot.utils.track_utils import _subtitle_codec_at, _subtitle_codec_switches

        switches = _subtitle_codec_switches(output_opts)
        for index, stream in enumerate(mapped_subtitles):
            if not _subtitle_codec_at(switches, index):
                kind = classify_subtitle_codec(stream.get("codec_name") if isinstance(stream, dict) else None)
                codec = "copy" if kind == "bitmap" else sub_codec
                extra_args.extend([f"-c:s:{index}", codec])
    extra_args.extend(
        [
            "-map",
            f"{sub_input_idx}:0",
            f"-c:s:{out_sub_idx}",
            sub_codec,
            f"-metadata:s:s:{out_sub_idx}",
            "language=eng",
            f"-metadata:s:s:{out_sub_idx}",
            "title=Auto-Sub (EN)",
        ]
    )
    if ext in _MP4_EXTS:
        # MOV/MP4 muxers use the media handler name as the visible track label;
        # a title tag alone is not retained by FFmpeg in this container.
        extra_args.extend([f"-metadata:s:s:{out_sub_idx}", "handler_name=Auto-Sub (EN)"])
    result[new_out_idx:new_out_idx] = extra_args
    return result


def softsub_output_tag_status(profile: dict[str, Any] | None) -> str:
    """Check existing output stream metadata, not provenance or cue contents."""
    streams = profile.get("streams") if isinstance(profile, dict) else None
    if not isinstance(streams, list) or not streams or any(
        not isinstance(stream, dict) or not stream.get("codec_type") for stream in streams
    ):
        return "unverified"
    if not any(stream.get("codec_type") == "video" for stream in streams):
        return "unverified"

    labelled = []
    for stream in streams:
        if stream.get("codec_type") != "subtitle":
            continue
        tags = stream.get("tags")
        if tags is not None and not isinstance(tags, dict):
            return "unverified"
        tags = {str(key).casefold(): value for key, value in (tags or {}).items()}
        if "Auto-Sub (EN)" in (tags.get("title"), tags.get("handler_name")):
            labelled.append((stream, tags))
    if not labelled:
        return "tag_absent"
    if len(labelled) != 1:
        return "ambiguous"
    stream, tags = labelled[0]
    if (
        stream.get("codec_name") not in ("subrip", "mov_text", "srt")
        or str(tags.get("language") or "").casefold() not in ("eng", "en")
    ):
        return "tag_mismatch"
    return "matching_track_present"


async def record_softsub_output_tag(
    decisions: dict[str, Any], output_path: str, profile: dict[str, Any] | None = None,
) -> None:
    """Annotate only a planned soft-sub attempt using an existing local probe."""
    attempt = decisions.get("auto_sub_attempt")
    if not isinstance(attempt, dict) or attempt.get("mode") != "soft" or attempt.get("status") != "planned":
        return
    try:
        if profile is None:
            from bot.utils.media_profile import cached_media_profile

            profile = await cached_media_profile(output_path)
        status = softsub_output_tag_status(profile)
    except Exception:  # noqa: BLE001
        # Metadata verification is informational and must never block delivery.
        status = "unverified"
    attempt["output_tag_status"] = status
    LOGS.info("[autosub] Output tag status=%s", status)


def build_hardsub_burn_filter(srt_path: str) -> str:
    """Delegate hard-sub filter escaping strictly to sub_utils.build_text_sub_filter()."""
    return build_text_sub_filter(str(srt_path))


async def generate_auto_sub_srt(
    video_path: str,
    *,
    profile: dict[str, Any] | None = None,
    out_dir: str | None = None,
    model_profile: str = "standard",
    preflight_timeout: float = 30.0,
    timeout: float | None = None,
) -> tuple[str | None, str | None]:
    """Run bounded STT preflight + transcription into a temp directory.

    Returns `(srt_path, temp_dir_to_cleanup)` on success, or `(None, None)` on any skip/error.
    Caller must remove `temp_dir_to_cleanup` once FFmpeg has finished consuming `srt_path`.
    """
    if not video_path or not await _is_regular_file(video_path):
        return None, None
    if profile is not None and not has_audio_stream(profile):
        LOGS.info("[autosub] Skipping auto-sub: source has no audio stream.")
        return None, None
    if not _SCRIPT_PATH.is_file():
        LOGS.warning("[autosub] Skipping auto-sub: transcription script unavailable.")
        return None, None

    cfg = resolve_stt_config(model_profile)
    if not cfg["model"]:
        LOGS.warning("[autosub] Skipping auto-sub: model for %s profile is not configured.", model_profile)
        return None, None
    if cfg["backend"] == "whispercpp" and (not cfg["whisper_cli"] or not cfg["vad_model"]):
        LOGS.warning("[autosub] Skipping auto-sub: whispercpp binary or VAD model is not configured.")
        return None, None

    LOGS.info("[autosub] Model profile=%s worker cap=%s MiB", model_profile, cfg["memory_mib"])
    import asyncio

    owns_dir = not out_dir
    work_dir = out_dir
    owned_dirs: list[str] = []
    keep_dir = False

    def create_workspace(**kwargs):
        path = tempfile.mkdtemp(**kwargs)
        # Record ownership in the worker before a cancellation can discard
        # the result of the executor's future.
        owned_dirs.append(path)
        return path

    async def finish_workspace():
        for path in owned_dirs:
            if not keep_dir or path != work_dir:
                await asyncio.to_thread(shutil.rmtree, path, True)
        try:
            from bot.utils.telemetry import reclaim_memory

            await asyncio.to_thread(reclaim_memory, "post_autosub")
        except Exception:
            pass

    try:
        if owns_dir:
            work_dir = await file_io(create_workspace, prefix="enc-autosub-")
        preflight_argv = _build_transcribe_argv(video_path, work_dir, cfg, preflight=True)
        preflight_budget = max(5.0, float(preflight_timeout))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + preflight_budget
        rc, stdout, stderr = await run_subprocess_exec(preflight_argv, timeout=preflight_budget)
        # A just-finished probe can leave disposable Python objects/reclaim
        # work pending. Give that transient pressure one bounded chance to
        # clear. Re-run the identical preflight before considering a tighter
        # Low RAM-only worker cap. The container reserve is never changed.
        if (rc == 1 and "Transcription failed: Insufficient container memory headroom" in (stderr or "")
                and deadline - loop.time() >= 6.0):
            from bot.utils.telemetry import reclaim_memory

            if model_profile in ("low_ram", "ultra_low_ram"):
                # A large downloaded source may still own clean filesystem
                # cache. Request reclamation only after a real failed raw
                # admission; the identical retry remains authoritative.
                if await asyncio.to_thread(_advise_source_cache, video_path):
                    LOGS.info("[autosub] Requested clean source cache release before memory retry.")
            await asyncio.to_thread(reclaim_memory, "autosub_preflight_retry")
            await asyncio.sleep(0.5)
            remaining = deadline - loop.time()
            if remaining >= 5.0:
                LOGS.info("[autosub] Retrying unchanged preflight once after transient memory pressure.")
                rc, stdout, stderr = await run_subprocess_exec(preflight_argv, timeout=remaining)
        # The faster Tiny.en profile has a second, stricter admission budget.
        # Measured local tests of the CT backend stayed below 384 MiB
        # on both the 30s speech and 180s dense neutral fixtures. This is not
        # a reduced safety reserve: the worker is constrained to the smaller
        # cap, and the exact same preflight and watchdog must pass again.
        if (model_profile == "low_ram" and cfg["memory_mib"] > 384
                and rc == 1 and "Transcription failed: Insufficient container memory headroom" in (stderr or "")
                and deadline - loop.time() >= 5.0):
            cfg = {**cfg, "memory_mib": 384}
            LOGS.info("[autosub] Low RAM admission retry with tighter worker cap=384 MiB; reserve unchanged.")
            preflight_argv = _build_transcribe_argv(video_path, work_dir, cfg, preflight=True)
            rc, stdout, stderr = await run_subprocess_exec(preflight_argv, timeout=deadline - loop.time())
        if rc != 0:
            LOGS.warning(
                "[autosub] Preflight skipped transcription (rc=%s): %s",
                rc,
                " ".join((stderr or stdout or "").split())[:240],
            )
            return None, None
        try:
            plan = json.loads(stdout)
        except ValueError:
            LOGS.warning("[autosub] Preflight returned invalid JSON; skipping auto-sub.")
            return None, None
        if not isinstance(plan, dict) or plan.get("status") != "preflight_passed":
            LOGS.warning("[autosub] Preflight did not pass; skipping auto-sub.")
            return None, None

        # The CT Tiny.en balanced plan is faster on short speech fixtures
        # (≤30s) but exceeded the tight worker cap on a dense 180s fixture.
        # Select it only for one bounded short source, after duration is
        # known, and preflight the exact alternate command with the same cap.
        duration = plan.get("duration")
        if (model_profile == "low_ram" and cfg["memory_mib"] >= 384
                and type(duration) in (int, float) and math.isfinite(duration) and 0 < duration <= 30
                and deadline - loop.time() >= 5.0):
            short_cfg = {**cfg, "profile": "balanced"}
            short_argv = _build_transcribe_argv(video_path, work_dir, short_cfg, preflight=True)
            short_rc, short_stdout, short_stderr = await run_subprocess_exec(
                short_argv, timeout=deadline - loop.time()
            )
            if short_rc != 0:
                LOGS.warning("[autosub] Short Low RAM preflight skipped (rc=%s): %s", short_rc,
                             " ".join((short_stderr or short_stdout or "").split())[:240])
                return None, None
            try:
                short_plan = json.loads(short_stdout)
            except ValueError:
                LOGS.warning("[autosub] Short Low RAM preflight returned invalid JSON.")
                return None, None
            if (not isinstance(short_plan, dict) or short_plan.get("status") != "preflight_passed"
                    or type(short_plan.get("duration")) not in (int, float)
                    or short_plan.get("duration") != duration or short_plan.get("profile") != "balanced"):
                LOGS.warning("[autosub] Short Low RAM preflight changed or did not pass; skipping.")
                return None, None
            cfg, plan = short_cfg, short_plan
            LOGS.info("[autosub] Short Low RAM balanced plan selected for %.1fs source.", duration)
        elif (model_profile == "low_ram" and type(duration) in (int, float)
                and math.isfinite(duration) and duration > 180):
            # Stage the unchanged PCM windows before loading the model. In
            # bot jobs use the source filesystem for the private workspace,
            # not the container's potentially RAM-backed default /tmp.
            if deadline - loop.time() < 5.0:
                LOGS.warning("[autosub] Long Low RAM staging could not be preflighted within budget.")
                return None, None
            if owns_dir:
                staged_dir = await file_io(
                    create_workspace, prefix=".enc-autosub-", dir=str(Path(video_path).resolve().parent)
                )
                old_dir, work_dir = work_dir, staged_dir
                await file_io(shutil.rmtree, old_dir, True)
                owned_dirs.remove(old_dir)
            from bot.config import conf

            try:
                disk_reserve = float(getattr(conf, "DISK_MIN_FREE_GB", 2.0) or 2.0)
                reserve_mib = max(2048, math.ceil(disk_reserve * 1024)) if math.isfinite(disk_reserve) else 2048
            except (TypeError, ValueError, OverflowError):
                reserve_mib = 2048
            if reserve_mib > 65536 or deadline - loop.time() < 5.0:
                LOGS.warning("[autosub] Long Low RAM staging cannot honor its disk/budget bounds.")
                return None, None
            long_cfg = {**cfg, "staged_pcm": True, "staging_reserve_mib": reserve_mib}
            if cfg.get("staged_vad_requested") is True:
                long_cfg["staged_vad"] = True
            long_argv = _build_transcribe_argv(video_path, work_dir, long_cfg, preflight=True)
            long_rc, long_stdout, long_stderr = await run_subprocess_exec(
                long_argv, timeout=deadline - loop.time()
            )
            if long_rc != 0:
                LOGS.warning("[autosub] Long Low RAM staging preflight skipped (rc=%s): %s", long_rc,
                             " ".join((long_stderr or long_stdout or "").split())[:240])
                return None, None
            try:
                long_plan = json.loads(long_stdout)
            except ValueError:
                LOGS.warning("[autosub] Long Low RAM staging returned invalid JSON.")
                return None, None
            if (not isinstance(long_plan, dict) or long_plan.get("status") != "preflight_passed"
                    or type(long_plan.get("duration")) not in (int, float)
                    or long_plan.get("duration") != duration or long_plan.get("staged_pcm") is not True
                    or type(long_plan.get("staging_max_bytes")) is not int or long_plan["staging_max_bytes"] <= 0):
                LOGS.warning("[autosub] Long Low RAM staging preflight changed or did not pass.")
                return None, None
            if (long_cfg.get("staged_vad") is True
                    and (long_plan.get("staged_vad") is not True
                         or type(long_plan.get("vad_metadata_reserve_mib")) is not int
                         or long_plan["vad_metadata_reserve_mib"] != 8)):
                LOGS.warning("[autosub] Requested separate VAD plan did not pass; skipping auto-sub.")
                return None, None
            cfg, plan = long_cfg, long_plan
            if cfg.get("staged_vad") is True:
                LOGS.info("[autosub] Explicit separate Low RAM VAD stage admitted.")
            LOGS.info("[autosub] Long Low RAM disk staging max=%.1f MiB; reserve=%d MiB.",
                      plan["staging_max_bytes"] / 1024**2, reserve_mib)

        available = plan.get("available_container_mib")
        if type(available) in (int, float) and math.isfinite(available) and available >= 0:
            LOGS.info("[autosub] Preflight container headroom=%.1f MiB", available)

        # The CLI already computes a bounded duration-aware wall budget.
        # Preserve an explicitly shorter caller deadline, but do not truncate
        # ordinary long-media jobs at the historical ten-minute default.
        planned_timeout = plan.get("wall_timeout_seconds")
        eff_timeout = 600.0
        if (
            isinstance(planned_timeout, (int, float))
            and not isinstance(planned_timeout, bool)
            and math.isfinite(planned_timeout)
            and 0 < planned_timeout <= 43200
        ):
            eff_timeout = float(planned_timeout)
        if timeout is not None:
            eff_timeout = min(eff_timeout, float(timeout))

        run_argv = _build_transcribe_argv(video_path, work_dir, cfg, preflight=False)
        rc2, stdout2, stderr2 = await run_subprocess_exec(
            run_argv,
            timeout=max(10.0, eff_timeout),
            graceful_stop_s=3.0,
        )
        if rc2 != 0:
            LOGS.warning(
                "[autosub] Offline transcription failed (rc=%s): %s",
                rc2,
                " ".join((stderr2 or stdout2 or "").split())[:240],
            )
            return None, None

        if "--stage-memory" in run_argv:
            _log_stage_memory(stdout2)

        stem = Path(video_path).stem
        srt_path = Path(work_dir) / f"{stem}.srt"
        txt_path = Path(work_dir) / f"{stem}.txt"
        await file_io(txt_path.unlink, missing_ok=True)
        if not await _is_nonempty_file(str(srt_path)):
            LOGS.warning("[autosub] Transcription completed without a non-empty SRT sidecar.")
            return None, None
        keep_dir = True
        return str(srt_path), (work_dir if owns_dir else None)
    except Exception as exc:  # noqa: BLE001
        LOGS.warning("[autosub] Auto-sub skipped gracefully: %s", exc)
        return None, None
    finally:
        try:
            await await_worker_completion(finish_workspace())
        except asyncio.CancelledError:
            # A cancellation during final reclamation prevents the return
            # value (and the cleanup obligation) reaching the caller.
            if keep_dir and owns_dir:
                await file_io(shutil.rmtree, work_dir, True)
            raise


async def _is_nonempty_file(path: str) -> bool:
    import asyncio

    def _check(p: str) -> bool:
        return os.path.isfile(p) and os.path.getsize(p) > 0

    return await asyncio.to_thread(_check, str(path))


async def _is_regular_file(path: str) -> bool:
    import asyncio

    return await asyncio.to_thread(os.path.isfile, str(path))


def cleanup_autosub_dir(path: str | None) -> None:
    """Safely remove a temporary auto-sub directory."""
    if path:
        shutil.rmtree(path, ignore_errors=True)
