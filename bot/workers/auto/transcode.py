import copy
import gc
import hashlib
import json
import random
import os
from os.path import split as path_split
from os.path import splitext as split_ext
import shlex
from shutil import copy2 as copy_file
import subprocess
import asyncio
import time
import uuid
from typing import Any, Dict, Optional

from bot import LOGS, ffmpeg_file, mux_file, pyro, queue_lock, tele
from bot.config import _bot, conf
from bot.others.exceptions import AlreadyDl
from bot.startup.before import entime
from bot.utils.ani_utils import custcap, dynamicthumb, f_post, parse, qparse_t
from bot.utils.batch_utils import (
    get_batch_list,
    get_downloadable_batch,
    mark_file_as_done,
)
from bot.utils.bot_utils import atomic_write_text
from bot.utils.bot_utils import enc_canceller as e_cancel
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.bot_utils import (
    get_bqueue,
    get_pause_status,
    get_queue,
    get_var,
    hbs,
    sync_to_async,
    track_background_task,
    u_cancelled,
)
from bot.utils.bot_utils import time_formatter as tf
from bot.utils.db_utils import save2db, schedule_mongo_mirror
from bot.utils.history_utils import record_encode_history
from bot.utils.log_utils import logger
from bot.utils.preset_utils import resolve_job_preset_command, resolve_night_preset_override
from bot.utils.queue_utils import resolve_source_msg_id
from bot.utils.sample_utils import probe_media_details
from bot.utils.track_utils import (
    apply_map_override,
    clear_job_map_override,
    peek_effective_job_map,
)
from bot.workers.encoders.encode import (
    Encoder as encoder,
    _classify_stderr,
    apply_cgroup_tune,
    build_low_memory_command,
    detect_already_encoded_duplicate,
    detect_hw_encoder_failure,
    detect_oom_failure,
    evaluate_output_bloat,
    maybe_prepare_smart_remux,
    rewrite_hw_to_sw_command,
)
from bot.utils.msg_utils import (
    bc_msg,
    edit_message,
    enpause,
    extract_chat_id,
    extract_message_id,
    get_cached,
    reply_message,
    report_encode_status,
    report_failed_download,
)
from bot.utils.os_utils import (
    check_disk_guard_fast,
    file_exists,
    get_disk_guard_status,
    get_file_duration,
    info,
    pos_in_stm,
    s_remove,
    safe_join_under,
    size_of,
    validate_input_file,
    validate_output_file,
)
from bot.utils.tg_gate import normalize_parse_mode, tg_gate
from bot.utils.ui_utils import clamp_telegram_caption, html_escape, ui_button
from bot.workers.downloaders.dl_helpers import cache_dl, cancel_prefetch, clear_self_cache
from bot.workers.downloaders.download import Downloader as downloader
from bot.workers.uploaders.dump import dumpdl
from bot.workers.uploaders.coordinator import upload_to_all

thumb2 = "thumb2.jpg"


def evaluate_larger_output_policy(
    in_bytes: int,
    out_bytes: int,
    *,
    policy: str = "warn",
    dl_path: Optional[str] = None,
    out_path: Optional[str] = None,
    max_upload_bytes: int = 2000 * 1024 * 1024,
) -> dict[str, Any]:
    """Evaluate G2 negative-savings guard when encoded `out_bytes >= in_bytes > 0`."""
    in_b = int(in_bytes or 0)
    out_b = int(out_bytes or 0)
    if in_b <= 0 or out_b < in_b:
        return {
            "triggered": False,
            "action": "none",
            "delta_pct": 0.0,
            "note": None,
            "use_original": False,
        }

    from bot.workers.handlers.settings import normalize_larger_output_policy

    delta_pct = ((out_b - in_b) / float(in_b)) * 100.0
    pol = normalize_larger_output_policy(policy)
    LOGS.warning(
        f"[size_guard] Output >= input (in={hbs(in_b)}, out={hbs(out_b)}, delta=+{delta_pct:.1f}%, policy={pol})"
    )
    if pol == "off":
        return {
            "triggered": True,
            "action": "off",
            "delta_pct": delta_pct,
            "note": None,
            "use_original": False,
        }
    if pol == "upload_original":
        if dl_path and file_exists(dl_path) and in_b <= int(max_upload_bytes or 0):
            return {
                "triggered": True,
                "action": "upload_original",
                "delta_pct": delta_pct,
                "note": f"♻️ Kept original (encoded file was +{delta_pct:.1f}% larger)",
                "use_original": True,
            }
        LOGS.warning(
            "[size_guard] Cannot upload_original (source missing or exceeds limit); falling back to warn."
        )
    return {
        "triggered": True,
        "action": "warn",
        "delta_pct": delta_pct,
        "note": f"⚠️ Output larger than source (+{delta_pct:.1f}%)",
        "use_original": False,
    }


def _shell_safe_meta(value: str) -> str:
    """Neutralize shell metacharacters when a string command fallback is unavoidable."""
    s = str(value if value is not None else "")
    s = s.replace("\x00", "").replace("\r", " ").replace("\n", " ")
    for ch in ("\\", "'", '"', "$", "`", ";", "|", "&", "<", ">", "(", ")", "{", "}", "*", "?", "[", "]", "~", "!"):
        s = s.replace(ch, "\\" + ch)
    return s


def _compute_another_subs(title, epi, sea, metadata):
    ep_info = None
    if title:
        ep_info = str(title)
        if epi:
            ep_info = f"Episode {epi} of {title}"
        if sea:
            ep_info += f" Season {sea}"
    return ep_info, metadata


async def another(text, title, epi, sea, metadata, dl, *, keep_placeholders: bool = False):
    a_auto_disp = "-disposition:a auto"
    s_auto_disp = "-disposition:s auto"
    a_pos_in_stm = None
    s_pos_in_stm = None
    if a_auto_disp in text or s_auto_disp in text:
        _stm_result = await pos_in_stm(dl)
        a_pos_in_stm = _stm_result[0] if _stm_result else None
        s_pos_in_stm = _stm_result[1] if _stm_result else None

    ep_info, meta_val = _compute_another_subs(title, epi, sea, metadata)

    if not keep_placeholders:
        if ep_info and "This Episode" in text:
            text = text.replace("This Episode", _shell_safe_meta(ep_info))
        if "Fileinfo" in text:
            text = text.replace("Fileinfo", _shell_safe_meta(meta_val or ""))
    if a_auto_disp in text:
        if a_pos_in_stm or a_pos_in_stm == 0:
            text = text.replace(
                a_auto_disp,
                f"-disposition:a 0 -disposition:a:{a_pos_in_stm} default",
            )
        else:
            text = text.replace(a_auto_disp, "-disposition:a 0")
    if s_auto_disp in text:
        if s_pos_in_stm or s_pos_in_stm == 0:
            text = text.replace(
                s_auto_disp,
                f"-disposition:s 0 -disposition:s:{s_pos_in_stm} default",
            )
        else:
            text = text.replace(s_auto_disp, "-disposition:s 0")
    if keep_placeholders:
        return text, ep_info, meta_val
    return text


_SRC_TOK = "__ENC_SRC_TOKEN__"
_DST_TOK = "__ENC_DST_TOKEN__"
_EP_TOK = "__ENC_EP_TOKEN__"
_META_TOK = "__ENC_META_TOKEN__"
_SHELL_OPS = {";", "|", "||", "&", "&&", ">", ">>", "<", "<<", "(", ")"}


def _has_unquoted_shell_syntax(tmpl: str) -> bool:
    """Return True if template contains shell operators, redirections, subshells, or unescaped command substitution."""
    in_single = False
    in_double = False
    i = 0
    n = len(tmpl)
    while i < n:
        ch = tmpl[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\":
                if i + 1 < n and tmpl[i + 1] in ("$", "`", '"', "\\", "\n"):
                    i += 2
                    continue
                i += 1
                continue
            if ch == '"':
                in_double = False
                i += 1
                continue
            if ch == "`" or (ch == "$" and i + 1 < n and tmpl[i + 1] in ("(", "{")):
                return True
            i += 1
            continue

        # Unquoted state
        if ch == "\\":
            if i + 1 < n:
                i += 2
                continue
            return True
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch in ("`", ";", "|", "&", "<", ">", "(", ")", "\n", "\r"):
            return True
        if ch == "$" and i + 1 < n and tmpl[i + 1] in ("(", "{"):
            return True
        i += 1

    if in_single or in_double:
        return True

    try:
        lex = shlex.shlex(tmpl, posix=True, punctuation_chars="();<>|&")
        lex.whitespace_split = False
        for tok in lex:
            if tok in _SHELL_OPS:
                return True
    except ValueError:
        return True
    return False


import re as _re


_FFMPEG_WRAPPERS = frozenset({"env", "nice", "ionice", "chrt", "taskset", "nohup"})


def _find_ffmpeg_binary_index(argv: list[str]) -> int | None:
    """Return index of ffmpeg/ffmpeg.exe executable after skipping supported process wrappers."""
    n = len(argv)
    i = 0
    while i < n:
        tok = str(argv[i])
        base = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base in ("ffmpeg", "ffmpeg.exe"):
            return i
        if base not in _FFMPEG_WRAPPERS:
            return None

        i += 1
        if base == "nohup":
            if i < n and argv[i] == "--":
                i += 1
            continue

        if base == "env":
            while i < n:
                t = str(argv[i])
                if t == "--":
                    i += 1
                    break
                if t in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-a", "--argv0"):
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                if "=" in t:
                    i += 1
                    continue
                break
            continue

        if base == "nice":
            while i < n:
                t = str(argv[i])
                if t == "--":
                    i += 1
                    break
                if t in ("-n", "--adjustment"):
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue

        if base == "ionice":
            while i < n:
                t = str(argv[i])
                if t == "--":
                    i += 1
                    break
                if t in ("-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"):
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue

        if base == "chrt":
            while i < n:
                t = str(argv[i])
                if t == "--":
                    i += 1
                    break
                if t in ("-T", "--sched-runtime", "-P", "--sched-period", "-D", "--sched-deadline", "-p", "--pid"):
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            if i < n and _re.fullmatch(r"-?\d+", str(argv[i])):
                i += 1
            continue

        if base == "taskset":
            saw_mask_flag = False
            while i < n:
                t = str(argv[i])
                if t == "--":
                    i += 1
                    break
                if t.startswith("--cpu-list="):
                    saw_mask_flag = True
                    i += 1
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            if not saw_mask_flag and i < n:
                nxt_base = str(argv[i]).replace("\\", "/").rsplit("/", 1)[-1].lower()
                if nxt_base not in ("ffmpeg", "ffmpeg.exe") and nxt_base not in _FFMPEG_WRAPPERS:
                    i += 1
            continue

    return None


def _ensure_nonblocking_ffmpeg_args(argv: list[str]) -> list[str]:
    """Ensure FFmpeg invocations carry -y (unless -n explicitly requested) after the ffmpeg executable."""
    if not argv:
        return argv
    ffmpeg_idx = _find_ffmpeg_binary_index(argv)
    if ffmpeg_idx is None:
        return argv
    ff_args = argv[ffmpeg_idx + 1 :]
    if "-y" not in ff_args and "-n" not in ff_args:
        return [*argv, "-y"]
    return argv


def _quote_unquoted_shell_arg(value: str) -> str:
    s = str(value).replace("\x00", "").replace("\r", " ").replace("\n", " ")
    return shlex.quote(s) if os.name != "nt" else subprocess.list2cmdline([s])


def _format_shell_placeholder_value(value: str, quote_ctx: str) -> str:
    clean = str(value if value is not None else "").replace("\x00", "").replace("\r", " ").replace("\n", " ")
    if quote_ctx == "single":
        return clean.replace("'", "'\\''")
    if quote_ctx == "double":
        escaped = clean
        for ch in ("\\", '"', "$", "`"):
            escaped = escaped.replace(ch, "\\" + ch)
        return escaped
    return _quote_unquoted_shell_arg(clean)


def _substitute_shell_template(
    template: str,
    src: str,
    dst: str,
    ep_info: str | None = None,
    metadata: str | None = None,
) -> str:
    """Single-pass POSIX-quote-aware placeholder substitution for fallback shell commands."""
    src_dst = (str(src), str(dst))
    path_idx = 0
    out_parts: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(template)

    while i < n:
        ctx = "single" if in_single else ("double" if in_double else "none")
        if not in_single and not in_double and template.startswith('"""{}"""', i) and path_idx < 2:
            out_parts.append(_format_shell_placeholder_value(src_dst[path_idx], "none"))
            path_idx += 1
            i += 8
            continue
        if template.startswith("{}", i) and path_idx < 2:
            out_parts.append(_format_shell_placeholder_value(src_dst[path_idx], ctx))
            path_idx += 1
            i += 2
            continue
        if ep_info is not None and template.startswith("This Episode", i):
            out_parts.append(_format_shell_placeholder_value(ep_info, ctx))
            i += len("This Episode")
            continue
        if metadata is not None and template.startswith("Fileinfo", i):
            out_parts.append(_format_shell_placeholder_value(metadata, ctx))
            i += len("Fileinfo")
            continue

        ch = template[i]
        if in_single:
            if ch == "'":
                in_single = False
            out_parts.append(ch)
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n and template[i + 1] in ("$", "`", '"', "\\", "\n"):
                out_parts.append(template[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_double = False
            out_parts.append(ch)
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                out_parts.append(template[i : i + 2])
                i += 2
                continue
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            out_parts.append(ch)
            i += 1

    return "".join(out_parts)


def _ensure_nonblocking_ffmpeg_shell(cmd: str) -> str:
    """Inject -y inside the ffmpeg command segment when falling back to shell pipelines."""
    cmd = _re.sub(r"[ \t]*(?<!\\)\\[ \t]*\r?\n[ \t]*", " ", str(cmd or ""))
    # Find end of the first command segment (first unquoted |, ;, &, or newline)
    in_s = False
    in_d = False
    seg_end = len(cmd)
    idx = 0
    while idx < len(cmd):
        c = cmd[idx]
        if in_s:
            if c == "'":
                in_s = False
        elif in_d:
            if c == "\\" and idx + 1 < len(cmd) and cmd[idx + 1] in ("$", "`", '"', "\\", "\n"):
                idx += 2
                continue
            if c == '"':
                in_d = False
        else:
            if c == "\\" and idx + 1 < len(cmd):
                idx += 2
                continue
            if c == "'":
                in_s = True
            elif c == '"':
                in_d = True
            elif c in ("|", ";", "&", "\n", "\r"):
                seg_end = idx
                break
        idx += 1

    ff_seg = cmd[:seg_end]
    rest = cmd[seg_end:]
    try:
        seg_tokens = shlex.split(ff_seg, posix=True)
    except ValueError:
        return cmd
    ffmpeg_idx = _find_ffmpeg_binary_index(seg_tokens)
    if ffmpeg_idx is None:
        return cmd
    ff_args = seg_tokens[ffmpeg_idx + 1 :]
    if "-y" in ff_args or "-n" in ff_args:
        return cmd
    ff_raw = seg_tokens[ffmpeg_idx]
    m_bin = _re.search(r'(?<!\S)' + _re.escape(ff_raw) + r'(?=\s|$)', ff_seg)
    if m_bin:
        return f"{ff_seg[:m_bin.end()]} -y{ff_seg[m_bin.end():]}{rest}"
    stripped_seg = ff_seg.rstrip()
    trailing_ws = ff_seg[len(stripped_seg):]
    return f"{stripped_seg} -y{trailing_ws}{rest}"


def _compute_pass_index(job_obj) -> int:
    """Return 0-based pass index for multi-pass Encode_job (`0` for Pass 1, `1` for Pass 2, etc.)."""
    try:
        p_idx = job_obj.get_pending_index()
        if isinstance(p_idx, int) and p_idx >= 1:
            return p_idx - 1
    except Exception:
        pass
    try:
        total_snaps = len(getattr(job_obj, "snapshots", None) or {})
        rem = len(job_obj.get_pending()) if hasattr(job_obj, "get_pending") else int(job_obj.jobs() or 0)
        if total_snaps >= rem and total_snaps > 0:
            return max(0, total_snaps - rem)
    except Exception:
        pass
    return 0


def _extract_target_codec(cmd_or_tpl: Any, *, remuxed: bool = False) -> str:
    """Extract normalized video codec label from FFmpeg argv/template for history analytics."""
    if remuxed:
        return "remux"
    try:
        if isinstance(cmd_or_tpl, (list, tuple)):
            tokens = [str(t) for t in cmd_or_tpl]
        else:
            from bot.workers.encoders.encode import sanitize_ffmpeg_template

            tokens = shlex.split(sanitize_ffmpeg_template(str(cmd_or_tpl or "")), posix=True)
        for idx, tok in enumerate(tokens):
            if tok in ("-c:v", "-codec:v", "-vcodec") and idx + 1 < len(tokens):
                c = tokens[idx + 1].strip().lower()
                if c:
                    return c
    except Exception:
        pass
    return ""


def _resolve_effective_parse_name(
    raw_name: str,
    cmd_or_tpl: Any,
    *,
    direct_override: Any = None,
) -> str:
    """Apply Smart Filename Cleaner when `/cleanname on` is active and `-n` was not explicitly forced."""
    if direct_override or not bool(getattr(_bot, "clean_filename_enabled", False)):
        return raw_name
    try:
        from bot.utils.caption_template import clean_filename

        target_vc = _extract_target_codec(cmd_or_tpl)
        cleaned = clean_filename(raw_name, target_vcodec=target_vc or None)
        return cleaned or raw_name
    except Exception:
        return raw_name


async def _evaluate_post_probe_autorules(
    queue_id: Any,
    *,
    chat_id: Any,
    name: str,
    dl: str,
    src_meta: Any,
    input_duration: float,
    policies=None,
    decisions=None,
) -> tuple[dict[str, Any], Optional[str], Any, Optional[dict[str, Any]]]:
    """Evaluate post-probe autorules (`height`/`dur`) without overriding explicit CLI flags."""
    qmeta_map = getattr(_bot, "queue_meta", None)
    qmeta_existing = qmeta_map.get(queue_id) if (queue_id is not None and isinstance(qmeta_map, dict)) else None
    qmeta_dict = dict(qmeta_existing) if isinstance(qmeta_existing, dict) else {}

    try:
        from bot.utils.autorule_utils import (
            apply_autorule_actions_to_meta,
            evaluate_autorules,
            extract_profile_autorule_fields,
            load_autorules,
            rule_has_probe_matchers,
        )

        rules = load_autorules()
        from bot.utils import intel_settings
        from bot.utils.content_classifier import classify, detect
        from bot.utils.preset_utils import get_preset

        policies = policies or intel_settings.snapshot(_bot)
        decisions = decisions if decisions is not None else {}
        overrides = policies.get("classifier_overrides", {})
        mode = policies["content_classifier_mode"]
        classify_job = (
            mode != "off"
            or overrides
            or policies["auto_visual_diff"]
            or any(r["matchers"].get("category") for r in rules)
        )
        if not classify_job and not any(rule_has_probe_matchers(r) for r in rules):
            return {}, None, src_meta, (qmeta_dict or qmeta_existing)

        if src_meta is None and dl and file_exists(dl):
            src_meta = await probe_media_details(dl)

        if classify_job:
            if not decisions.get("category"):
                try:
                    async with asyncio.timeout(20):
                        kind, score = await detect(
                            dl,
                            name,
                            src_meta or {},
                            overrides,
                            mode != "off"
                            and policies.get("classifier_visual_probe", True)
                            and bool((src_meta or {}).get("duration")),
                        )
                except (TimeoutError, RuntimeError, ValueError, OSError, KeyError):
                    kind, score = classify(name, src_meta or {}, overrides=overrides)
                decisions.update(category=kind, confidence=score)
            qmeta_dict["category"] = decisions["category"]
            decisions["explicit_preset"] = "preset" in (
                qmeta_dict.get("explicit_fields") or ()
            )
            if queue_id is not None and isinstance(qmeta_map, dict):
                qmeta_map[queue_id] = qmeta_dict
            LOGS.info("Category %s for %s", decisions["category"], name)
        height_val = int((src_meta or {}).get("height") or qmeta_dict.get("height") or 0) or None
        dur_val = float(input_duration or (src_meta or {}).get("duration") or qmeta_dict.get("media_seconds") or 0.0) or None
        size_val = (size_of(dl) if (dl and file_exists(dl)) else 0) or int(qmeta_dict.get("size_bytes") or 0)

        ar_ctx = {
            "chat_id": qmeta_dict.get("source_chat_id", chat_id),
            "forward_from_chat_id": qmeta_dict.get("forward_from_chat_id"),
            "filename": name,
            "size_bytes": size_val,
            "height": height_val,
            "category": decisions.get("category"),
            "duration": dur_val,
        }
        if isinstance(src_meta, dict):
            ar_ctx.update(extract_profile_autorule_fields(src_meta))
            if height_val:
                ar_ctx["height"] = height_val
            if dur_val:
                ar_ctx["duration"] = dur_val
            if size_val:
                ar_ctx["size_bytes"] = size_val
        explicit_fields = set(qmeta_dict.get("explicit_fields") or ())
        ev = evaluate_autorules(ar_ctx, rules=rules, stage="post_probe", explicit_fields=explicit_fields)
        actions = ev.get("actions") or {}
        binding = overrides.get(decisions.get("category"), {})
        if (
            binding.get("preset")
            and not qmeta_dict.get("preset")
            and get_preset(binding["preset"])
        ):
            actions.setdefault("preset", binding["preset"])
        if "auto_spoiler" in binding and qmeta_dict.get("spoiler") is None:
            actions.setdefault("spoiler", binding["auto_spoiler"])
        if not actions:
            return {}, None, src_meta, (qmeta_dict or qmeta_existing)

        applied = apply_autorule_actions_to_meta(qmeta_dict, actions, explicit_fields=explicit_fields)
        if applied and queue_id is not None and isinstance(qmeta_map, dict):
            qmeta_map[queue_id] = qmeta_dict

        note = None
        if applied:
            parts = [
                f"{k}={'on' if v else 'off'}" if isinstance(v, bool) else f"{k}={v}"
                for k, v in applied.items()
            ]
            note = ", ".join(parts)
            LOGS.info(f"[autorule] Post-probe applied ({note}) for queue_id={queue_id}")
        return applied, note, src_meta, (qmeta_dict or qmeta_existing)
    except Exception as exc:
        LOGS.debug(f"[autorule] Post-probe evaluation skipped (non-fatal): {exc}")
        return {}, None, src_meta, (qmeta_dict or qmeta_existing)


async def _build_effective_job_caption(
    *,
    name: str,
    fname: str,
    out: str,
    title: Any,
    sn: Any,
    epi: Any,
    ani: Any,
    v: Any,
    f: Any,
    n: Any,
    param_file: str,
    parse_extra: dict[str, Any],
    src_meta: Any,
    input_bytes: int,
    output_bytes: int,
    encode_seconds: float,
    preset_name: Optional[str],
    nani: str,
    smart_remuxed: bool,
    return_out_profile: bool = False,
) -> tuple[Any, ...]:
    """Build upload caption via `/capfmt` template when configured, else legacy `custcap()`."""
    cap_tmpl = str(getattr(_bot, "caption_template", "") or "").strip()
    if not cap_tmpl:
        out_dir = os.path.dirname(str(out or ""))
        cap_folder = (out_dir.rstrip("/\\") + "/") if out_dir else "encode/"
        pcap = await custcap(
            name,
            fname,
            anilist=ani,
            ver=v,
            encoder=conf.ENCODER,
            folder=cap_folder,
            _filter=f,
            direct=n,
            p_file=param_file,
            **parse_extra,
        )
        if return_out_profile:
            return pcap, None, "", None
        return pcap, None, ""

    from bot.utils.bot_utils import crc32 as _calc_crc32
    from bot.utils.caption_template import build_caption_context, render_caption_template
    from bot.utils.media_profile import probe_media_profile

    out_prof = None
    if out and file_exists(out):
        try:
            out_prof = await asyncio.wait_for(probe_media_profile(out, timeout=20.0), timeout=25.0)
        except Exception:
            out_prof = None

    low_tmpl = cap_tmpl.lower()
    crc_val = ""
    if "crc32" in low_tmpl and out and file_exists(out):
        try:
            crc_val = str(await _calc_crc32(out) or "")
        except Exception:
            crc_val = ""

    mi_link = ""
    if "mediainfo_link" in low_tmpl and out and file_exists(out):
        try:
            mi_link = str(await info(out) or "")
        except Exception:
            mi_link = ""

    cap_ctx = build_caption_context(
        filename=name,
        output_filename=fname,
        title=title,
        season=sn,
        episode=epi,
        out_profile=out_prof,
        src_profile=src_meta if isinstance(src_meta, dict) else None,
        input_bytes=input_bytes,
        output_bytes=output_bytes,
        encode_seconds=encode_seconds,
        preset=preset_name or "",
        crc32_val=crc_val,
        mediainfo_link=mi_link,
        part_tag="",
        target_vcodec=_extract_target_codec(nani, remuxed=smart_remuxed),
    )
    _bot.last_caption_context = dict(cap_ctx)
    rendered = render_caption_template(cap_tmpl, cap_ctx)
    if return_out_profile:
        return rendered, cap_ctx, cap_tmpl, out_prof
    return rendered, cap_ctx, cap_tmpl


def _extract_map_kept_stream_indices(
    map_args: list[str],
    src_meta: Optional[dict[str, Any]],
) -> tuple[Optional[list[int]], Optional[list[int]]]:
    """Resolve ordered kept source stream indices for audio and subtitle from `map_args`."""
    if not map_args or not isinstance(src_meta, dict):
        return None, None
    src_a = [s for s in (src_meta.get("audio_streams") or []) if isinstance(s, dict) and s.get("index") is not None]
    src_s = [s for s in (src_meta.get("subtitle_streams") or []) if isinstance(s, dict) and s.get("index") is not None]
    a_by_abs = {int(s["index"]): int(s["index"]) for s in src_a}
    s_by_abs = {int(s["index"]): int(s["index"]) for s in src_s}

    kept_a: list[int] = []
    kept_s: list[int] = []
    saw_map = False
    i = 0
    while i < len(map_args):
        tok = str(map_args[i])
        spec: Optional[str] = None
        if tok == "-map" and i + 1 < len(map_args):
            spec = str(map_args[i + 1]).strip().lower()
            i += 2
        elif tok.startswith("-map="):
            spec = tok.split("=", 1)[1].strip().lower()
            i += 1
        else:
            i += 1
            continue

        saw_map = True
        if spec.startswith("-"):
            continue
        clean = spec.rstrip("?")
        if clean == "0":
            kept_a.extend(int(s["index"]) for s in src_a)
            kept_s.extend(int(s["index"]) for s in src_s)
        elif clean == "0:a":
            kept_a.extend(int(s["index"]) for s in src_a)
        elif clean == "0:s":
            kept_s.extend(int(s["index"]) for s in src_s)
        elif clean.startswith("0:a:") and clean[4:].isdigit():
            rel = int(clean[4:])
            if 0 <= rel < len(src_a):
                kept_a.append(int(src_a[rel]["index"]))
        elif clean.startswith("0:s:") and clean[4:].isdigit():
            rel = int(clean[4:])
            if 0 <= rel < len(src_s):
                kept_s.append(int(src_s[rel]["index"]))
        elif clean.startswith("0:") and clean[2:].isdigit():
            abs_i = int(clean[2:])
            if abs_i in a_by_abs:
                kept_a.append(abs_i)
            elif abs_i in s_by_abs:
                kept_s.append(abs_i)

    if not saw_map:
        return None, None
    return kept_a, kept_s


def _reconcile_track_dispositions_for_map(
    cmd: Any,
    map_args: list[str],
    src_meta: Optional[dict[str, Any]],
) -> Any:
    """Remap or clear stale `-disposition:a*`/`-disposition:s*` indices after `/tracks` subsetting."""
    if not cmd or not map_args:
        return cmd
    is_list = isinstance(cmd, (list, tuple))
    if not is_list and _has_unquoted_shell_syntax(str(cmd)):
        return cmd

    from bot.workers.encoders.encode import _cmd_tokens

    tokens = _cmd_tokens(cmd)
    if not tokens:
        return cmd

    has_disp = any(str(t).lower().startswith(("-disposition:a", "-disposition:s")) for t in tokens)
    if not has_disp:
        return cmd

    has_map_disp_a = any(str(t).lower().startswith("-disposition:a") for t in map_args)
    has_map_disp_s = any(str(t).lower().startswith("-disposition:s") for t in map_args)
    kept_a, kept_s = _extract_map_kept_stream_indices(map_args, src_meta)

    src_a = [s for s in ((src_meta or {}).get("audio_streams") or []) if isinstance(s, dict) and s.get("index") is not None]
    src_s = [s for s in ((src_meta or {}).get("subtitle_streams") or []) if isinstance(s, dict) and s.get("index") is not None]

    def _remap_kind(kind: str, has_map_disp: bool, src_list: list[dict[str, Any]], kept: Optional[list[int]], tok_list: list[str]) -> list[str]:
        prefix = f"-disposition:{kind}"
        prefix_idx = f"-disposition:{kind}:"
        out_toks: list[str] = []
        kept_default = False
        idx = 0
        while idx < len(tok_list):
            tok = tok_list[idx]
            low = str(tok).lower()
            nxt = tok_list[idx + 1] if idx + 1 < len(tok_list) else None
            if low == prefix and nxt is not None:
                if has_map_disp or (kept is not None and len(kept) == 0):
                    idx += 2
                    continue
                out_toks.extend([tok, nxt])
                idx += 2
                continue
            if low.startswith(prefix_idx) and nxt is not None:
                if has_map_disp or (kept is not None and len(kept) == 0):
                    idx += 2
                    continue
                suffix = low[len(prefix_idx):]
                if suffix.isdigit() and kept is not None:
                    old_rel = int(suffix)
                    if 0 <= old_rel < len(src_list):
                        orig_abs = int(src_list[old_rel]["index"])
                        if orig_abs in kept:
                            new_rel = kept.index(orig_abs)
                            out_toks.extend([f"{prefix_idx}{new_rel}", nxt])
                            if str(nxt).strip().lower() == "default":
                                kept_default = True
                        idx += 2
                        continue
                    # Out-of-range index against source -> drop stale disposition
                    idx += 2
                    continue
                out_toks.extend([tok, nxt])
                idx += 2
                continue
            out_toks.append(tok)
            idx += 1

        # If a reset `-disposition:<kind> 0` survived while its target default was dropped, drop orphan reset
        if not has_map_disp and kept and not kept_default:
            cleaned_toks: list[str] = []
            j = 0
            while j < len(out_toks):
                t = out_toks[j]
                n_t = out_toks[j + 1] if j + 1 < len(out_toks) else None
                if str(t).lower() == prefix and n_t == "0":
                    j += 2
                    continue
                cleaned_toks.append(t)
                j += 1
            return cleaned_toks
        return out_toks

    rewritten = _remap_kind("a", has_map_disp_a, src_a, kept_a, tokens)
    rewritten = _remap_kind("s", has_map_disp_s, src_s, kept_s, rewritten)
    if rewritten == tokens:
        return cmd
    if is_list:
        return rewritten
    return " ".join(shlex.quote(t) if t != "{}" else '"{}"' for t in rewritten)


def _build_ffmpeg_exec(
    template: str,
    src: str,
    dst: str,
    ep_info: str | None = None,
    metadata: str | None = None,
):
    """Build a direct execve argv list for FFmpeg templates when free of shell operators,
    falling back to a safely quoted shell command only for genuine multi-command pipelines.
    """
    from bot.workers.encoders.encode import sanitize_ffmpeg_template

    tmpl = sanitize_ffmpeg_template(str(template or ""))
    for _tok in (_SRC_TOK, _DST_TOK):
        if '"""{}"""' in tmpl:
            tmpl = tmpl.replace('"""{}"""', _tok, 1)
        elif "{}" in tmpl:
            tmpl = tmpl.replace("{}", _tok, 1)

    if ep_info is not None and "This Episode" in tmpl:
        tmpl = tmpl.replace("This Episode", _EP_TOK)
    if metadata is not None and "Fileinfo" in tmpl:
        tmpl = tmpl.replace("Fileinfo", _META_TOK)

    if not _has_unquoted_shell_syntax(tmpl):
        try:
            argv = shlex.split(tmpl, posix=True)
            subs = {
                _SRC_TOK: str(src),
                _DST_TOK: str(dst),
                _EP_TOK: str(ep_info) if ep_info is not None else "",
                _META_TOK: str(metadata) if metadata is not None else "",
            }
            resolved = []
            for item in argv:
                val = item
                for tok, rep in subs.items():
                    if tok in val:
                        val = val.replace(tok, rep)
                resolved.append(val)
            if resolved:
                return _ensure_nonblocking_ffmpeg_args(resolved)
        except ValueError:
            pass

    built = _substitute_shell_template(
        sanitize_ffmpeg_template(str(template or "")), src, dst, ep_info=ep_info, metadata=metadata
    )
    return _ensure_nonblocking_ffmpeg_shell(built)


def _build_ffmpeg_cmd(template: str, src: str, dst: str) -> str:
    """Safely inject input/output paths into ffmpeg templates without str.format() failures."""
    from bot.workers.encoders.encode import sanitize_ffmpeg_template

    return _substitute_shell_template(sanitize_ffmpeg_template(str(template or "")), src, dst)


async def forward_(
    name,
    out,
    ds,
    mi,
    f,
    ani,
    n,
    pf,
    queue_id=None,
    *,
    remaining_jobs=None,
    current_name=None,
    pending_files=None,
    fchannel=None,
    fbanner=None,
    fsticker=None,
    fcodec=None,
):
    fb = conf.FBANNER if fbanner is None else fbanner
    fc = conf.FCHANNEL if fchannel is None else fchannel
    fs = conf.FSTICKER if fsticker is None else fsticker
    f_codec = conf.FCODEC if fcodec is None else fcodec
    if not fc:
        return
    try:
        pic_id, f_msg = await f_post(
            name,
            out,
            ani,
            f_codec,
            mi,
            _filter=f,
            evt=fb,
            direct=n,
            p_file=pf,
            pending_file=pf if remaining_jobs is not None else None,
            pending_files=pending_files,
        )
        if pic_id:
            await tg_gate.execute(
                pyro.send_photo,
                chat_id=fc,
                photo=pic_id,
                caption=f_msg,
                priority=tg_gate.PRIORITY_NORMAL,
                max_retries=2,
            )
    except Exception as exc:
        await logger(exc)
    ds_list = list(ds) if isinstance(ds, (list, tuple)) else ([ds] if ds else [])
    for ds_item in ds_list:
        if ds_item and hasattr(ds_item, "copy"):
            try:
                await tg_gate.execute(
                    ds_item.copy,
                    chat_id=fc,
                    priority=tg_gate.PRIORITY_NORMAL,
                    max_retries=2,
                )
            except Exception as exc:
                await logger(exc)
    if not fs:
        return
    rem_jobs = int(remaining_jobs) if remaining_jobs is not None else ejob.jobs()
    if rem_jobs > 1:
        return
    if not fb:
        queue = get_queue()
        if not queue:
            return
        bqueue = get_bqueue()
        active_qid = queue_id if (queue_id is not None and queue_id in queue) else list(queue.keys())[0]
        cur_nm = current_name if current_name is not None else einfo._current
        if bqueue.get(active_qid):
            name, _none, v_f = queue[active_qid]
            blist = await get_batch_list(cur_nm, 1, v_f[0], v_f[1], parse=False)
            if blist:
                _pname = await qparse_t(cur_nm, v_f[0], v_f[1])
                _pname2 = await qparse_t(blist[0], v_f[0], v_f[1])
                if _pname == _pname2:
                    return

        else:
            remaining = [val for k, val in queue.items() if k != active_qid]
            if remaining:
                name, _none, v_f = queue[active_qid]
                name2, _none, v_f2 = remaining[0]
                _pname = await qparse_t(name, v_f[0], v_f[1])
                _pname2 = await qparse_t(name2, v_f2[0], v_f2[1])
                if _pname == _pname2:
                    return
    try:
        await tg_gate.execute(
            pyro.send_sticker,
            fc,
            sticker=fs,
            priority=tg_gate.PRIORITY_NORMAL,
            max_retries=2,
        )
    except Exception as _exc:
        await logger(_exc)


_job_attempts: Dict[Any, int] = {}
MAX_JOB_RETRIES: int = 2


def skip(queue_id, force=False, *, touch_ejob: bool = True):
    if touch_ejob:
        ejob.busy = True
        if force:
            ejob.complete()
            einfo.batch = None
        else:
            ejob.done()
            if ejob.pending():
                return
            if einfo.batch:
                return
    _job_attempts.pop(queue_id, None)
    if isinstance(queue_id, tuple) and len(queue_id) == 2:
        _job_attempts.pop(f"{queue_id[0]}:{queue_id[1]}", None)
        _job_attempts.pop(str(queue_id), None)
    bqueue = get_bqueue()
    queue = get_queue()
    try:
        bqueue.pop(queue_id, None)
        if isinstance(queue_id, tuple) and len(queue_id) == 2:
            bqueue.pop(f"{queue_id[0]}:{queue_id[1]}", None)
            bqueue.pop(str(queue_id), None)
    except Exception:
        pass
    try:
        queue.pop(queue_id, None)
        if isinstance(queue_id, tuple) and len(queue_id) == 2:
            queue.pop(f"{queue_id[0]}:{queue_id[1]}", None)
            queue.pop(str(queue_id), None)
    except Exception:
        pass
    popped_uid = None
    try:
        meta_map = getattr(_bot, "queue_meta", None)
        if isinstance(meta_map, dict):
            popped_meta = meta_map.pop(queue_id, None)
            if isinstance(popped_meta, dict):
                popped_uid = popped_meta.get("file_unique_id")
    except Exception:
        pass
    try:
        from bot.workers.handlers.queue import remove_active_queue_uid

        remove_active_queue_uid(queue_id, popped_uid)
    except Exception:
        pass
    try:
        from bot.utils.queue_query import record_completed_qid

        record_completed_qid(queue_id)
    except Exception:
        pass
    _bot.queue_version = int(getattr(_bot, "queue_version", 0)) + 1


_MAX_FAILED_JOBS = 200
FAILED_JOBS_FILE = ".failed_jobs.json"


def classify_failure_category(reason: str, err_type: str = "") -> tuple[str, bool]:
    """Classify a failed job into `(category, is_transient)` for smart `/failed` retry/cleanup."""
    et = str(err_type or "").strip().upper()
    low = str(reason or "").strip().lower()

    if et == "STALL" or any(k in low for k in ("stall", "watchdog", "hung", "no progress")):
        return "STALL", True
    if et in ("OOM", "OOM_KILLED") or any(
        k in low
        for k in (
            "oom",
            "out of memory",
            "cannot allocate memory",
            "sigkill",
            "exit code -9",
            "code -9",
            "code 137",
            "killed",
        )
    ):
        return "OOM", True
    if et in ("INPUT_INVALID", "OUTPUT_INVALID", "DECODER_ERROR", "BLOAT_GUARD") or any(
        k in low
        for k in (
            "moov atom not found",
            "invalid data found",
            "corrupt",
            "duration 0",
            "output validation failed",
            "input validation failed",
            "bloat",
            "truncated",
        )
    ):
        return "CORRUPT_MEDIA", False
    if any(
        k in low
        for k in (
            "file too large",
            "413",
            "file_parts_invalid",
            "media_invalid",
            "chat_write_forbidden",
            "upload rejected",
            "entity_too_large",
            "400 bad request",
        )
    ):
        return "UPLOAD_REJECTED", False
    if et in ("ENCODER_ERROR", "FILTER_ERROR", "MUX_ERROR") or any(
        k in low
        for k in (
            "unknown encoder",
            "encoder not found",
            "unrecognized option",
            "invalid argument",
            "filtergraph",
            "invalid filter",
            "option not found",
            "pixel format",
            "could not find tag",
        )
    ):
        return "CODEC_CONFIG", False
    if et in ("DOWNLOAD", "UPLOAD", "TRANSIENT_NET") or any(
        k in low
        for k in (
            "timeout",
            "timed out",
            "floodwait",
            "connection reset",
            "connectionerror",
            "file_reference_expired",
            "broken pipe",
            "temporarily",
            "network",
            "disconnect",
            "502",
            "503",
            "504",
            "rate limit",
        )
    ):
        return "TRANSIENT_NET", True
    return "CODEC_CONFIG", False


def _serialize_failed_job_record(item: dict[str, Any]) -> dict[str, Any]:
    qid = item.get("queue_id")
    qid_is_tuple = isinstance(qid, tuple)
    qid_val = list(qid) if qid_is_tuple else qid

    entry = item.get("job_entry")
    ser_entry = None
    if isinstance(entry, (list, tuple)) and len(entry) >= 3:
        try:
            # JSON-safe deep conversion of tuple/list nested job_entry
            ser_entry = json.loads(json.dumps(entry, default=str))
        except Exception:
            ser_entry = None

    qmeta = item.get("queue_meta")
    ser_meta = None
    if isinstance(qmeta, dict):
        try:
            ser_meta = json.loads(json.dumps(qmeta, default=str))
        except Exception:
            ser_meta = None

    return {
        "queue_id": qid_val,
        "queue_id_is_tuple": qid_is_tuple,
        "name": str(item.get("name") or "unknown"),
        "reason": str(item.get("reason") or "Unknown failure")[:240],
        "err_type": str(item.get("err_type") or "ERROR"),
        "category": str(item.get("category") or "CODEC_CONFIG"),
        "is_transient": bool(item.get("is_transient", False)),
        "timestamp": float(item.get("timestamp") or time.time()),
        "job_entry": ser_entry,
        "queue_meta": ser_meta,
    }


def _deserialize_failed_job_record(raw: dict[str, Any]) -> dict[str, Any]:
    qid = raw.get("queue_id")
    if raw.get("queue_id_is_tuple") and isinstance(qid, list):
        qid = tuple(qid)
    entry = raw.get("job_entry")
    restored_entry = None
    if isinstance(entry, list) and len(entry) >= 3:
        u_msg = tuple(entry[1]) if isinstance(entry[1], list) else entry[1]
        vfm = entry[2]
        if isinstance(vfm, list) and len(vfm) >= 5:
            m_val = tuple(vfm[2]) if isinstance(vfm[2], list) else vfm[2]
            au_val = tuple(vfm[4]) if isinstance(vfm[4], list) else vfm[4]
            vfm = (vfm[0], vfm[1], m_val, vfm[3], au_val)
        restored_entry = [entry[0], u_msg, vfm]

    reason = str(raw.get("reason") or "Unknown failure")[:240]
    err_type = str(raw.get("err_type") or "ERROR")
    cat = str(raw.get("category") or "").strip().upper()
    if not cat or "is_transient" not in raw:
        cat, is_trans = classify_failure_category(reason, err_type)
    else:
        is_trans = bool(raw.get("is_transient"))

    return {
        "queue_id": qid,
        "name": str(raw.get("name") or "unknown"),
        "reason": reason,
        "err_type": err_type,
        "category": cat,
        "is_transient": is_trans,
        "timestamp": float(raw.get("timestamp") or time.time()),
        "job_entry": restored_entry,
        "queue_meta": raw.get("queue_meta") if isinstance(raw.get("queue_meta"), dict) else None,
    }


def persist_failed_jobs(*, path: str | None = None) -> None:
    """Persist `_bot.failed_jobs` atomically to disk and mirror to MongoDB `filterdb['failed_jobs']`."""
    try:
        target_path = FAILED_JOBS_FILE if path is None else path
        failed_list = getattr(_bot, "failed_jobs", None)
        if not isinstance(failed_list, list):
            failed_list = []
        payload = [_serialize_failed_job_record(item) for item in failed_list[-_MAX_FAILED_JOBS:] if isinstance(item, dict)]
        serialized = json.dumps(payload, ensure_ascii=False)
        atomic_write_text(target_path, serialized + "\n")
        if path is None or target_path == FAILED_JOBS_FILE:
            schedule_mongo_mirror(serialized, "failed_jobs")
    except Exception as exc:
        LOGS.debug(f"[failed_jobs] Persist failed (non-fatal): {exc}")


def load_failed_jobs_from_disk(path: str | None = None) -> int:
    """Restore persistent failed jobs from `.failed_jobs.json` into `_bot.failed_jobs`."""
    target_path = FAILED_JOBS_FILE if path is None else path
    if not target_path or not os.path.isfile(target_path):
        return 0
    try:
        with open(target_path, "r", encoding="utf-8") as fh:
            raw_text = fh.read().strip()
        if not raw_text:
            return 0
        parsed = json.loads(raw_text)
        if not isinstance(parsed, list):
            return 0
        restored = [_deserialize_failed_job_record(r) for r in parsed[-_MAX_FAILED_JOBS:] if isinstance(r, dict)]
        _bot.failed_jobs = restored
        return len(restored)
    except Exception as exc:
        LOGS.warning(f"[failed_jobs] Failed to load {target_path}: {exc}")
        return 0


def _record_failed_job(
    queue_id: Any,
    name: str,
    reason: str,
    *,
    job_val: Any = None,
    err_type: str = "ERROR",
) -> None:
    """Record a categorized failed job entry in `_bot.failed_jobs` and persist to disk/Mongo."""
    failed_list = getattr(_bot, "failed_jobs", None)
    if not isinstance(failed_list, list):
        failed_list = []
        _bot.failed_jobs = failed_list

    # Replace existing entry for same queue_id cleanly
    failed_list[:] = [item for item in failed_list if item.get("queue_id") != queue_id]

    snapshot = None
    if isinstance(job_val, (list, tuple)) and len(job_val) >= 3:
        try:
            u_id = job_val[1][0] if isinstance(job_val[1], (list, tuple)) and job_val[1] else None
            snapshot = [job_val[0], (u_id, None), copy.deepcopy(job_val[2])]
        except Exception:
            snapshot = None

    meta_snap = None
    try:
        meta_map = getattr(_bot, "queue_meta", None)
        if isinstance(meta_map, dict) and queue_id in meta_map and isinstance(meta_map[queue_id], dict):
            meta_snap = copy.deepcopy(meta_map[queue_id])
    except Exception:
        meta_snap = None

    cat, is_trans = classify_failure_category(str(reason or ""), str(err_type or "ERROR"))
    failed_list.append(
        {
            "queue_id": queue_id,
            "name": str(name or "unknown"),
            "reason": str(reason or "Unknown failure")[:240],
            "err_type": str(err_type or "ERROR"),
            "category": cat,
            "is_transient": is_trans,
            "timestamp": time.time(),
            "job_entry": snapshot,
            "queue_meta": meta_snap,
        }
    )
    from bot.utils.quarantine_utils import record
    if record(failed_list[-1]):
        failed_list.pop()
    if len(failed_list) > _MAX_FAILED_JOBS:
        del failed_list[: len(failed_list) - _MAX_FAILED_JOBS]
    persist_failed_jobs()


async def _wait_if_paused_for_encode(status_msg: Any = None) -> None:
    """Pause safely before FFmpeg spawn or post-encode using status/log msg, never user media."""
    if not _bot.paused:
        return
    if get_pause_status() == "rss" and len(_bot.paused) == 1:
        return
    if status_msg is not None:
        await enpause(status_msg)
        return
    while _bot.paused:
        if get_pause_status() == "rss" and len(_bot.paused) == 1:
            break
        await asyncio.sleep(10)


def _is_quiet_mode() -> bool:
    return bool(getattr(_bot, "quiet_mode", getattr(conf, "QUIET_MODE", False)))


def _ensure_quiet_stats() -> dict[str, Any]:
    st = getattr(_bot, "quiet_stats", None)
    if not isinstance(st, dict):
        st = {
            "ok": 0,
            "failed": 0,
            "saved_bytes": 0,
            "started_at": None,
            "dashboard_msg": None,
            "last_dash_edit": 0.0,
            "last_milestone_total": 0,
        }
        _bot.quiet_stats = st
    st.setdefault("last_milestone_total", 0)
    return st


def _ensure_run_session() -> dict[str, Any]:
    rs = getattr(_bot, "run_session", None)
    if not isinstance(rs, dict):
        rs = {
            "started_ts": None,
            "completed_count": 0,
            "failed_count": 0,
            "total_in_bytes": 0,
            "total_out_bytes": 0,
            "largest_file": None,
            "auto_healed_count": 0,
            "storm_events_count": 0,
        }
        _bot.run_session = rs
    return rs


def _reset_run_session() -> None:
    rs = _ensure_run_session()
    rs["started_ts"] = None
    rs["completed_count"] = 0
    rs["failed_count"] = 0
    rs["total_in_bytes"] = 0
    rs["total_out_bytes"] = 0
    rs["largest_file"] = None
    rs["auto_healed_count"] = 0
    rs["storm_events_count"] = 0


def _record_quiet_job_outcome(
    *,
    ok: bool,
    saved_bytes: int = 0,
    name: str = "",
    input_bytes: int = 0,
    output_bytes: int = 0,
    auto_healed: bool = False,
    chat_id: Any = None,
) -> None:
    rs = _ensure_run_session()
    now_ts = time.time()
    if rs.get("started_ts") is None:
        rs["started_ts"] = now_ts
    in_b = max(0, int(input_bytes or 0))
    out_b = max(0, int(output_bytes or 0))
    if ok:
        rs["completed_count"] = int(rs.get("completed_count") or 0) + 1
        rs["total_in_bytes"] = int(rs.get("total_in_bytes") or 0) + in_b
        rs["total_out_bytes"] = int(rs.get("total_out_bytes") or 0) + out_b
        if in_b > 0:
            cur_largest = rs.get("largest_file")
            if not isinstance(cur_largest, dict) or in_b > int(cur_largest.get("bytes") or 0):
                rs["largest_file"] = {"name": str(name or "output")[:90], "bytes": in_b}
    else:
        rs["failed_count"] = int(rs.get("failed_count") or 0) + 1
    if auto_healed:
        rs["auto_healed_count"] = int(rs.get("auto_healed_count") or 0) + 1

    if not _is_quiet_mode():
        return
    st = _ensure_quiet_stats()
    if st.get("started_at") is None:
        st["started_at"] = now_ts
    if ok:
        st["ok"] = int(st.get("ok") or 0) + 1
        st["saved_bytes"] = int(st.get("saved_bytes") or 0) + max(0, int(saved_bytes or 0))
    else:
        st["failed"] = int(st.get("failed") or 0) + 1


async def _update_quiet_dashboard(
    chat_id: Any,
    *,
    active_name: str,
    stage: str,
    force: bool = False,
) -> None:
    """Create or update the single pinned Quiet Mode batch dashboard (<= 1 edit per 60s)."""
    if not _is_quiet_mode() or not getattr(_bot, "quiet_dashboard", True) or not chat_id:
        return
    st = _ensure_quiet_stats()
    if st.get("started_at") is None:
        st["started_at"] = time.time()
    now_mono = time.monotonic()
    dash_msg = st.get("dashboard_msg")
    if dash_msg is not None and not force and (now_mono - float(st.get("last_dash_edit") or 0.0)) < 60.0:
        return

    from bot.utils.queue_utils import estimate_queue_totals

    q_map = get_queue()
    q_tot = estimate_queue_totals(q_map)
    q_pref = "~" if q_tot["approx"] else ""
    text = (
        f"<b>🤫 Quiet Mode Live Dashboard</b>\n\n"
        f"<b>• Active Job:</b> <code>{html_escape(active_name)}</code> (<i>{html_escape(stage)}</i>)\n"
        f"<b>• Remaining Queue:</b> <code>{len(q_map)}</code> | "
        f"<b>ETA:</b> <code>{q_pref}{html_escape(q_tot['eta_str'])}</code> (~<code>{html_escape(q_tot['finish_clock'])}</code>)\n"
        f"<b>• Session Progress:</b> <code>✅ {st.get('ok', 0)}</code> | "
        f"<code>❌ {st.get('failed', 0)}</code> | "
        f"<b>Saved:</b> <code>{html_escape(hbs(st.get('saved_bytes', 0)))}</code>"
    )
    try:
        if dash_msg is None:
            sent = await tg_gate.execute(
                tele.send_message,
                chat_id,
                text,
                parse_mode="html",
                max_retries=1,
                max_wait=3.0,
                raise_on_flood=False,
            )
            if sent is not None:
                st["dashboard_msg"] = sent
                st["last_dash_edit"] = now_mono
                try:
                    if hasattr(sent, "pin"):
                        await tg_gate.execute(sent.pin, notify=False, max_retries=1, raise_on_flood=False)
                except Exception:
                    pass
        else:
            res = await edit_message(
                dash_msg,
                text,
                force=True,
                min_interval=0.0,
                max_wait=2.0,
                parse_mode="html",
            )
            if res is not None:
                st["last_dash_edit"] = now_mono
    except Exception:
        pass


def _build_mission_recap_card(
    *,
    title: str,
    ok_cnt: int,
    fail_cnt: int,
    started_ts: float,
    total_in_b: int,
    total_out_b: int,
    saved_b: int,
    largest_file: Optional[dict[str, Any]] = None,
    auto_healed: int = 0,
    storm_events: int = 0,
) -> tuple[str, list[list[Any]]]:
    elapsed_str = tf(max(0.0, time.time() - started_ts))
    lines = [
        f"<b>{html_escape(title)}</b>",
        "",
        f"• <b>Completed:</b> <code>{ok_cnt}</code> | <b>Failed:</b> <code>{fail_cnt}</code>",
        f"• <b>Elapsed Time:</b> <code>{html_escape(elapsed_str)}</code>",
    ]
    if total_in_b > 0:
        net_saved = max(0, total_in_b - total_out_b)
        pct = (net_saved / total_in_b) * 100.0
        lines.append(
            f"• <b>Volume:</b> <code>{html_escape(hbs(total_in_b) or '0 B')} → "
            f"{html_escape(hbs(total_out_b) or '0 B')}</code> "
            f"(Saved <code>{html_escape(hbs(net_saved) or '0 B')}</code> · <code>{pct:.1f}%</code>)"
        )
    else:
        lines.append(f"• <b>Net Space Saved:</b> <code>{html_escape(hbs(saved_b) or '0 B')}</code>")
    if isinstance(largest_file, dict) and int(largest_file.get("bytes") or 0) > 0:
        lines.append(
            f"• <b>📦 Largest File:</b> <code>{html_escape(str(largest_file.get('name') or 'file')[:48])}</code> "
            f"(<code>{html_escape(hbs(int(largest_file['bytes'])) or '0 B')}</code>)"
        )
    if auto_healed > 0 or storm_events > 0:
        lines.append(
            f"• <b>🛡️ Auto-Healed (OOM):</b> <code>{auto_healed}</code> | "
            f"<b>⛈ FloodWait Storms:</b> <code>{storm_events}</code>"
        )

    btns: list[list[Any]] = []
    row1 = [ui_button("📊 Chart", data="hst_chart_all", style="primary")]
    if fail_cnt > 0:
        row1.append(ui_button("🔁 Retry Failed", data="fail_all", style="success"))
    row1.append(ui_button("🧹 Clean Disk", data="dsk_tmp", style="default"))
    btns.append(row1)
    if fail_cnt > 0:
        btns.append([ui_button("📜 View Failed Jobs", data="fail_list", style="default")])
    return "\n".join(lines), btns


async def _maybe_send_quiet_digest(chat_id: Any) -> None:
    """Send a single Quiet Mode session summary digest once the queue drains empty."""
    if not _is_quiet_mode() or not chat_id:
        return
    if get_queue():
        return
    st = _ensure_quiet_stats()
    rs = _ensure_run_session()
    ok_cnt = max(int(st.get("ok") or 0), int(rs.get("completed_count") or 0))
    fail_cnt = max(int(st.get("failed") or 0), int(rs.get("failed_count") or 0))
    if ok_cnt == 0 and fail_cnt == 0:
        return

    started_ts = float(st.get("started_at") or rs.get("started_ts") or time.time())
    in_b = int(rs.get("total_in_bytes") or 0)
    out_b = int(rs.get("total_out_bytes") or 0)
    saved_b = int(st.get("saved_bytes") or max(0, in_b - out_b))
    digest_html, btns = _build_mission_recap_card(
        title="📊 Quiet Mode Batch Digest — Mission Complete",
        ok_cnt=ok_cnt,
        fail_cnt=fail_cnt,
        started_ts=started_ts,
        total_in_b=in_b,
        total_out_b=out_b,
        saved_b=saved_b,
        largest_file=rs.get("largest_file"),
        auto_healed=int(rs.get("auto_healed_count") or 0),
        storm_events=int(rs.get("storm_events_count") or 0),
    )
    dash_msg = st.get("dashboard_msg")
    try:
        if dash_msg is not None and hasattr(dash_msg, "unpin"):
            try:
                await tg_gate.execute(dash_msg.unpin, max_retries=1, raise_on_flood=False)
            except Exception:
                pass
        from bot.utils.msg_utils import convert_buttons_to_telethon

        tele_btns = convert_buttons_to_telethon(btns) if btns else None
        await tg_gate.execute(
            tele.send_message,
            chat_id,
            digest_html,
            buttons=tele_btns,
            parse_mode="html",
            max_retries=1,
            max_wait=3.0,
            raise_on_flood=False,
        )
    except Exception:
        pass
    st["ok"] = 0
    st["failed"] = 0
    st["saved_bytes"] = 0
    st["started_at"] = None
    st["dashboard_msg"] = None
    st["last_dash_edit"] = 0.0
    st["last_milestone_total"] = 0
    _reset_run_session()


async def _maybe_send_run_recap(chat_id: Any, *, min_jobs: int = 3) -> bool:
    """Send one Mission Complete recap card after `>= 3` jobs when queue & Stage 3 drain idle (#11)."""
    if not chat_id or _is_quiet_mode():
        return False
    if get_queue():
        return False
    rs = _ensure_run_session()
    ok_cnt = int(rs.get("completed_count") or 0)
    fail_cnt = int(rs.get("failed_count") or 0)
    if (ok_cnt + fail_cnt) < max(1, int(min_jobs)):
        return False

    started_ts = float(rs.get("started_ts") or time.time())
    in_b = int(rs.get("total_in_bytes") or 0)
    out_b = int(rs.get("total_out_bytes") or 0)
    recap_html, btns = _build_mission_recap_card(
        title="🏁 Mission Complete — Batch Run Recap",
        ok_cnt=ok_cnt,
        fail_cnt=fail_cnt,
        started_ts=started_ts,
        total_in_b=in_b,
        total_out_b=out_b,
        saved_b=max(0, in_b - out_b),
        largest_file=rs.get("largest_file"),
        auto_healed=int(rs.get("auto_healed_count") or 0),
        storm_events=int(rs.get("storm_events_count") or 0),
    )
    try:
        from bot.utils.msg_utils import convert_buttons_to_telethon

        tele_btns = convert_buttons_to_telethon(btns) if btns else None
        await tg_gate.execute(
            tele.send_message,
            chat_id,
            recap_html,
            buttons=tele_btns,
            parse_mode="html",
            max_retries=1,
            max_wait=3.0,
            raise_on_flood=False,
        )
    except Exception:
        pass
    _reset_run_session()
    return True


QUIET_MILESTONE_INTERVAL = 25


async def _maybe_send_quiet_milestone_digest(
    chat_id: Any,
    *,
    interval: int = QUIET_MILESTONE_INTERVAL,
) -> bool:
    """Send an incremental Quiet Mode milestone digest every N completed jobs while queue is still non-empty."""
    if not _is_quiet_mode() or not chat_id:
        return False
    q_map = get_queue()
    if not q_map:
        return False
    step = max(1, int(interval or QUIET_MILESTONE_INTERVAL))
    st = _ensure_quiet_stats()
    ok_cnt = int(st.get("ok") or 0)
    fail_cnt = int(st.get("failed") or 0)
    total_done = ok_cnt + fail_cnt
    last_m = int(st.get("last_milestone_total") or 0)
    if total_done < (last_m + step):
        return False

    milestone = (total_done // step) * step
    st["last_milestone_total"] = milestone
    elapsed_str = tf(max(0.0, time.time() - float(st.get("started_at") or time.time())))
    saved_str = hbs(int(st.get("saved_bytes") or 0))
    from bot.utils.queue_utils import estimate_queue_totals

    q_tot = estimate_queue_totals(q_map)
    q_pref = "~" if q_tot["approx"] else ""
    milestone_html = (
        f"<b>🎯 Quiet Mode Milestone — <code>{milestone}</code> Jobs Processed</b>\n\n"
        f"• <b>Session:</b> <code>✅ {ok_cnt}</code> | <code>❌ {fail_cnt}</code> | "
        f"<b>Saved:</b> <code>{html_escape(saved_str)}</code>\n"
        f"• <b>Elapsed:</b> <code>{html_escape(elapsed_str)}</code>\n"
        f"• <b>Remaining Queue:</b> <code>{len(q_map)}</code> | "
        f"<b>ETA:</b> <code>{q_pref}{html_escape(q_tot['eta_str'])}</code> "
        f"(~<code>{html_escape(q_tot['finish_clock'])}</code>)"
    )
    try:
        await tg_gate.execute(
            tele.send_message,
            chat_id,
            milestone_html,
            parse_mode="html",
            max_retries=1,
            max_wait=3.0,
            raise_on_flood=False,
        )
        return True
    except Exception:
        return False


_scope_cooldowns: dict[str, float] = {}
_scope_reentry: dict[str, float] = {}


def _retry_record(meta) -> dict:
    retry = meta.get("retry") if isinstance(meta, dict) else None
    return retry if isinstance(retry, dict) else {}


def _retry_number(value) -> float:
    return float(value) if type(value) in (int, float) else 0.0


def retry_attempts(qid) -> int:
    retry = _retry_record(_bot.queue_meta.get(qid))
    attempts = retry.get("attempts")
    return max(_job_attempts.get(qid, 0), attempts if type(attempts) is int else 0)


def retry_deadlines(*, now=None, include_reentry=True) -> dict[str, float]:
    now = time.time() if now is None else now
    deadlines = {key: deadline for key, deadline in _scope_cooldowns.copy().items() if deadline + 1800 > now}
    for meta in _bot.queue_meta.copy().values():
        retry = _retry_record(meta)
        scope = retry.get("scope")
        if isinstance(scope, str) and scope != "job":
            deadline = _retry_number(retry.get("scope_until", retry.get("eligible_at")))
            deadlines[scope] = max(deadline, deadlines.get(scope, 0))
    if include_reentry:
        for scope, deadline in _scope_reentry.copy().items():
            if deadline > now:
                deadlines[scope] = max(deadline, deadlines.get(scope, 0))
    return deadlines


def _job_failure_scopes(qid):
    meta = _bot.queue_meta.get(qid) or {}
    scopes = {f"source_chat:{qid[0]}"} if isinstance(qid, tuple) and qid else set()
    if isinstance(meta, dict) and meta.get("dc_id") is not None:
        scopes.add(f"dc:{meta['dc_id']}")
    if isinstance(meta, dict):
        scopes.update(f"dest:{target}" for target in (meta.get("upload_targets") or ()))
    scope = _retry_record(meta).get("scope")
    if isinstance(scope, str) and scope != "job":
        scopes.add(scope)
    return scopes


def retry_eligible_at(qid, deadlines=None) -> float:
    if deadlines is None:
        deadlines = retry_deadlines()
    own = _retry_number(_retry_record(_bot.queue_meta.get(qid)).get("eligible_at"))
    return max(own, max((deadlines.get(scope, 0) for scope in _job_failure_scopes(qid)), default=0.0))


def get_next_retry_wake_seconds(queue) -> float | None:
    now = time.time()
    deadlines = retry_deadlines(now=now)
    future = [retry_eligible_at(qid, deadlines) - now for qid in queue]
    return min((delay for delay in future if delay > 0), default=None)


def _stagger_retry_scope(qid, *, now=None):
    now = time.time() if now is None else now
    deadlines = retry_deadlines(now=now, include_reentry=False)
    for scope in _job_failure_scopes(qid) & deadlines.keys():
        if deadlines[scope] <= now < deadlines[scope] + 1800:
            _scope_reentry[scope] = now + random.uniform(1, 3)


def defer_retry(qid, reason: str, *, scope="job", now=None) -> bool:
    if qid not in get_queue():
        return False
    attempts = retry_attempts(qid) + 1
    if attempts >= MAX_JOB_RETRIES:
        return False
    now = time.time() if now is None else now
    for mapping in (_scope_cooldowns, _scope_reentry):
        for key, expiry in list(mapping.items()):
            if expiry + 1800 < now:
                del mapping[key]
    deadline = now + min(1800, 60 * 2 ** min(attempts - 1, 4) * random.uniform(.85, 1.15))
    if scope != "job":
        deadline = max(deadline, _scope_cooldowns.get(scope, 0))
        _scope_cooldowns[scope] = deadline
    _bot.queue_meta.setdefault(qid, {})["retry"] = {
        "eligible_at": deadline, "scope_until": deadline, "scope": scope,
        "attempts": attempts, "last_reason": reason[:160],
    }
    _job_attempts[qid] = attempts
    return True


def upload_retry_scope(results) -> str:
    targets = {getattr(r, "destination", None) for r in results if getattr(r, "retryable", False)}
    targets.discard(None)
    return f"dest:{targets.pop()}" if len(targets) == 1 else "job"


def get_next_processable_job(queue, *, exclude_qids=None, claim=False):
    """
    Inspects queue items in their existing FIFO order and returns the first
    job that the current deployment can actually process.

    Unsupported URL/torrent jobs (requiring external daemons that are offline)
    and jobs currently in-flight in Stage 3 (`upload_pipeline.in_flight_qids`)
    are bypassed without deleting or mutating them in MongoDB.

    Returns:
        (queue_id, job_entry) if a processable job is found, else (None, None).
    """
    if not queue:
        return None, None
    if getattr(_bot, "draining", False) or getattr(_bot, "abtest_active", False) or "maintenance" in getattr(_bot, "paused", []):
        return None, None
    schedule = any(getattr(_bot, k, False) for k in ("quick_wins_first", "series_grouping_enabled", "day_night_size_split"))
    eligible = []
    excluded = set(exclude_qids) if exclude_qids is not None else set()
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        excluded.update(upload_pipeline.in_flight_qids)
    except Exception:
        pass
    deadlines = retry_deadlines()
    now = time.time()
    for q_id, q_val in queue.items():
        if q_id in excluded or retry_eligible_at(q_id, deadlines) > now:
            continue
        try:
            # Structure: [name, (sender_id, message), (v, f, m, n, (ani, uri))]
            v_f = q_val[2]
            au = v_f[4]
            uri = au[1]
        except (IndexError, KeyError, TypeError):
            uri = None

        # Processable jobs are direct Telegram media uploads where uri is None/empty
        if not uri:
            if _bot.quarantine:
                from bot.utils.quarantine_utils import key as quarantine_key
                if _bot.quarantine.get(quarantine_key(q_id), {}).get("held"):
                    continue
            if not schedule:
                return q_id, q_val
            eligible.append((q_id, q_val))

    if eligible:
        from bot.utils.queue_intel import choose
        return choose(eligible, _bot, claim=claim)
    return None, None


_prev_pass_dl_paths: dict[Any, str] = {}


async def _prepare_retry_state(
    queue_id,
    download,
    download_ready: bool,
    dl: str | None,
    self_cached: bool,
    using_cached_self: bool,
    used_prefetch: bool = False,
) -> tuple[bool, bool]:
    """Determine whether ejob state & downloaded input should survive a transient retry."""
    if ejob.pending() is None:
        if getattr(ejob, "prev_dl_client", None) is download:
            ejob.prev_dl_client = None
        return False, False
    reusable_dl = bool(
        download_ready
        and dl
        and file_exists(dl)
        and (
            (
                download is not None
                and (self_cached or using_cached_self or getattr(ejob, "prev_dl_client", None) is download)
                and not getattr(download, "download_error", None)
                and not getattr(download, "is_cancelled", False)
            )
            or used_prefetch
        )
    )
    if reusable_dl:
        if download is not None:
            ejob.prev_dl_client = download
        await cache_dl(cached=True, active_queue_id=queue_id)
        return True, True
    if download is not None and getattr(ejob, "prev_dl_client", None) is download:
        ejob.prev_dl_client = None
    return True, False


def _disambiguate_protected_out_path(
    out_path: str,
    *,
    queue_id: Any,
    upload_pipeline: Any = None,
) -> str:
    """Return a non-colliding output path if `out_path` conflicts with another job's
    preserved journal checkpoint or an active Stage 3 upload path.
    """
    if not out_path:
        return out_path
    protected: set[str] = set()
    try:
        from bot.utils.journal_utils import get_protected_journal_paths

        other_qids = [k for k in get_queue() if k != queue_id]
        protected.update(get_protected_journal_paths(valid_queue_ids=other_qids))
    except Exception:
        pass
    if upload_pipeline is not None:
        try:
            protected.update(upload_pipeline.active_paths())
        except Exception:
            pass
    if not protected:
        return out_path

    def _is_protected(path_str: str) -> bool:
        try:
            norm_real = os.path.normcase(os.path.realpath(path_str))
        except OSError:
            norm_real = ""
        try:
            norm_abs = os.path.normcase(os.path.abspath(str(path_str)))
        except OSError:
            norm_abs = str(path_str)
        return (bool(norm_real) and norm_real in protected) or (norm_abs in protected)

    if not _is_protected(out_path):
        return out_path

    stem, ext = split_ext(out_path)
    short_hash = hashlib.sha1(f"{queue_id}:{out_path}".encode("utf-8", errors="ignore")).hexdigest()[:6]
    cand = f"{stem}_{short_hash}{ext}"
    attempt = 0
    while _is_protected(cand) or os.path.exists(cand):
        attempt += 1
        cand = f"{stem}_{short_hash}_{attempt}{ext}"
    LOGS.warning(
        f"[thing] Output path collides with protected checkpoint/active Stage 3 path; "
        f"disambiguating {out_path} -> {cand}"
    )
    return cand


async def execute_encode_with_fallback(
    *,
    cmd,
    dl: str,
    out: str,
    enc_id: str,
    sender,
    sender_id,
    msg_t,
    op,
    input_duration: float,
    stime: float,
):
    """Run encode stage with stall-retry, HW->SW startup fallback, and OOM retry."""
    async def _run_attempt(attempt_cmd, label: str = "Encoder"):
        enc_obj = encoder(enc_id, sender, msg_t, op, True, duration=input_duration, client=pyro)
        entered_wait = False
        await enc_obj.start(attempt_cmd)
        try:
            try:
                await enc_obj.callback(dl, out, msg_t, sender_id, stime=stime)
            except Exception as e:
                LOGS.warning(f"[thing] {label} callback UI error (non-fatal): {e}")
            entered_wait = True
            out_b, err_b = await enc_obj.await_completion()
            return enc_obj, out_b, err_b
        finally:
            if not entered_wait:
                try:
                    grace = 1.2 if getattr(_bot, "shutting_down", False) else 10.0
                    await enc_obj.abort_unawaited(grace_timeout=grace)
                except Exception:
                    pass

    final_cmd = cmd
    encode, stdout, stderr = await _run_attempt(final_cmd, "Encoder")

    if getattr(_bot, "shutting_down", False):
        try:
            setattr(encode, "_oom_fallback_used", False)
        except Exception:
            pass
        return encode, stdout, stderr, final_cmd, False

    stall_retries = 0
    while (
        getattr(encode, "_stall_action", None) == "retry"
        and stall_retries < 2
        and not getattr(_bot, "shutting_down", False)
    ):
        stall_retries += 1
        LOGS.warning(f"[thing] Retrying stalled encode attempt {stall_retries}/2 for {dl}")
        s_remove(out)
        stall_notice = (
            f"<b>🔁 Retrying Stalled Encode</b> (<code>attempt {stall_retries}/2</code>)…"
        )
        for target_msg in (msg_t, op):
            if target_msg:
                try:
                    await tg_gate.safe_edit_message(
                        target_msg,
                        stall_notice,
                        force=True,
                        max_wait=2.0,
                        raise_on_flood=False,
                        priority=tg_gate.PRIORITY_HIGH,
                        parse_mode="html",
                    )
                except Exception:
                    pass
        encode, stdout, stderr = await _run_attempt(final_cmd, "Stall-retry encoder")

    if getattr(_bot, "shutting_down", False):
        try:
            setattr(encode, "_oom_fallback_used", False)
        except Exception:
            pass
        return encode, stdout, stderr, final_cmd, False

    if getattr(encode, "_stall_action", None) == "retry" and stall_retries >= 2:
        LOGS.error(f"[thing] Stall retry limit reached (2/2) for {dl}; failing current encode.")
        cap_notice = "<b>⚠️ Stall Retry Limit Reached (2/2).</b> Failing current encode."
        for target_msg in (msg_t, op):
            if target_msg:
                try:
                    await tg_gate.safe_edit_message(
                        target_msg,
                        cap_notice,
                        force=True,
                        max_wait=2.0,
                        raise_on_flood=False,
                        priority=tg_gate.PRIORITY_HIGH,
                        parse_mode="html",
                    )
                except Exception:
                    pass

    hw_fallback_used = False
    _watchdog_killed = (
        getattr(encode, "_killed_by_watchdog", False) is True
        or getattr(encode, "_stall_action", None) in ("retry", "skip")
    )
    if (
        encode.process
        and encode.process.returncode != 0
        and not encode.is_cancelled
        and not _watchdog_killed
        and not getattr(_bot, "shutting_down", False)
        and getattr(_bot, "hw_sw_fallback", getattr(conf, "HW_SW_FALLBACK", True))
    ):
        stderr_text = (
            encode.get_stderr_text()
            if hasattr(encode, "get_stderr_text")
            else stderr.decode("utf-8", errors="replace")
        )
        if detect_hw_encoder_failure(stderr_text, getattr(encode, "_progress_state", None), cmd):
            sw_cmd, codec_pair = rewrite_hw_to_sw_command(cmd)
            if codec_pair is not None:
                hw_c, sw_c = codec_pair
                LOGS.warning(
                    f"[thing] HW encoder ({hw_c}) failed at startup (0 frames); "
                    f"auto-falling back to software ({sw_c})."
                )
                s_remove(out)
                notice = (
                    f"⚠️ **HW encoder** `{hw_c}` **failed at startup (0 frames).**\n"
                    f"🔄 **Retrying with software encoder** `{sw_c}`…"
                )
                for target_msg in (msg_t, op):
                    if target_msg:
                        try:
                            await tg_gate.safe_edit_message(
                                target_msg,
                                notice,
                                force=True,
                                max_wait=2.0,
                                raise_on_flood=False,
                                priority=tg_gate.PRIORITY_HIGH,
                            )
                        except Exception:
                            pass

                hw_fallback_used = True
                final_cmd = sw_cmd
                encode, stdout, stderr = await _run_attempt(sw_cmd, "Fallback encoder")

    if getattr(_bot, "shutting_down", False):
        try:
            setattr(encode, "_oom_fallback_used", False)
        except Exception:
            pass
        return encode, stdout, stderr, final_cmd, hw_fallback_used

    oom_fallback_used = False
    _watchdog_killed = (
        getattr(encode, "_killed_by_watchdog", False) is True
        or getattr(encode, "_stall_action", None) in ("retry", "skip")
    )
    if (
        encode.process
        and encode.process.returncode != 0
        and not encode.is_cancelled
        and not _watchdog_killed
        and not getattr(_bot, "shutting_down", False)
    ):
        stderr_text = (
            encode.get_stderr_text()
            if hasattr(encode, "get_stderr_text")
            else stderr.decode("utf-8", errors="replace")
        )
        if detect_oom_failure(encode.process.returncode, stderr_text):
            oom_cmd, oom_changed, oom_note = build_low_memory_command(final_cmd)
            if oom_changed:
                LOGS.warning(
                    f"[thing] FFmpeg OOM/SIGKILL detected (rc={encode.process.returncode}); "
                    f"retrying once with low-memory profile ({oom_note})."
                )
                s_remove(out)
                oom_notice = (
                    f"<b>⚠️ Out-of-Memory (exit <code>{encode.process.returncode}</code>) detected.</b>\n"
                    f"🔄 <b>Retrying with reduced memory settings</b> (<code>{html_escape(oom_note)}</code>)…"
                )
                for target_msg in (msg_t, op):
                    if target_msg:
                        try:
                            await tg_gate.safe_edit_message(
                                target_msg,
                                oom_notice,
                                force=True,
                                max_wait=2.0,
                                raise_on_flood=False,
                                priority=tg_gate.PRIORITY_HIGH,
                                parse_mode="html",
                            )
                        except Exception:
                            pass
                oom_fallback_used = True
                final_cmd = oom_cmd
                encode, stdout, stderr = await _run_attempt(oom_cmd, "OOM-retry encoder")

    try:
        setattr(encode, "_oom_fallback_used", oom_fallback_used)
    except Exception:
        pass
    return encode, stdout, stderr, final_cmd, hw_fallback_used


def job_lineage(info, result, chat_id):
    message = getattr(result, "message", None)
    mid = getattr(message, "id", None)
    data = dict(info or {})
    if isinstance(mid, int):
        data.update(output_chat=chat_id, output_msg=mid)
    for prefix in ("source", "output"):
        chat = str(data.get(prefix + "_chat", ""))
        msg = data.get(prefix + "_msg")
        if chat.startswith("-100") and msg:
            data[prefix + "_link"] = f"https://t.me/c/{chat[4:]}/{msg}"
    return data


async def thing():
    from bot.workers.auto.pipeline import (
        PipelineShuttingDownError,
        UploadJobContext,
        is_pipeline_overlap_enabled,
        isolate_thumb_for_upload,
        upload_pipeline,
    )

    post_encode_stages = ("ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO")
    lookup_error = False
    download = None
    download_ready = False
    download_unregistered = False
    handed_off_to_pipeline = False
    isolated_thumb = None
    self_cached = False
    using_cached_self = False
    used_prefetch = False
    resumed_stage = None
    resumed_out_path = None
    _ckpt_uploaded_targets: set[str] = set()
    _pass_idx = 0
    target_size_note = None
    keep_ejob_state = False
    keep_cached_download = False
    keep_job_map = False
    keep_journal_ckpt = False
    queue_id = None
    _id = None
    _log_enc_id = None
    msg_t = None
    op = None
    out = None
    o_out = None
    _out = None
    dl = None
    kept_original_path = False
    dump_task = None
    forward_task = None
    encode = None
    _hardsub_tmp_dir = None
    try:
        while get_var("paused"):
            await asyncio.sleep(10)
        queue = get_queue()
        if not queue:
            await asyncio.sleep(1.5)
            return
        while True:
            queue_no = len(queue)
            await asyncio.sleep(2)
            if len(queue) <= queue_no:
                break
            await asyncio.sleep(10)
        # Guard against race: queue may have been emptied between stability check and access
        if not queue:
            await asyncio.sleep(1.5)
            return
        async with queue_lock:
            job = (get_next_processable_job(queue, claim=True)
                   if _bot.quick_wins_first or _bot.series_grouping_enabled else get_next_processable_job(queue))
            if job[0] is not None:
                _stagger_retry_scope(job[0])
        if not job or not job[0]:
            await asyncio.sleep(5)
            return
        queue_id, job_val = job
        einfo.queue_id = queue_id
        chat_id, msg_id = queue_id
        source_msg_id = resolve_source_msg_id(msg_id)
        download = None
        log_channel = conf.LOG_CHANNEL
        name, u_msg, v_f = job_val
        v, f, m, n, au = v_f
        ani = au[0]
        einfo.uri = au[1]
        if ejob.busy and getattr(ejob, "owner_qid", None) not in (None, queue_id):
            ejob.reset(force=True)
        if not ejob.busy:
            ejob.capture_snapshots()
            ejob.owner_qid = queue_id
            ejob.busy = True
        param_file = ejob.pending()
        sender_id, message = u_msg
        is_batch = m[1].lower() == "batch."
        direct_telegram = not einfo.uri and not is_batch and not einfo.qbit
        can_lookup_source = chat_id is not None and source_msg_id is not None
        if not message or (
            direct_telegram and (getattr(message, "empty", False) is True or not getattr(message, "media", None))
        ):
            if can_lookup_source:
                try:
                    message = await asyncio.wait_for(
                        tg_gate.execute(
                            pyro.get_messages, chat_id, source_msg_id, max_retries=2,
                            max_wait=5.0, raise_on_flood=False,
                        ),
                        timeout=15,
                    )
                except Exception:
                    lookup_error = True
        else:
            try:
                message._client = pyro
            except Exception:
                pass

        # The gate can return None when it suppresses FloodWait. Telegram returns
        # a Message with empty=True for a confirmed missing message.
        if direct_telegram and can_lookup_source and (lookup_error or message is None):
            lookup_error = True
            keep_journal_ckpt = keep_job_map = True
            ejob.reset(force=True)
            LOGS.warning(
                "[thing] Transient Telegram lookup failure for queue_id=%s; preserving job in queue",
                queue_id,
            )
            reason = "Transient Telegram source lookup failure"
            if not defer_retry(queue_id, reason, scope=f"source_chat:{chat_id}"):
                _record_failed_job(queue_id, name, reason, job_val=job_val, err_type="TRANSIENT_NET")
                skip(queue_id, force=True)
            await save2db()
            return
        if direct_telegram and message is not None:
            dc_id = telegram_media_dc(message)
            if dc_id is not None:
                _bot.queue_meta.setdefault(queue_id, {})["dc_id"] = dc_id
        source_missing = direct_telegram and (
            getattr(message, "empty", False) is True or not getattr(message, "media", None)
        )

        # Batches shenanigans
        if is_batch:
            einfo.batch = einfo.qbit = True
            file_name, index, name = get_downloadable_batch(queue_id)
            einfo.select = index
            n = None  # To prevent hell from breaking loose
            if name is None:
                einfo.batch = None
                skip(queue_id, force=True)
                await save2db()
                await save2db("batches")
                await asyncio.sleep(2)
                return

        try:
            from bot.utils.journal_utils import (
                clear_checkpoint as _clear_ckpt_early,
                get_completed_passes,
                load_valid_checkpoint,
                make_template_hash,
                record_checkpoint,
            )

            _completed_passes = get_completed_passes(
                queue_id,
                batch_select=einfo.select,
                source_name=name,
            )
            if _completed_passes:
                while param_file and _compute_pass_index(ejob) in _completed_passes:
                    ejob.done()
                    param_file = ejob.pending()
                if not param_file:
                    LOGS.info(f"[thing] All passes already completed in journal for queue_id={queue_id}; finalizing.")
                    skip(queue_id, force=True)
                    _clear_ckpt_early(queue_id)
                    mark_file_as_done(einfo.select, queue_id)
                    await save2db()
                    await save2db("batches")
                    return
            _pass_idx = _compute_pass_index(ejob)
            _ckpt = load_valid_checkpoint(
                queue_id,
                pass_index=_pass_idx,
                batch_select=einfo.select,
                source_name=name,
            )
        except Exception:
            _pass_idx = _compute_pass_index(ejob)
            _ckpt = None

        checkpoint_has_output = bool(
            _ckpt
            and _ckpt.get("stage") in post_encode_stages
            and file_exists(_ckpt.get("out_path"))
        )
        resume_without_message = source_missing and checkpoint_has_output
        if source_missing:
            if not resume_without_message:
                LOGS.error(
                    "[thing] Source Telegram media message is missing, deleted, or empty | queue_id=%s",
                    queue_id,
                )
                skip(queue_id, force=True)
                mark_file_as_done(einfo.select, queue_id)
                await save2db()
                await save2db("batches")
                await asyncio.sleep(2)
                return
            message = None

        _variant_fp = None
        if getattr(_bot, "reuse_exact_variant", conf.REUSE_EXACT_VARIANT):
            nani, _job_preset_name, _pre_cmd = _resolve_encode_template(queue_id, param_file)
            try:
                _variant_fp = exact_variant_recipe(queue_id, job_val, nani, _job_preset_name, message)
            except (TypeError, ValueError, OSError):
                _variant_fp = None
        if _variant_fp and not _ckpt:
            from bot import bot_id
            from bot.utils.history_utils import lookup_exact_variant_receipt
            from bot.workers.uploaders.coordinator import deliver_cached_variant

            media = getattr(message, "video", None) or getattr(message, "document", None)
            receipt = lookup_exact_variant_receipt(media.file_unique_id, _variant_fp, bot_id=int(bot_id))
            if receipt:
                spoiler = (_bot.queue_meta.get(queue_id) or {}).get("spoiler")
                if spoiler is None:
                    spoiler = getattr(_bot, "spoiler_mode", conf.UVS)
                delivered = await deliver_cached_variant(
                    message, chat_id, receipt, sender_id=sender_id, spoiler=bool(spoiler),
                )
                if delivered:
                    skip(queue_id, force=True)
                    mark_file_as_done(einfo.select, queue_id)
                    saved_queue = await save2db()
                    saved_batches = await save2db("batches")
                    if saved_queue is False or saved_batches is False:
                        LOGS.critical("[thing] Could not persist cached delivery retirement for %s", queue_id)
                    _bot.reused_variants = getattr(_bot, "reused_variants", 0) + 1
                    LOGS.info("[thing] Reused variant for %s · avoided %s input bytes and %.1fs encoding",
                              queue_id, receipt.get("saved_bytes", 0), float(receipt.get("encode_sec") or 0))
                    return

        min_free_gb = float(getattr(conf, "DISK_MIN_FREE_GB", 2.0) or 0.0)
        gib = 1024 ** 3
        incoming_bytes = 0
        if min_free_gb > 0 and not (_ckpt and (_ckpt.get("dl_path") or checkpoint_has_output)):
            for media in (getattr(message, "video", None), getattr(message, "document", None)):
                size = getattr(media, "file_size", None)
                if type(size) is int and size > 0:
                    incoming_bytes = size
                    break
        # Reserve the input plus modest output headroom. Existing Stage 3 files are
        # already reflected in free space, so count only future split scratch.
        required_gb = min_free_gb + (incoming_bytes + min(incoming_bytes // 4, gib)) / gib
        if min_free_gb > 0 and upload_pipeline.is_active:
            scratch_gb = upload_pipeline.estimated_split_scratch_bytes() / gib
            await upload_pipeline.ensure_disk_headroom(
                extra_gb=max(1.5, scratch_gb),
                min_free_gb=required_gb,
                disk_status_fn=get_disk_guard_status,
            )
            if incoming_bytes:
                required_gb += upload_pipeline.estimated_split_scratch_bytes() / gib

        # Pre-download disk-space guard (keeps job safely queued & pauses bot cleanly)
        if min_free_gb > 0:
            try:
                d_guard = await check_disk_guard_fast(get_disk_guard_status, min_free_gb=required_gb)
                if not d_guard["ok"] or d_guard["free_gb"] < required_gb:
                    LOGS.critical(
                        f"[thing] Disk-Space Guard triggered: free={d_guard['free_gb']:.2f} GiB < "
                        f"required={required_gb:.2f} GiB. Pausing bot and preserving job {queue_id}."
                    )
                    keep_journal_ckpt = _ckpt is not None
                    keep_job_map = True
                    alert_html = (
                        f"🚨 <b>Low Disk Space Guard Triggered!</b>\n"
                        f"Free space: <code>{d_guard['free_gb']:.2f} GiB</code> "
                        f"(minimum required: <code>{required_gb:.2f} GiB</code>)\n\n"
                        f"Job <code>{html_escape(name)}</code> was preserved in the queue and bot encoding is paused.\n"
                        f"Use <code>/disk</code> to clean workspace space, then run <code>/pause off</code>."
                    )
                    try:
                        l_msg = await bc_msg(alert_html, parse_mode="html")
                    except Exception:
                        l_msg = []
                    try:
                        entime.pause_indefinitely(l_msg)
                    except Exception:
                        pass
                    return
            except Exception as _dg_exc:
                LOGS.warning(f"[thing] Disk guard check failed (continuing): {_dg_exc}")

        quiet_mode = _is_quiet_mode()
        if quiet_mode:
            msg_p = None
            msg_t = None
            await _update_quiet_dashboard(chat_id, active_name=name, stage="Downloading", force=False)
        else:
            msg_p = await tg_gate.send_status_message(chat_id, message, "`Waiting for download handler…`")
            msg_t = msg_p

        # Extract canonical chat and message identifiers across Pyrogram, wzgram, and Telethon
        if msg_p:
            target_c_id = extract_chat_id(msg_p, fallback=chat_id)
            target_m_id = extract_message_id(msg_p, fallback=source_msg_id)
        else:
            target_c_id = extract_chat_id(message, fallback=chat_id)
            if isinstance(msg_id, str) and msg_id.strip():
                target_m_id = msg_id.strip()
            else:
                target_m_id = extract_message_id(message, fallback=source_msg_id)

        # If chat ID or message ID genuinely cannot be resolved, fail the job once with clear diagnostic
        if target_c_id is None or target_m_id is None:
            LOGS.error(
                f"[thing] FATAL: Could not resolve valid chat_id or message_id for job | "
                f"queue_id={queue_id} | msg_p={msg_p} | target_c_id={target_c_id} | target_m_id={target_m_id}"
            )
            skip(queue_id, force=True)
            mark_file_as_done(einfo.select, queue_id)
            await save2db()
            await save2db("batches")
            await asyncio.sleep(2)
            return

        ejob.id = _id = f"{target_c_id}:{target_m_id}"
        sender_id_num = sender_id
        if not sender_id_num or str(sender_id_num).startswith("-100"):
            sender_id_num = 777000
        else:
            try:
                sender_id_num = int(sender_id_num)
            except Exception:
                sender_id_num = 777000

        try:
            sender = await tg_gate.get_cached_user(pyro, sender_id_num)
        except Exception:
            sender = None

        if not sender:
            class _FallbackSender:
                def __init__(self, uid):
                    self.id = uid
                    self.first_name = f"User {uid}"
                    self.username = None

                def mention(self, style="md"):
                    return f"[{self.first_name}](tg://user?id={self.id})"

            sender = _FallbackSender(sender_id_num)

        op = None
        if chat_id == log_channel:
            try:
                await tg_gate.execute(
                    tele.send_message,
                    log_channel,
                    "**#WARNING: Logging disabled!**\nReason: `Encoding in log_channel`",
                    max_retries=1,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                pass
        elif log_channel:
            try:
                op = await tg_gate.execute(
                    tele.send_message,
                    log_channel,
                    f"[{sender.first_name}](tg://user?id={sender_id_num}) `Currently Downloading A Video…`",
                    max_retries=1,
                    max_wait=5.0,
                    raise_on_flood=False,
                )
            except Exception:
                op = None

        try:
            dl = safe_join_under("downloads", name)
            if upload_pipeline.is_active and dl:
                await upload_pipeline.wait_if_path_conflicts(dl)
            if einfo.uri:
                if m[0] == "qbit":
                    einfo.qbit = True
                    if m[1].split()[0].lower() == "select.":
                        einfo.select = int(m[1].split()[1])

            _ckpt_stage = str((_ckpt or {}).get("stage") or "").upper()
            _ckpt_has_dl = bool(_ckpt and _ckpt.get("dl_path") and file_exists(_ckpt["dl_path"]))
            _ckpt_has_out = bool(
                _ckpt
                and _ckpt_stage in post_encode_stages
                and _ckpt.get("out_path")
                and file_exists(_ckpt["out_path"])
            )
            if _ckpt and (_ckpt_has_dl or _ckpt_has_out):
                if _ckpt.get("dl_path"):
                    dl = _ckpt["dl_path"]
                resumed_stage = _ckpt.get("stage")
                resumed_out_path = (
                    _ckpt.get("out_path") if _ckpt_stage in post_encode_stages else None
                )
                _ckpt_uploaded_targets = (
                    {str(t).lower() for t in (_ckpt.get("uploaded_targets") or []) if t}
                    if _ckpt_stage in post_encode_stages
                    else set()
                )
                _prev_dl = getattr(ejob, "prev_dl_client", None)
                if _prev_dl is not None and _ckpt_has_dl:
                    download = _prev_dl
                    try:
                        _prev_p = getattr(_prev_dl, "path", None)
                        if _prev_p and os.path.abspath(str(_prev_p)) == os.path.abspath(str(dl)):
                            using_cached_self = True
                    except OSError:
                        pass
                einfo.cached_dl = True
                download_ready = True
                sdt = time.time()
                LOGS.info(
                    f"[journal] Resuming queue_id={queue_id} from {resumed_stage} checkpoint "
                    f"(dl={dl}, dl_present={_ckpt_has_dl})"
                )
                if msg_p:
                    try:
                        await tg_gate.safe_edit_message(
                            msg_p,
                            f"<b>♻️ Resuming from <code>{html_escape(resumed_stage)}</code> checkpoint…</b>",
                            force=True,
                            parse_mode="html",
                            priority=tg_gate.PRIORITY_HIGH,
                        )
                    except Exception:
                        pass
            else:
                if await cache_dl(check=True, active_queue_id=queue_id):
                    raise (AlreadyDl)

                sdt = time.time()
                if msg_p and (einfo.uri or einfo.qbit):
                    try:
                        await tg_gate.safe_edit_message(
                            msg_p,
                            "`Starting download…`",
                            priority=tg_gate.PRIORITY_LOW,
                        )
                    except Exception:
                        pass
                download = downloader(
                    sender_id_num, op, _id, uri=einfo.uri, dl_info=True, qbit=einfo.qbit
                )
                download._sender = sender
                downloaded = await download.start(
                    name, None, message, msg_p, select=einfo.select
                )
                if download.is_cancelled or download.download_error:
                    f_msg = await report_failed_download(download, msg_p, name, sender_id_num)
                    if op and f_msg:
                        f_text = getattr(getattr(f_msg, "text", None), "markdown", None) or getattr(f_msg, "text", str(f_msg))
                        try:
                            await tg_gate.execute(
                                pyro.edit_message_text,
                                log_channel,
                                op.id,
                                f"[{sender.first_name}'s](tg://user?id={sender_id_num}) {f_text}",
                                max_retries=1,
                                max_wait=5.0,
                                raise_on_flood=False,
                            )
                        except Exception:
                            pass
                if not downloaded or download.is_cancelled:
                    if not download.is_cancelled:
                        reason = getattr(download, "download_error", None) or "Download failed or empty file"
                        if classify_failure_category(reason)[0] == "TRANSIENT_NET":
                            dc_id = (_bot.queue_meta.get(queue_id) or {}).get("dc_id")
                            scope = f"dc:{dc_id}" if dc_id is not None else "job"
                            if defer_retry(queue_id, reason, scope=scope):
                                keep_job_map = True
                                await save2db()
                                return
                        _record_failed_job(
                            queue_id,
                            name,
                            getattr(download, "download_error", None) or "Download failed or empty file",
                            job_val=job_val,
                            err_type="DOWNLOAD",
                        )
                        _record_quiet_job_outcome(ok=False)
                    skip(queue_id, force=True)
                    mark_file_as_done(einfo.select, queue_id)
                    await save2db()
                    await save2db("batches")
                    await asyncio.sleep(2)
                    return
                dl = download.path
                download_ready = True
                if msg_p:
                    try:
                        await tg_gate.safe_edit_message(
                            msg_p,
                            "`Download complete. Preparing encode…`",
                            buttons=[],
                            priority=tg_gate.PRIORITY_NORMAL,
                            force=True,
                        )
                    except Exception:
                        pass
        except AlreadyDl:
            einfo.cached_dl = True
            msg_r = None
            if msg_p or message:
                try:
                    msg_r = await reply_message(msg_p or message, "`Waiting for caching to complete.`")
                except Exception:
                    pass
            sdt = time.time()
            download = ejob.prev_dl_client
            _prev_dl_p = _prev_pass_dl_paths.pop(queue_id, None) if queue_id is not None else None
            dl = download.path if download else (_prev_dl_p or dl)
            using_cached_self = bool(download is not None and dl and getattr(download, "path", None) == dl)
            used_prefetch = download is None
            rslt = await get_cached(
                dl,
                sender,
                sender_id_num,
                msg_t,
                op,
                queue_id=queue_id if used_prefetch else None,
            )
            if msg_r:
                try:
                    await msg_r.delete()
                except Exception:
                    pass
            if rslt is False:
                if msg_p:
                    try:
                        await msg_p.delete()
                    except Exception:
                        pass
                await op.delete() if op else None
                attempts = _job_attempts.get(queue_id, 0) + 1
                if queue_id is not None and attempts < MAX_JOB_RETRIES:
                    _job_attempts[queue_id] = attempts
                    keep_ejob_state = True
                    keep_cached_download = False
                    keep_job_map = True
                    if getattr(ejob, "prev_dl_client", None) is download:
                        ejob.prev_dl_client = None
                    cancel_prefetch(target_qid=queue_id)
                else:
                    _job_attempts.pop(queue_id, None)
                    skip(queue_id, force=True)
                    mark_file_as_done(einfo.select, queue_id)
                    await save2db()
                    await save2db("batches")
                return
            download_ready = True
        except Exception as _exc:
            await logger(_exc)
            skip(queue_id, force=True)
            mark_file_as_done(einfo.select, queue_id)
            await save2db()
            await save2db("batches")
            if download and conf.COMP_MODE:
                download.un_register(True)
            return
        edt = time.time()
        dtime = tf(edt - sdt)
        if (not resumed_stage or resumed_stage == "DOWNLOADED") and dl and file_exists(dl):
            try:
                record_checkpoint(
                    queue_id,
                    "DOWNLOADED",
                    pass_index=_pass_idx,
                    dl_path=dl,
                    batch_select=einfo.select,
                    source_name=name,
                )
            except Exception:
                pass

        nani, _job_preset_name, _pre_cmd = _resolve_encode_template(queue_id, param_file)
        from bot.utils import intel_settings, quality_utils, video_intel
        from bot.utils.media_profile import probe_media_profile

        policies = intel_settings.snapshot(_bot)
        policy_hash = ""
        if video_intel.enabled(policies) or policies["auto_quality_check"]:
            policy_hash = json.dumps(
                {
                    k: v
                    for k, v in policies.items()
                    if k in video_intel.TRANSFORMS
                    or k.startswith(
                        (
                            "classifier_",
                            "sample_",
                            "edge_",
                            "content_",
                            "smart_fps_",
                            "low_bitrate_",
                            "subtitle_",
                            "auto_quality_",
                            "quality_",
                        )
                    )
                },
                sort_keys=True,
            )
        _tpl_hash = make_template_hash(nani + policy_hash if policy_hash else nani)
        if resume_without_message:
            _tpl_hash = _ckpt.get("template_hash") or _tpl_hash
        elif resumed_stage in post_encode_stages:
            _recheck = load_valid_checkpoint(
                queue_id,
                pass_index=_pass_idx,
                template_hash=_tpl_hash,
                batch_select=einfo.select,
                source_name=name,
            )
            if _recheck and _recheck.get("stage") in post_encode_stages and _recheck.get("out_path") and file_exists(_recheck["out_path"]):
                resumed_stage = _recheck["stage"]
                resumed_out_path = _recheck["out_path"]
                _ckpt_uploaded_targets = {
                    str(t).lower() for t in (_recheck.get("uploaded_targets") or []) if t
                }
            else:
                resumed_stage = "DOWNLOADED"
                resumed_out_path = None
                _ckpt_uploaded_targets = set()

        d_folder, d_fname = path_split(dl)
        d_ext = split_ext(d_fname)[-1]
        _dir = "encode"
        _parse_extra = {"cmd_override": _pre_cmd} if _pre_cmd else {}
        _parse_src_name = _resolve_effective_parse_name(name, nani, direct_override=n)
        file_name, metadata_name = await parse(
            _parse_src_name,
            d_fname,
            d_ext,
            anilist=ani,
            v=v,
            folder=d_folder,
            _filter=f,
            direct=n,
            p_file=param_file,
            **_parse_extra,
        )
        out = safe_join_under(_dir, file_name)
        if upload_pipeline.is_active:
            await upload_pipeline.wait_if_path_conflicts(out, dl)
        title, epi, sn, rlsgrp = await dynamicthumb(
            _parse_src_name, anilist=(not n or ani), _filter=f
        )

        c_n = f"{title} {sn or str()}".strip()
        if einfo.previous and einfo.previous == c_n:
            pass
        else:
            einfo.previous = c_n
            if op:
                try:
                    await tg_gate.execute(op.reply, "#" + c_n, max_retries=1, max_wait=3.0, raise_on_flood=False)
                except Exception:
                    pass
            if msg_p and log_channel == chat_id and not quiet_mode:
                try:
                    await tg_gate.execute(msg_p.reply, "#" + c_n, max_retries=1, max_wait=3.0, raise_on_flood=False)
                except Exception:
                    pass
        if einfo.uri and conf.DUMP_LEECH is True:
            target_chat_id = extract_chat_id(msg_t, fallback=chat_id)
            dump_task = track_background_task(
                dumpdl(dl, name, thumb2, target_chat_id, message),
                name=f"dumpdl:{queue_id}",
            )
        if ejob.jobs() > 1:
            await cache_dl(cached=True, active_queue_id=queue_id)
            if download is not None:
                ejob.prev_dl_client = download
            self_cached = True
        elif len(queue) > 1 and conf.CACHE_DL and not einfo.batch:
            await cache_dl(active_queue_id=queue_id)
        ffmpeg_tmpl, _ep_meta, _file_meta = await another(
            nani, title, epi, sn, metadata_name, dl, keep_placeholders=True
        )

        _set = time.time()
        einfo.current = file_name
        einfo._current = name

        _resumed_post_encode_no_dl = bool(
            resumed_stage in post_encode_stages
            and resumed_out_path
            and file_exists(resumed_out_path)
            and (not dl or not file_exists(dl))
        )
        if _resumed_post_encode_no_dl:
            is_valid, val_err = True, None
        else:
            # Validate input file before expensive encode
            is_valid, val_err = await validate_input_file(dl)
        if not is_valid:
            LOGS.error(f"[thing] Input validation failed: {val_err}")
            try:
                if op:
                    await edit_message(
                        op,
                        f"`Input validation failed: {val_err}`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                if msg_p:
                    await edit_message(
                        msg_p,
                        f"`Input validation failed: {val_err}`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
            except Exception:
                pass
            _record_failed_job(
                queue_id,
                name,
                val_err or "Input validation failed",
                job_val=job_val,
                err_type="INPUT_INVALID",
            )
            _record_quiet_job_outcome(ok=False)
            skip(queue_id, force=True)
            mark_file_as_done(einfo.select, queue_id)
            await save2db()
            await save2db("batches")
            return

        # Capture input duration for output validation later
        if _resumed_post_encode_no_dl:
            input_duration = 0.0
        else:
            input_duration = await get_file_duration(dl)
        _dup_info = detect_already_encoded_duplicate(
            name,
            size_of(dl) if file_exists(dl) else 0,
            getattr(_bot, "encode_history", None),
        )
        if _dup_info:
            LOGS.warning(
                f"[thing] Duplicate history match ({_dup_info['match_kind']}): "
                f"{name} -> previous={_dup_info['prev_name']}"
            )
        if quiet_mode:
            await _update_quiet_dashboard(chat_id, active_name=name, stage="Encoding", force=False)

        smart_remuxed = False
        smart_remux_note = ""
        hw_fallback_used = False
        watermark_note = None
        hdr_note = None
        vfr_guard_note = None
        container_guard_note = None
        size_guard_note = None
        kept_original_path = False
        autocrop_note = None
        hardsub_note = None
        loudnorm_note = None
        smart_audio_note = None
        acrf_note = None
        track_policy_note = None
        autorule_note = None
        decisions = dict((_ckpt or {}).get("decisions") or {}) if resumed_stage in post_encode_stages else {}
        decisions.update(title=name, source_chat=chat_id, source_msg=source_msg_id)
        if (_ckpt or {}).get("decisions", {}).get("quality_retry"):
            decisions["quality_retry"] = True
            decisions.update(
                {
                    k: v
                    for k, v in _ckpt["decisions"].items()
                    if k == "quality_attempts" or k.startswith("retry_")
                }
            )
        input_duration = decisions.get("expected_duration", input_duration)
        _skip_encode = False
        _src_meta = None
        (
            _ar_applied,
            autorule_note,
            _src_meta,
            _qmeta_job,
        ) = await _evaluate_post_probe_autorules(
            queue_id,
            chat_id=chat_id,
            name=name,
            dl=dl,
            src_meta=_src_meta,
            policies=policies,
            decisions=decisions,
            input_duration=float(input_duration or 0.0),
        )
        if not resume_without_message and _ar_applied and param_file == ffmpeg_file and "preset" in _ar_applied:
            _pp_pre_name, _pp_pre_cmd = resolve_job_preset_command(queue_id)
            if _pp_pre_cmd and _pp_pre_cmd != nani:
                nani = _pp_pre_cmd
                _job_preset_name = _pp_pre_name
                _parse_extra = {"cmd_override": _pp_pre_cmd}
                _tpl_hash = make_template_hash(nani + policy_hash if policy_hash else nani)
                _pp_parse_src_name = _resolve_effective_parse_name(name, nani, direct_override=n)
                _new_file_name, metadata_name = await parse(
                    _pp_parse_src_name,
                    d_fname,
                    d_ext,
                    anilist=ani,
                    v=v,
                    folder=d_folder,
                    _filter=f,
                    direct=n,
                    p_file=param_file,
                    **_parse_extra,
                )
                if _new_file_name and _new_file_name != file_name:
                    file_name = _new_file_name
                    out = safe_join_under(_dir, file_name)
                    einfo.current = file_name
                    if upload_pipeline.is_active:
                        await upload_pipeline.wait_if_path_conflicts(out, dl)
                ffmpeg_tmpl, _ep_meta, _file_meta = await another(
                    nani, title, epi, sn, metadata_name, dl, keep_placeholders=True
                )
                if resumed_stage in post_encode_stages:
                    _recheck = load_valid_checkpoint(
                        queue_id,
                        pass_index=_pass_idx,
                        template_hash=_tpl_hash,
                        batch_select=einfo.select,
                        source_name=name,
                    )
                    if (
                        _recheck
                        and _recheck.get("stage") in post_encode_stages
                        and _recheck.get("out_path")
                        and file_exists(_recheck["out_path"])
                    ):
                        resumed_stage = _recheck["stage"]
                        resumed_out_path = _recheck["out_path"]
                    else:
                        resumed_stage = "DOWNLOADED"
                        resumed_out_path = None
                        _ckpt_uploaded_targets = set()

        _per_job_spoiler = _qmeta_job.get("spoiler") if isinstance(_qmeta_job, dict) else None
        _job_spoiler = bool(
            _per_job_spoiler
            if _per_job_spoiler is not None
            else getattr(_bot, "spoiler_mode", getattr(conf, "UVS", False))
        )
        _job_fchannel = (
            _qmeta_job.get("fchannel")
            if isinstance(_qmeta_job, dict) and _qmeta_job.get("fchannel") is not None
            else None
        )
        _ar_skip_mode = (
            str(_qmeta_job.get("skip") or "").strip().lower()
            if isinstance(_qmeta_job, dict) and _qmeta_job.get("skip")
            else ""
        )

        if resumed_stage in post_encode_stages and resumed_out_path and file_exists(resumed_out_path):
            out = resumed_out_path
            file_name = path_split(out)[1]
            einfo.current = file_name
            if dl and os.path.abspath(out) == os.path.abspath(dl):
                kept_original_path = True
            eet = _set
            etime = "0s (Resumed)"
            LOGS.info(f"[journal] Skipping encode; using checkpointed output: {out}")
        elif _ar_skip_mode in ("compact", "copy") and dl and file_exists(dl):
            _skip_encode = True
            out = dl
            file_name = path_split(out)[1]
            einfo.current = file_name
            kept_original_path = True
            eet = _set
            etime = "0s (Skipped)"
            size_guard_note = f"⚡ Skipped encode (autorule skip={_ar_skip_mode}); kept original"
            LOGS.info(f"[autorule] Bypassing encode (skip={_ar_skip_mode}) for {dl}")
            try:
                record_checkpoint(
                    queue_id,
                    "ENCODED",
                    pass_index=_pass_idx,
                    dl_path=dl,
                    out_path=out,
                    template_hash=_tpl_hash,
                    batch_select=einfo.select,
                    source_name=name,
                )
            except Exception:
                pass
        else:
            _safe_out = _disambiguate_protected_out_path(
                out, queue_id=queue_id, upload_pipeline=upload_pipeline
            )
            if _safe_out != out:
                _variant_fp = None
                out = _safe_out
                file_name = path_split(out)[1]
                einfo.current = file_name

            # Resolve /tracks or /tracks rule BEFORE -target CRF probing so audio budget is exact
            _resolved_map_args = peek_effective_job_map(queue_id)
            if not _resolved_map_args:
                try:
                    from bot.utils.track_utils import build_map_from_track_policy, get_track_policy

                    _tpol = get_track_policy()
                    if _tpol.get("enabled"):
                        if _src_meta is None:
                            _src_meta = await probe_media_details(dl)
                        _pol_args, _pol_note = build_map_from_track_policy(
                            _src_meta, _tpol, out_ext=split_ext(out)[-1], cmd=ffmpeg_tmpl or nani
                        )
                        if _pol_args:
                            _resolved_map_args = _pol_args
                            track_policy_note = _pol_note
                            LOGS.info(f"[tracks_rule] Applied declarative policy: {_pol_note}")
                except Exception as _tp_exc:
                    LOGS.debug(f"[tracks_rule] Skipped (non-fatal): {_tp_exc}")

            # Optional E-05 Smart Target-Size 2-point CRF probe
            _qmeta_cur = _qmeta_job
            _target_sz = _qmeta_cur.get("target_size_bytes") if isinstance(_qmeta_cur, dict) else None
            if _target_sz and int(_target_sz) > 0 and input_duration > 0:
                try:
                    from bot.utils.sample_utils import build_crf_updated_template
                    from bot.utils.target_size import estimate_crf_for_target_size

                    if msg_p:
                        try:
                            await tg_gate.safe_edit_message(
                                msg_p,
                                f"<b>🎯 Probing CRF for target <code>{html_escape(hbs(int(_target_sz)))}</code>…</b>",
                                force=True,
                                parse_mode="html",
                                priority=tg_gate.PRIORITY_NORMAL,
                            )
                        except Exception:
                            pass
                    _ts_template = (
                        apply_map_override(nani, _resolved_map_args)
                        if _resolved_map_args
                        else nani
                    )
                    _ts_kwargs = {"meta": _src_meta} if _src_meta is not None else {}
                    _chosen_crf, _est_b, _ts_note = await estimate_crf_for_target_size(
                        dl, _ts_template, int(_target_sz), input_duration, "temp", **_ts_kwargs
                    )
                    nani = build_crf_updated_template(nani, _chosen_crf)
                    ffmpeg_tmpl, _ep_meta, _file_meta = await another(
                        nani, title, epi, sn, metadata_name, dl, keep_placeholders=True
                    )
                    target_size_note = f"🎯 {_ts_note}"
                except Exception as _ts_exc:
                    LOGS.warning(f"[target_size] Probe failed (falling back to template CRF): {_ts_exc}")

            cmd = _build_ffmpeg_exec(ffmpeg_tmpl, dl, out, ep_info=_ep_meta, metadata=_file_meta)
            if _resolved_map_args:
                if (
                    any(str(t).lower().startswith(("-disposition:a", "-disposition:s")) for t in (cmd if isinstance(cmd, (list, tuple)) else str(cmd).split()))
                    and _src_meta is None
                ):
                    try:
                        _src_meta = await probe_media_details(dl)
                    except Exception:
                        pass
                cmd = _reconcile_track_dispositions_for_map(cmd, _resolved_map_args, _src_meta)
                cmd = apply_map_override(cmd, _resolved_map_args)

            # Canonical filter order: crop -> tonemap -> scale -> text hardsub -> image watermark -> bitmap hardsub
            # Optional P8 Multi-point consensus `-autocrop` (global or per-job `-autocrop`)
            try:
                _per_job_crop = _qmeta_cur.get("autocrop") if isinstance(_qmeta_cur, dict) else None
                _want_crop = bool(
                    _per_job_crop is True
                    or (_per_job_crop is None and getattr(_bot, "auto_crop", getattr(conf, "AUTO_CROP", False)))
                )
                if _want_crop:
                    from bot.utils.video_filters import (
                        _detect_cmd_video_target,
                        detect_consensus_crop,
                        inject_vf_filter,
                    )

                    if _detect_cmd_video_target(cmd)[0] == "copy":
                        LOGS.info("[autocrop] Skipping consensus crop because video stream uses stream-copy.")
                    else:
                        if _src_meta is None:
                            _src_meta = await probe_media_details(dl)
                        _cw = int((_src_meta or {}).get("width") or 0)
                        _ch = int((_src_meta or {}).get("height") or 0)
                        _crop_flt = await detect_consensus_crop(dl, float(input_duration or 0.0), width=_cw, height=_ch)
                        if _crop_flt:
                            cmd = inject_vf_filter(cmd, _crop_flt, before_scale=True)
                            autocrop_note = _crop_flt
                            LOGS.info(f"[autocrop] Applied consensus crop: {_crop_flt}")
            except Exception as _ac_exc:
                LOGS.debug(f"[autocrop] Skipped (non-fatal): {_ac_exc}")

            # Optional P7 Auto HDR10/HLG -> SDR tonemapping guard (global `hdr_mode` or per-job `-tonemap`)
            try:
                from bot.utils.video_filters import maybe_apply_hdr_tonemap

                _eff_hdr_mode = (
                    (_qmeta_cur.get("tonemap") if isinstance(_qmeta_cur, dict) else None)
                    or getattr(_bot, "hdr_mode", getattr(conf, "HDR_MODE", "auto"))
                )
                if str(_eff_hdr_mode or "auto").strip().lower() not in ("off", "preserve"):
                    if _src_meta is None:
                        _src_meta = await probe_media_details(dl)
                    cmd, hdr_note = maybe_apply_hdr_tonemap(cmd, _src_meta, hdr_mode=str(_eff_hdr_mode))
                    if hdr_note:
                        LOGS.info(f"[hdr_tonemap] Applied {hdr_note} to {dl}")
            except Exception as _hdr_exc:
                LOGS.debug(f"[hdr_tonemap] Skipped (non-fatal): {_hdr_exc}")

            # Optional P12 per-job subtitle burn-in (`-hardsub [idx|lang]`):
            # Text hardsub runs BEFORE watermark (so `subtitles=` stays inside `-vf` after crop/scale before image watermark wraps `-filter_complex`).
            # Bitmap hardsub runs AFTER watermark (so overlay chains cleanly onto `[vout]` if image watermark is active).
            _hs_chosen_sub = None
            _hs_sub_p = None
            _hs_fonts_d = None
            _hs_vid_indices = None
            _hs_sub_indices = None
            try:
                _hs_sel = _qmeta_cur.get("hardsub") if isinstance(_qmeta_cur, dict) else None
                if _hs_sel:
                    from bot.utils.sub_utils import (
                        extract_subtitle_and_fonts,
                        inject_hardsub_into_ffmpeg_cmd,
                        select_subtitle_stream,
                    )

                    if _src_meta is None:
                        _src_meta = await probe_media_details(dl)
                    _vid_streams = (_src_meta or {}).get("video_streams") or []
                    _sub_streams = (_src_meta or {}).get("subtitle_streams") or []
                    _hs_vid_indices = [
                        int(s["index"]) for s in _vid_streams if isinstance(s, dict) and s.get("index") is not None
                    ] or None
                    _hs_sub_indices = [
                        int(s["index"]) for s in _sub_streams if isinstance(s, dict) and s.get("index") is not None
                    ] or None
                    _hs_chosen_sub = select_subtitle_stream(_sub_streams, None if _hs_sel is True else str(_hs_sel))
                    if _hs_chosen_sub is not None:
                        _hardsub_tmp_dir = safe_join_under("temp", f"hs_job_{uuid.uuid4().hex[:8]}")
                        _hs_sub_p, _hs_fonts_d = await extract_subtitle_and_fonts(dl, _hs_chosen_sub, _hardsub_tmp_dir)
                        if not _hs_chosen_sub.get("is_bitmap"):
                            cmd, hardsub_note = inject_hardsub_into_ffmpeg_cmd(
                                cmd,
                                sub_path=_hs_sub_p,
                                fonts_dir=_hs_fonts_d,
                                video_stream_indices=_hs_vid_indices,
                                subtitle_stream_indices=_hs_sub_indices,
                            )
                            if hardsub_note:
                                LOGS.info(f"[hardsub] Applied {hardsub_note} to {dl}")
                    else:
                        LOGS.warning(f"[hardsub] No matching subtitle track ({_hs_sel!r}) in {dl}; skipping.")
            except Exception as _hs_exc:
                LOGS.warning(f"[hardsub] Skipped due to error: {_hs_exc}")

            # Optional E-16 Watermark overlay (applied after autocrop, tonemap & text hardsub so scaling aligns cleanly)
            _wm_requested = False
            try:
                from bot.utils.watermark_utils import (
                    apply_watermark_to_ffmpeg_cmd,
                    is_watermark_configured,
                    load_watermark_config,
                )

                _wm_cfg = load_watermark_config()
                _per_job_wm = _qmeta_cur.get("watermark") if isinstance(_qmeta_cur, dict) else None
                _wm_requested = bool(_per_job_wm is True or (_per_job_wm is None and _wm_cfg.get("enabled")))
                if _wm_requested and is_watermark_configured(_wm_cfg):
                    cmd, watermark_note = apply_watermark_to_ffmpeg_cmd(cmd, _wm_cfg)
                    if watermark_note:
                        LOGS.info(f"[watermark] Applied {watermark_note} to {dl}")
            except Exception as _wm_exc:
                LOGS.warning(f"[watermark] Skipped due to error: {_wm_exc}")

            if _hs_chosen_sub is not None and _hs_chosen_sub.get("is_bitmap"):
                try:
                    from bot.utils.sub_utils import inject_hardsub_into_ffmpeg_cmd

                    cmd, hardsub_note = inject_hardsub_into_ffmpeg_cmd(
                        cmd,
                        bitmap_sub_rel_idx=int(_hs_chosen_sub["sub_rel_index"]),
                        video_stream_indices=_hs_vid_indices,
                        subtitle_stream_indices=_hs_sub_indices,
                    )
                    if hardsub_note:
                        LOGS.info(f"[hardsub] Applied {hardsub_note} to {dl}")
                except Exception as _hs_bmp_exc:
                    LOGS.warning(f"[hardsub] Bitmap overlay skipped due to error: {_hs_bmp_exc}")

            # Optional P10 per-job EBU R128 2-pass audio loudness normalization (`-norm`)
            try:
                _norm_raw = _qmeta_cur.get("norm") if isinstance(_qmeta_cur, dict) else None
                if _norm_raw:
                    from bot.utils.audio_utils import (
                        _detect_audio_cmd_state,
                        analyze_loudness,
                        apply_loudnorm_to_ffmpeg_cmd,
                        parse_norm_flag,
                    )
                    from bot.workers.encoders.encode import _cmd_tokens

                    _norm_cfg = parse_norm_flag(_norm_raw)
                    if _norm_cfg:
                        _a_state = _detect_audio_cmd_state(_cmd_tokens(cmd))
                        _can_norm = (
                            not _a_state["has_an"]
                            and "loudnorm=" not in _a_state["existing_filters"]
                            and (not _a_state["is_copy"] or bool(_norm_cfg.get("force_reencode_audio")))
                        )
                        if _can_norm:
                            from bot.utils.audio_utils import DEFAULT_TARGET_I

                            _ln_target_i = float(_norm_cfg.get("target_i") or DEFAULT_TARGET_I)
                            _ln_audio_indices = [
                                int(s["index"])
                                for s in ((_src_meta or {}).get("audio_streams") or [])
                                if isinstance(s, dict) and s.get("index") is not None
                            ] or None
                            _ln_stats = await analyze_loudness(dl, target_i=_ln_target_i)
                            if _ln_stats:
                                cmd, loudnorm_note = apply_loudnorm_to_ffmpeg_cmd(
                                    cmd,
                                    _ln_stats,
                                    target_i=_ln_target_i,
                                    force_reencode_audio=bool(_norm_cfg.get("force_reencode_audio")),
                                    fallback_codec=str(_norm_cfg.get("codec") or "aac"),
                                    fallback_bitrate=str(_norm_cfg.get("bitrate") or "192k"),
                                    audio_stream_indices=_ln_audio_indices,
                                )
                                if loudnorm_note:
                                    LOGS.info(f"[loudnorm] Applied {loudnorm_note} to {dl}")
            except Exception as _ln_exc:
                LOGS.warning(f"[loudnorm] Skipped due to error: {_ln_exc}")

            if (policies["audio_lang_filter"] and isinstance(cmd, list) and out in cmd
                    and cmd.count("-i") == 1 and "-filter_complex" not in cmd):
                profile = await probe_media_profile(dl)
                if profile.get("audio_streams"):
                    pos = cmd.index(out)
                    cmd = video_intel.tracks(cmd[:pos], profile, dict(policies, subtitle_hygiene=False), split_ext(out)[1]) + cmd[pos:]
                    decisions["audio_selected"] = True

            if (
                not any(policies[k] for k in ("auto_deinterlace", "auto_edge_trim", "auto_rotation_fix", "smart_fps_cap", "sample_crf_tuner"))
                and not target_size_note
                and not watermark_note
                and not autocrop_note
                and not hdr_note
                and not hardsub_note
                and getattr(_bot, "smart_remux", getattr(conf, "SMART_REMUX_IF_MATCH", False))
            ):
                try:
                    if _src_meta is None:
                        _src_meta = await probe_media_details(dl)
                    cmd, smart_remuxed, smart_remux_note = maybe_prepare_smart_remux(cmd, _src_meta)
                    if smart_remuxed:
                        LOGS.info(f"[thing] SMART REMUX active for {dl}: {smart_remux_note}")
                except Exception as _sr_exc:
                    LOGS.warning(f"[thing] Smart remux preflight skipped: {_sr_exc}")

            if not smart_remuxed:
                try:
                    from bot.utils.video_filters import apply_vfr_oom_guard

                    if _src_meta is None:
                        _src_meta = await probe_media_details(dl)
                    cmd, vfr_guard_note = apply_vfr_oom_guard(cmd, _src_meta)
                except Exception as _vfr_exc:
                    LOGS.debug(f"[vfr_guard] Skipped (non-fatal): {_vfr_exc}")

            if not smart_remuxed and getattr(_bot, "auto_cgroup_tune", getattr(conf, "AUTO_CGROUP_TUNE", True)):
                try:
                    if _src_meta is None:
                        _src_meta = await probe_media_details(dl)
                    _sw = int((_src_meta or {}).get("width") or 0)
                    _sh = int((_src_meta or {}).get("height") or 0)
                    cmd, _cg_note = apply_cgroup_tune(cmd, src_width=_sw, src_height=_sh)
                    if _cg_note:
                        LOGS.info(f"[cgroup_tune] Applied proactive bounds: {_cg_note}")
                except Exception as _cg_exc:
                    LOGS.debug(f"[cgroup_tune] Skipped (non-fatal): {_cg_exc}")

            if not smart_remuxed:
                try:
                    from bot.utils.audio_utils import apply_smart_audio_policy, normalize_smart_audio_policy

                    _sa_raw = _qmeta_cur.get("smart_audio") if isinstance(_qmeta_cur, dict) else None
                    _sa_pol = normalize_smart_audio_policy(
                        _sa_raw
                        if _sa_raw is not None
                        else getattr(_bot, "smart_audio_policy", getattr(conf, "SMART_AUDIO_POLICY", "off"))
                    )
                    if _sa_pol != "off":
                        if _src_meta is None:
                            _src_meta = await probe_media_details(dl)
                        cmd, smart_audio_note = apply_smart_audio_policy(
                            cmd,
                            _src_meta,
                            policy=_sa_pol,
                            norm_active=bool(loudnorm_note),
                        )
                except Exception as _sa_exc:
                    LOGS.debug(f"[smart_audio] Skipped (non-fatal): {_sa_exc}")

            try:
                from bot.utils.video_filters import _replace_ffmpeg_output_path, ensure_compatible_output_container

                cmd, _guarded_out, container_guard_note = ensure_compatible_output_container(
                    cmd, out, src_meta=_src_meta
                )
                if _guarded_out and _guarded_out != out:
                    _dis_out = _disambiguate_protected_out_path(
                        _guarded_out, queue_id=queue_id, upload_pipeline=upload_pipeline
                    )
                    if _dis_out != _guarded_out:
                        cmd = _replace_ffmpeg_output_path(cmd, _guarded_out, _dis_out)
                    out = _dis_out
                    file_name = path_split(out)[1]
                    einfo.current = file_name
            except Exception as _cg_cnt_exc:
                LOGS.debug(f"[container_guard] Skipped (non-fatal): {_cg_cnt_exc}")

            if getattr(_bot, "clean_metadata", getattr(conf, "CLEAN_METADATA", False)):
                try:
                    from bot.utils.caption_template import clean_filename as _clean_meta_fn
                    from bot.utils.video_filters import apply_clean_metadata_flags

                    if _src_meta is None:
                        _src_meta = await probe_media_details(dl)
                    _cm_title = os.path.splitext(_clean_meta_fn(name or file_name or ""))[0].strip()
                    cmd, _cm_note = apply_clean_metadata_flags(
                        cmd, clean_title=_cm_title, src_meta=_src_meta
                    )
                except Exception as _cm_exc:
                    LOGS.debug(f"[clean_metadata] Skipped (non-fatal): {_cm_exc}")

            if not smart_remuxed and not (_target_sz and int(_target_sz) > 0):
                try:
                    from bot.utils.target_size import (
                        evaluate_adaptive_crf,
                        normalize_adaptive_crf_mode,
                        replace_crf_in_command,
                    )

                    _acrf_raw = _qmeta_cur.get("adaptive_crf") if isinstance(_qmeta_cur, dict) else None
                    _acrf_mode = normalize_adaptive_crf_mode(
                        _acrf_raw
                        if _acrf_raw is not None
                        else getattr(_bot, "adaptive_crf_mode", getattr(conf, "ADAPTIVE_CRF_MODE", "off"))
                    )
                    if _acrf_mode != "off":
                        if _src_meta is None:
                            _src_meta = await probe_media_details(dl)
                        _acrf_in_b = size_of(dl) if (dl and file_exists(dl)) else int((_ckpt or {}).get("dl_size") or 0)
                        _acrf_max_ratio = float(
                            getattr(_bot, "max_output_ratio", getattr(conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98
                        )
                        _acrf_lop = getattr(
                            _bot, "larger_output_policy", getattr(conf, "LARGER_OUTPUT_POLICY", "warn")
                        )
                        _acrf_res = await evaluate_adaptive_crf(
                            dl,
                            cmd,
                            _acrf_in_b,
                            float(input_duration or 0.0),
                            "temp",
                            mode=_acrf_mode,
                            max_output_ratio=_acrf_max_ratio,
                            larger_output_policy=str(_acrf_lop),
                            meta=_src_meta,
                            target_bytes=_target_sz,
                        )
                        if _acrf_res.get("action") == "skip_original" and dl and file_exists(dl):
                            _skip_encode = True
                            out = dl
                            file_name = path_split(out)[1]
                            einfo.current = file_name
                            kept_original_path = True
                            eet = _set
                            etime = "0s (Pre-Check Skip)"
                            acrf_note = _acrf_res.get("note")
                            size_guard_note = acrf_note
                            try:
                                record_checkpoint(
                                    queue_id,
                                    "ENCODED",
                                    pass_index=_pass_idx,
                                    dl_path=dl,
                                    out_path=out,
                                    template_hash=_tpl_hash,
                                    batch_select=einfo.select,
                                    source_name=name,
                                )
                            except Exception:
                                pass
                        elif _acrf_res.get("action") == "nudge" and _acrf_res.get("new_crf") is not None:
                            cmd = replace_crf_in_command(cmd, _acrf_res["new_crf"])
                            nani = replace_crf_in_command(nani, _acrf_res["new_crf"])
                            acrf_note = _acrf_res.get("note")
                except Exception as _acrf_exc:
                    LOGS.debug(f"[acrf] Pre-check skipped (non-fatal): {_acrf_exc}")

            if not _skip_encode:
                await _wait_if_paused_for_encode(msg_p or op)

                try:
                    prepared = dict(decisions)
                    effective = dict(policies)
                    if target_size_note or hdr_note or watermark_note or hardsub_note:
                        effective.update(smart_low_bitrate_bypass=False, sample_crf_tuner=False)
                    if hdr_note:
                        effective["preserve_color_tags"] = False
                    if target_size_note:
                        policies["auto_quality_retry"] = False
                    cmd = await video_intel.prepare(cmd, dl, out, name, effective, prepared)
                    decisions = prepared
                    if decisions.get("bypass_reason"):
                        smart_remuxed = True
                        smart_remux_note = decisions["bypass_reason"]
                    if decisions.get("trim"):
                        input_duration -= sum(decisions["trim"])
                        decisions["source_offset"] = decisions["trim"][0]
                except Exception as intel_err:  # noqa: BLE001 - isolate optional analysis from primary upload
                    LOGS.exception("Optional media policy skipped: %s", intel_err)
                if isinstance(cmd, list):
                    decisions["strip_audio"] = "-an" in cmd
                    if not decisions.get("trim") and any(x in cmd for x in ("-ss", "-t", "-to")):
                        from bot.utils.media_profile import _parse_duration_any

                        offset = _parse_duration_any(video_intel.option(cmd, "-ss"))
                        decisions["source_offset"] = offset
                        input_duration = max(0, input_duration - offset)
                        clipped = _parse_duration_any(video_intel.option(cmd, "-t"))
                        if "-to" in cmd:
                            clipped = max(0, _parse_duration_any(video_intel.option(cmd, "-to")) - offset)
                        if clipped:
                            input_duration = min(input_duration, clipped) if input_duration else clipped
                decisions["expected_duration"] = input_duration
                if isinstance(_src_meta, dict) and not decisions.get("strip_audio"):
                    decisions["need_audio"] = bool(_src_meta.get("has_audio") or _src_meta.get("audio_streams"))
                if isinstance(_bot.queue_meta.get(queue_id), dict):
                    _bot.queue_meta[queue_id].update({k: decisions[k] for k in ("category", "bypass_reason", "crf") if k in decisions})
                exe_prefix = cmd[0] if isinstance(cmd, list) and cmd else str(ffmpeg_tmpl).split(maxsplit=1)[0]
                encode, stdout, stderr, cmd, hw_fallback_used = await execute_encode_with_fallback(
                    cmd=cmd,
                    dl=dl,
                    out=out,
                    enc_id=_id,
                    sender=sender,
                    sender_id=sender_id,
                    msg_t=msg_t,
                    op=op,
                    input_duration=input_duration,
                    stime=_set,
                )
                exe_prefix = cmd[0] if isinstance(cmd, list) and cmd else exe_prefix
                if getattr(_bot, "shutting_down", False):
                    LOGS.info(
                        f"[thing] Shutdown in progress after encode; preserving job {queue_id}, source, and checkpoint."
                    )
                    if encode.process and encode.process.returncode == 0 and out and file_exists(out):
                        _sd_valid, _ = await validate_output_file(out, dl, input_duration)
                        if _sd_valid:
                            try:
                                record_checkpoint(
                                    queue_id,
                                    "ENCODED",
                                    pass_index=_pass_idx,
                                    dl_path=dl,
                                    out_path=out,
                                    template_hash=_tpl_hash,
                                    batch_select=einfo.select,
                                    source_name=name,
                                    extra={"decisions": decisions},
                                )
                            except Exception:
                                pass
                        else:
                            s_remove(out)
                    else:
                        s_remove(out)
                    keep_cached_download = True
                    keep_journal_ckpt = True
                    keep_job_map = True
                    return
                if msg_t or op:
                    await report_encode_status(
                        encode.process,
                        _id,
                        stderr,
                        msg_t,
                        sender_id,
                        out,
                        log_msg=op,
                        stdout=stdout,
                        exe_prefix=exe_prefix,
                    )
                if encode.process.returncode != 0:
                    # Classify the FFmpeg error for diagnostics
                    stderr_text = encode.get_stderr_text() if hasattr(encode, 'get_stderr_text') else stderr.decode('utf-8', errors='replace')
                    _stall_act = getattr(encode, "_stall_action", None)
                    err_type, err_detail = _classify_stderr(
                        stderr_text,
                        returncode=encode.process.returncode,
                        is_cancelled=(getattr(encode, "is_cancelled", False) is True),
                        killed_by_watchdog=(getattr(encode, "_killed_by_watchdog", False) is True),
                        stall_action=_stall_act if isinstance(_stall_act, str) else None,
                        shutting_down=bool(getattr(_bot, "shutting_down", False)),
                    )
                    from bot.utils.ffmpeg_errors import diagnose
                    if err_type not in ("CANCELLED", "SHUTDOWN", "STALL"):
                        err_detail = diagnose(stderr_text, encode.process.returncode) or err_detail
                    elif err_type == "STALL":
                        err_detail = diagnose("stall", None)
                    LOGS.error(
                        f"[thing] ENCODE FAILED | rc={encode.process.returncode} | "
                        f"type={err_type} | detail={err_detail} | "
                        f"input={dl} | output={out} | cmd_prefix={exe_prefix}"
                    )
                    s_remove(out)
                    if not encode.is_cancelled:
                        _record_failed_job(
                            queue_id,
                            name,
                            err_detail or f"FFmpeg exited with code {encode.process.returncode}",
                            job_val=job_val,
                            err_type=err_type or "ENCODE",
                        )
                        _record_quiet_job_outcome(
                            ok=False,
                            auto_healed=bool(getattr(encode, "_oom_fallback_used", False)),
                            chat_id=chat_id,
                        )
                    skip(queue_id, force=True)
                    mark_file_as_done(einfo.select, queue_id)
                    e_cancel().pop(_id) if e_cancel().get(_id) else None
                    await save2db()
                    await save2db("batches")
                    return
                eet = time.time()
                etime = tf(eet - _set)

                # Validate output file before proceeding to mux/upload
                out_valid, out_err = await validate_output_file(out, dl, input_duration)
                if not out_valid:
                    LOGS.error(f"[thing] Output validation failed: {out_err}")
                    stderr_summary = encode.get_stderr_text()[-500:] if hasattr(encode, 'get_stderr_text') else ''
                    if stderr_summary:
                        LOGS.error(f"[thing] FFmpeg stderr tail: {stderr_summary}")
                    try:
                        if op:
                            await edit_message(
                                op,
                                f"`Output validation failed: {out_err}`",
                                buttons=[],
                                force=True,
                                min_interval=0.0,
                                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                            )
                        if msg_p:
                            await edit_message(
                                msg_p,
                                f"`Output validation failed: {out_err}`",
                                buttons=[],
                                force=True,
                                min_interval=0.0,
                                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                            )
                    except Exception:
                        pass
                    s_remove(out)
                    _record_failed_job(
                        queue_id,
                        name,
                        out_err or "Output validation failed",
                        job_val=job_val,
                        err_type="OUTPUT_INVALID",
                    )
                    _record_quiet_job_outcome(ok=False)
                    skip(queue_id, force=True)
                    mark_file_as_done(einfo.select, queue_id)
                    await save2db()
                    await save2db("batches")
                    return

                if policies["auto_quality_check"] and not smart_remuxed:
                    async def retry_quality(args, candidate):
                        record_checkpoint(queue_id, "ENCODED", pass_index=_pass_idx, out_path=out,
                                          dl_path=dl, template_hash=_tpl_hash, batch_select=einfo.select,
                                          source_name=name, extra={"decisions": decisions})
                        retried, *_ = await execute_encode_with_fallback(
                            cmd=args, dl=dl, out=candidate, enc_id=_id, sender=sender,
                            sender_id=sender_id, msg_t=msg_t, op=op,
                            input_duration=input_duration, stime=time.time(),
                        )
                        if _bot.shutting_down:
                            raise asyncio.CancelledError
                        if retried.is_cancelled:
                            decisions["retry_cancelled"] = True
                            return
                        if retried.process.returncode:
                            raise RuntimeError("Quality retry failed")
                    try:
                        decisions["need_audio"] = not decisions.get("strip_audio") and (await probe_media_profile(dl))["has_audio"]
                        await quality_utils.measure_and_retry(dl, out, input_duration, decisions, policies, cmd, retry_quality)
                        if decisions.pop("retry_cancelled", False):
                            s_remove(out)
                            skip(queue_id, force=True)
                            mark_file_as_done(einfo.select, queue_id)
                            await save2db()
                            await save2db("batches")
                            return
                        if decisions.get("quality_retry"):
                            eet = time.time()
                            etime = tf(eet - _set)
                    except Exception as quality_err:  # noqa: BLE001 - isolate optional analysis from primary upload
                        LOGS.exception("Optional quality analysis skipped: %s", quality_err)

                try:
                    record_checkpoint(
                        queue_id,
                        "ENCODED",
                        pass_index=_pass_idx,
                        dl_path=dl,
                        out_path=out,
                        extra={"decisions": decisions},
                        template_hash=_tpl_hash,
                        batch_select=einfo.select,
                        source_name=name,
                    )
                except Exception:
                    pass

        _POST_MUX_STAGES = ("MUXED", "UPLOADED_TG", "UPLOADED_TURBO")
        _raw_mux_args = ""
        if not _skip_encode and file_exists(mux_file) and resumed_stage not in _POST_MUX_STAGES:
            try:
                with open(mux_file, "r", encoding="utf-8", errors="replace") as file:
                    _raw_mux_args = file.read().rstrip("\n").rstrip()
            except OSError:
                _raw_mux_args = ""
        if _raw_mux_args and resumed_stage not in _POST_MUX_STAGES:
            await asyncio.sleep(1)
        await _wait_if_paused_for_encode(msg_p or op)

        mux_args = None
        if _raw_mux_args and resumed_stage not in _POST_MUX_STAGES:
            mux_args = _raw_mux_args
            o_out = out
            o_fold, o_fname = path_split(out)
            o_ext = split_ext(o_fname)[-1]
            _mux_parse_name = _resolve_effective_parse_name(name, nani, direct_override=n)
            file_name, metadata_name = await parse(
                _mux_parse_name,
                o_fname,
                o_ext,
                anilist=ani,
                v=v,
                folder=o_fold,
                _filter=f,
                direct=n,
                p_file=param_file,
                **_parse_extra,
            )
            out = safe_join_under(_dir, file_name)
            _safe_mux_out = _disambiguate_protected_out_path(
                out, queue_id=queue_id, upload_pipeline=upload_pipeline
            )
            if _safe_mux_out != out:
                out = _safe_mux_out
                file_name = path_split(out)[1]
                einfo.current = file_name
            smt = time.time()
            mux_tmpl, _mux_ep, _mux_meta = await another(
                mux_args, title, epi, sn, metadata_name, o_out, keep_placeholders=True
            )
            ffmpeg_mux = 'ffmpeg -i {} ' f"{mux_tmpl} -codec copy" ' {} -y'
            _out = split_ext(out)[0] + " [Muxing]" + split_ext(out)[1]
            if upload_pipeline.is_active:
                await upload_pipeline.wait_if_path_conflicts(out, _out)
            cmd = _build_ffmpeg_exec(ffmpeg_mux, o_out, _out, ep_info=_mux_ep, metadata=_mux_meta)
            if isinstance(cmd, list) and "-an" in cmd:
                decisions["strip_audio"] = True
                decisions["need_audio"] = False
            encode = encoder(
                _id,
                sender=sender,
                event=msg_t,
                log=op,
                sjob=True,
                duration=input_duration,
                operation="Muxing",
                client=pyro,
            )
            await encode.start(cmd)
            try:
                await encode.callback(o_out, _out, msg_t, sender_id, stime=smt, text="Muxing…")
            except Exception as _mux_cb_err:
                LOGS.debug(f"[thing] Muxing callback UI error (non-fatal): {_mux_cb_err}")
            stderr = (await encode.await_completion())[1]
            if getattr(_bot, "shutting_down", False):
                LOGS.info(
                    f"[thing] Shutdown in progress during mux; preserving job {queue_id}, encoded output, and checkpoint."
                )
                s_remove(_out)
                keep_cached_download = True
                keep_journal_ckpt = True
                keep_job_map = True
                return
            if msg_t or op:
                await report_encode_status(
                    encode.process,
                    _id,
                    stderr,
                    msg_t,
                    sender_id,
                    out,
                    _is="Muxing",
                    log_msg=op,
                )
            if encode.process.returncode != 0:
                mux_stderr_text = encode.get_stderr_text() if hasattr(encode, 'get_stderr_text') else stderr.decode('utf-8', errors='replace')
                _mux_stall_act = getattr(encode, "_stall_action", None)
                mux_err_type, mux_err_detail = _classify_stderr(
                    mux_stderr_text,
                    returncode=encode.process.returncode,
                    is_cancelled=(getattr(encode, "is_cancelled", False) is True),
                    killed_by_watchdog=(getattr(encode, "_killed_by_watchdog", False) is True),
                    stall_action=_mux_stall_act if isinstance(_mux_stall_act, str) else None,
                    shutting_down=bool(getattr(_bot, "shutting_down", False)),
                )
                from bot.utils.ffmpeg_errors import diagnose

                if mux_err_type not in ("CANCELLED", "SHUTDOWN", "STALL"):
                    mux_err_detail = diagnose(mux_stderr_text, encode.process.returncode) or mux_err_detail
                LOGS.error(
                    f"[thing] MUX FAILED | rc={encode.process.returncode} | "
                    f"type={mux_err_type} | detail={mux_err_detail} | "
                    f"input={o_out} | output={_out}"
                )
                s_remove(o_out, out, _out)
                if not encode.is_cancelled:
                    _record_failed_job(
                        queue_id,
                        name,
                        mux_err_detail or f"FFmpeg mux exited with code {encode.process.returncode}",
                        job_val=job_val,
                        err_type=mux_err_type or "MUX_ERROR",
                    )
                    _record_quiet_job_outcome(ok=False)
                skip(queue_id, force=True)
                mark_file_as_done(einfo.select, queue_id)
                e_cancel().pop(_id) if e_cancel().get(_id) else None
                await save2db()
                await save2db("batches")
                return
            s_remove(o_out)

            def _move_or_copy(src_p: str, dst_p: str) -> None:
                try:
                    os.replace(src_p, dst_p)
                except OSError:
                    copy_file(src_p, dst_p)
                    s_remove(src_p)

            await sync_to_async(_move_or_copy, _out, out)
            emt = time.time()
            mtime = tf(emt - smt)

        # Validate muxed outputs, then enforce the upload contract on both delivery paths.
        if mux_args is not None:
            final_valid, final_err = await validate_output_file(out, dl, input_duration)
        else:
            final_valid, final_err = True, None
        if final_valid and policies["post_encode_sanity_gate"]:
            # Legacy checkpoints predate the output contract. Treat their file
            # as a new upload input, just like an intentional passthrough.
            if kept_original_path or (resumed_stage in post_encode_stages and not (_ckpt or {}).get("decisions")):
                try:
                    await validate_input_file(out, upload_contract=(dl, input_duration, decisions))
                except ValueError as error:
                    final_valid, final_err = False, str(error)
            else:
                final_valid, final_err = await validate_output_file(out, dl, input_duration, contract=decisions)
        if not final_valid:
            LOGS.error(f"[thing] FINAL OUTPUT VALIDATION FAILED: {final_err}")
            try:
                if op:
                    await edit_message(
                        op,
                        f"`Final output validation failed: {final_err}`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                if msg_p:
                    await edit_message(
                        msg_p,
                        f"`Final output validation failed: {final_err}`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
            except Exception:
                pass
            s_remove(out)
            _record_failed_job(
                queue_id,
                name,
                final_err or "Output validation failed",
                job_val=job_val,
                err_type="OUTPUT_INVALID",
            )
            _record_quiet_job_outcome(ok=False)
            skip(queue_id, force=True)
            mark_file_as_done(einfo.select, queue_id)
            await save2db()
            await save2db("batches")
            return

        if mux_args is not None:
            try:
                record_checkpoint(
                    queue_id,
                    "MUXED",
                    pass_index=_pass_idx,
                    dl_path=dl,
                    out_path=out,
                    extra={"decisions": decisions},
                    template_hash=_tpl_hash,
                    batch_select=einfo.select,
                    source_name=name,
                )
            except Exception:
                pass

        if getattr(_bot, "bloat_guard", getattr(conf, "BLOAT_GUARD", False)) and not (
            kept_original_path and dl and os.path.abspath(out) == os.path.abspath(dl)
        ):
            _in_b = size_of(dl) if file_exists(dl) else 0
            _out_b = size_of(out) if file_exists(out) else 0
            _max_ratio = float(
                getattr(_bot, "max_output_ratio", getattr(conf, "MAX_OUTPUT_RATIO", 0.98)) or 0.98
            )
            _bloated, _out_ratio = evaluate_output_bloat(_in_b, _out_b, _max_ratio)
            if _bloated:
                _bloat_reason = (
                    f"Output ({hbs(_out_b)}) >= {_max_ratio:.2f}x input ({hbs(_in_b)}, actual {_out_ratio:.2f}x)"
                )
                LOGS.warning(f"[thing] BLOAT_GUARD triggered for {name}: {_bloat_reason}")
                _bloat_html = (
                    f"<b>🛡️ Size-Bloat Guard Triggered</b>\n"
                    f"<code>{html_escape(name)}</code>\n"
                    f"• <code>{html_escape(_bloat_reason)}</code>\n"
                    f"<i>Upload skipped. Adjust CRF/preset or disable via <code>/parse bloat_guard off</code>.</i>"
                )
                for _t_msg in (op, msg_p):
                    if _t_msg:
                        try:
                            await edit_message(
                                _t_msg,
                                _bloat_html,
                                buttons=[],
                                force=True,
                                min_interval=0.0,
                                priority=tg_gate.PRIORITY_P1_IMPORTANT,
                                parse_mode="html",
                            )
                        except Exception:
                            pass
                if not kept_original_path and not (dl and os.path.abspath(out) == os.path.abspath(dl)):
                    s_remove(out)
                _record_failed_job(
                    queue_id,
                    name,
                    _bloat_reason,
                    job_val=job_val,
                    err_type="BLOAT_GUARD",
                )
                _record_quiet_job_outcome(ok=False)
                skip(queue_id, force=False)
                if ejob.pending():
                    keep_job_map = True
                    keep_ejob_state = True
                    keep_cached_download = bool(
                        download_ready
                        and dl
                        and file_exists(dl)
                        and (
                            (
                                download is not None
                                and (self_cached or using_cached_self or getattr(ejob, "prev_dl_client", None) is download)
                            )
                            or used_prefetch
                            or resumed_stage is not None
                        )
                    )
                    if keep_cached_download:
                        await cache_dl(cached=True, active_queue_id=queue_id)
                else:
                    keep_ejob_state = False
                    keep_cached_download = False
                    mark_file_as_done(einfo.select, queue_id)
                await save2db()
                await save2db("batches")
                return

        sut = time.time()
        _sg_in_b = size_of(dl) if (dl and file_exists(dl)) else int((_ckpt or {}).get("dl_size") or 0)
        _sg_out_b = size_of(out) if (out and file_exists(out)) else 0
        if kept_original_path and dl and os.path.abspath(out) == os.path.abspath(dl):
            if not size_guard_note:
                size_guard_note = "♻️ Kept original (resumed)"
        else:
            _sg_pol = getattr(_bot, "larger_output_policy", getattr(conf, "LARGER_OUTPUT_POLICY", "warn"))
            _sg_res = evaluate_larger_output_policy(
                _sg_in_b,
                _sg_out_b,
                policy=_sg_pol,
                dl_path=dl,
                out_path=out,
            )
            size_guard_note = _sg_res.get("note")
            if _sg_res.get("use_original") and dl and file_exists(dl):
                if out and os.path.abspath(out) != os.path.abspath(dl):
                    s_remove(out)
                out = dl
                file_name = path_split(out)[1]
                kept_original_path = True
                _kept_stage = (
                    resumed_stage
                    if resumed_stage in _POST_MUX_STAGES
                    else ("MUXED" if mux_args is not None else "ENCODED")
                )
                try:
                    record_checkpoint(
                        queue_id,
                        _kept_stage,
                        pass_index=_pass_idx,
                        dl_path=dl,
                        out_path=out,
                        template_hash=_tpl_hash,
                        batch_select=einfo.select,
                        source_name=name,
                    )
                except Exception:
                    pass

        if policies["auto_visual_diff"] and not kept_original_path and dl and file_exists(dl):
            try:
                decisions.update(
                    preset=_job_preset_name or "", spoiler=bool(_job_spoiler)
                )
                await asyncio.wait_for(quality_utils.visual(dl, out, input_duration, decisions, pyro, sender_id, conf, policies), 60)
            except Exception as visual_err:  # noqa: BLE001 - isolate optional analysis from primary upload
                LOGS.exception("Optional diff failed: %s", visual_err)
        if (
            _variant_fp and (_ckpt or kept_original_path or smart_remuxed or hw_fallback_used
                             or getattr(encode, "_oom_fallback_used", False)
                             or _variant_fp != exact_variant_recipe(queue_id, job_val, nani, _job_preset_name, message))
        ):
            _variant_fp = None

        fname = path_split(out)[1]
        _cap_in_bytes = size_of(dl) if (dl and file_exists(dl)) else int((_ckpt or {}).get("dl_size") or 0)
        _cap_out_bytes = size_of(out) if (out and file_exists(out)) else 0
        pcap, _cap_ctx, _cap_tmpl, _cap_out_profile = await _build_effective_job_caption(
            name=name,
            fname=fname,
            out=out,
            title=title,
            sn=sn,
            epi=epi,
            ani=ani,
            v=v,
            f=f,
            n=n,
            param_file=param_file,
            parse_extra=_parse_extra,
            src_meta=_src_meta,
            input_bytes=_cap_in_bytes,
            output_bytes=_cap_out_bytes,
            encode_seconds=max(0.0, eet - _set),
            preset_name=_job_preset_name,
            nani=nani,
            smart_remuxed=bool(smart_remuxed),
            return_out_profile=True,
        )
        _cap_parse_mode = None
        if _cap_tmpl:
            from bot.utils.caption_template import template_uses_html

            _cap_parse_mode = "html" if template_uses_html(_cap_tmpl) else "disabled"
        if size_guard_note and pcap is not None:
            _sg_line = (
                f"\n<i>{html_escape(size_guard_note)}</i>"
                if _cap_parse_mode == "html"
                else f"\n{size_guard_note}"
            )
            pcap = clamp_telegram_caption(f"{pcap}{_sg_line}", 1024, parse_mode=_cap_parse_mode)

        # --- Stage 3 Overlapped Producer-Consumer Pipeline Handoff (opt-in, single-pass) ---
        if (
            is_pipeline_overlap_enabled()
            and ejob.jobs() == 1
            and not is_batch
            and not getattr(_bot, "shutting_down", False)
        ):
            if dump_task is not None:
                if not dump_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(dump_task), timeout=30)
                    except asyncio.TimeoutError:
                        LOGS.warning(
                            f"[thing] dump_task timed out after 30s before pipeline handoff (queue_id={queue_id})"
                        )
                        dump_task.cancel()
                    except Exception:
                        pass
                try:
                    await dump_task
                except (asyncio.CancelledError, Exception):
                    pass
                dump_task = None

            isolated_thumb = isolate_thumb_for_upload(thumb2)
            if download and conf.COMP_MODE:
                download.un_register(True)
                download_unregistered = True

            _op_cid_p = extract_chat_id(op, fallback=None) if op is not None else None
            _op_mid_p = getattr(op, "id", None) if op is not None else None
            _pipe_log_enc_id = (
                f"{_op_cid_p}:{_op_mid_p}" if (_op_cid_p is not None and _op_mid_p is not None) else None
            )
            _org_sz_snap = size_of(dl) if (dl and file_exists(dl)) else int((_ckpt or {}).get("dl_size") or 0)
            _out_sz_snap = size_of(out) if (out and file_exists(out)) else 0
            _rec_h_snap = int(
                (_src_meta or {}).get("height")
                or ((_qmeta_job or {}).get("height") if isinstance(_qmeta_job, dict) else 0)
                or 0
            )
            _rec_uid_snap = (
                str((_qmeta_job or {}).get("file_unique_id") or "")
                if isinstance(_qmeta_job, dict)
                else ""
            )
            _avg_fps_snap = 0.0
            try:
                _p_fps = getattr(getattr(encode, "_progress_state", None), "fps", None)
                if isinstance(_p_fps, (int, float)) and float(_p_fps) > 0:
                    _avg_fps_snap = float(_p_fps)
                elif not smart_remuxed and (eet - _set) > 0.1 and float(input_duration or 0.0) > 0:
                    _src_fps_v = float((_src_meta or {}).get("fps") or 0.0)
                    if _src_fps_v > 0:
                        _avg_fps_snap = (float(input_duration) * _src_fps_v) / max(0.1, eet - _set)
            except Exception:
                _avg_fps_snap = 0.0

            ctx = UploadJobContext(
                variant_fp=_variant_fp,
                queue_id=queue_id,
                chat_id=chat_id,
                target_chat_id=extract_chat_id(msg_t, fallback=chat_id),
                target_c_id=target_c_id,
                enc_id=_id,
                log_enc_id=_pipe_log_enc_id,
                name=name,
                fname=fname,
                out=out,
                dl_to_clean=dl,
                dl_client=download,
                used_prefetch=bool(used_prefetch),
                thumb_path=isolated_thumb,
                src_uri=(
                    str(getattr(einfo, "uri", None))
                    if getattr(einfo, "uri", None)
                    and str(getattr(einfo, "uri", None)).lower().startswith(("http://", "https://"))
                    else None
                ),
                org_size=int(_org_sz_snap or 0),
                out_size=int(_out_sz_snap or 0),
                meta=_qmeta_job if isinstance(_qmeta_job, dict) else {},
                job_val=job_val,
                message=message,
                msg_p=msg_p,
                msg_t=msg_t,
                op=op,
                sender_id=sender_id,
                sender_id_num=sender_id_num,
                caption=pcap,
                caption_template=_cap_tmpl,
                caption_context=_cap_ctx,
                caption_parse_mode=_cap_parse_mode,
                spoiler=bool(_job_spoiler),
                src_meta=_src_meta if isinstance(_src_meta, dict) else None,
                sminfo=ejob.sminfo,
                input_duration=float(input_duration or 0.0),
                encode_s=max(0.0, eet - _set),
                etime=etime,
                dl_s=max(0.0, edt - sdt),
                dtime=dtime,
                mux_msg=f"Muxed in {mtime}\n" if mux_args else "",
                pass_idx=int(_pass_idx),
                param_file=param_file,
                pending_files=tuple(ejob.get_pending()),
                remaining_jobs=int(ejob.jobs()),
                template_hash=_tpl_hash,
                nani=nani,
                checkpoint_stage="MUXED" if mux_args is not None else "ENCODED",
                resumed_stage=resumed_stage,
                ckpt_uploaded_targets=frozenset(_ckpt_uploaded_targets),
                upload_targets=tuple(getattr(conf, "UPLOAD_TARGETS", ["telegram"]) or ["telegram"]),
                log_channel=log_channel,
                fchannel=_job_fchannel if _job_fchannel is not None else conf.FCHANNEL,
                fbanner=bool(conf.FBANNER),
                fsticker=conf.FSTICKER,
                fcodec=conf.FCODEC,
                v=v,
                f=f,
                n=n,
                ani=ani,
                rlsgrp=rlsgrp,
                select=einfo.select,
                cached_dl=bool(einfo.cached_dl),
                quiet_mode=bool(quiet_mode),
                job_preset_name=_job_preset_name,
                target_size_note=target_size_note,
                watermark_note=watermark_note,
                hdr_note=hdr_note,
                vfr_guard_note=vfr_guard_note,
                container_guard_note=container_guard_note,
                size_guard_note=size_guard_note,
                autocrop_note=autocrop_note,
                hardsub_note=hardsub_note,
                loudnorm_note=loudnorm_note,
                smart_audio_note=smart_audio_note,
                acrf_note=acrf_note,
                track_policy_note=track_policy_note,
                autorule_note=autorule_note,
                smart_remuxed=bool(smart_remuxed),
                smart_remux_note=smart_remux_note,
                hw_fallback_used=bool(hw_fallback_used),
                oom_fallback_used=bool(getattr(encode, "_oom_fallback_used", False)),
                dup_info=_dup_info if isinstance(_dup_info, dict) else None,
                rec_height=_rec_h_snap,
                rec_uid=_rec_uid_snap,
                avg_fps=_avg_fps_snap,
                lineage=dict(decisions),
                out_profile=_cap_out_profile if isinstance(_cap_out_profile, dict) else None,
            )

            if msg_p and upload_pipeline.is_active:
                try:
                    await tg_gate.safe_edit_message(
                        msg_p,
                        f"`Encoding complete. Queued for upload: {name}…`",
                        buttons=[],
                        priority=tg_gate.PRIORITY_LOW,
                        force=False,
                    )
                except Exception:
                    pass

            try:
                await upload_pipeline.enqueue(ctx)
            except PipelineShuttingDownError:
                LOGS.info(
                    f"[thing] Pipeline shutting down during handoff for queue_id={queue_id}; "
                    f"preserving ENCODED checkpoint & output for resume."
                )
                if isolated_thumb:
                    s_remove(isolated_thumb)
                    isolated_thumb = None
                keep_cached_download = True
                keep_journal_ckpt = True
                keep_job_map = True
                keep_ejob_state = False
                return
            isolated_thumb = None
            handed_off_to_pipeline = True
            keep_cached_download = True
            keep_journal_ckpt = True
            keep_job_map = True
            keep_ejob_state = False
            LOGS.info(
                f"[thing] Handed off queue_id={queue_id} ({name}) to Stage 3 upload pipeline; "
                f"advancing Stage 2 immediately."
            )
            return

        if msg_p:
            try:
                await tg_gate.safe_edit_message(
                    msg_p,
                    f"`Encoding complete. Uploading {name}…`",
                    buttons=[],
                    priority=tg_gate.PRIORITY_NORMAL,
                    force=True,
                )
            except Exception:
                pass
        elif quiet_mode:
            await _update_quiet_dashboard(chat_id, active_name=name, stage="Uploading", force=False)
        await edit_message(op, f"`Uploading…` `{out}`", force=True, min_interval=0.0) if op else None

        # --- Multi-destination upload via coordinator ---
        target_chat_id = extract_chat_id(msg_t, fallback=chat_id)

        def _on_upload_target_done(dest_name: str, _res_obj):
            if queue_id is None:
                return
            try:
                _dest_low = str(dest_name).lower()
                _ckpt_uploaded_targets.add(_dest_low)
                _stage_lbl = "UPLOADED_TG" if _dest_low == "telegram" else f"UPLOADED_{_dest_low.upper()}"
                record_checkpoint(
                    queue_id,
                    _stage_lbl,
                    pass_index=_pass_idx,
                    dl_path=dl,
                    out_path=out,
                    template_hash=_tpl_hash,
                    uploaded_target=_dest_low,
                    batch_select=einfo.select,
                    source_name=name,
                )
            except Exception:
                pass

        _up_extra = {}
        if _job_spoiler:
            _up_extra["has_spoiler"] = True
        if _ckpt_uploaded_targets:
            _up_extra["skip_targets"] = set(_ckpt_uploaded_targets)
        if _cap_tmpl and _re.search(r"\{\??part_tag\}", _cap_tmpl, _re.IGNORECASE) and _cap_ctx:
            _up_extra["caption_template"] = _cap_tmpl
            _up_extra["caption_context"] = _cap_ctx
        if _cap_parse_mode is not None:
            _up_extra["caption_parse_mode"] = _cap_parse_mode
        _up_extra["on_target_done"] = _on_upload_target_done

        upload_stage = await upload_to_all(
            filepath=out,
            chat_id=target_chat_id,
            reply_msg=msg_p,
            thumb=thumb2,
            caption=pcap,
            message=message,
            sender_id=sender_id,
            _id=_id,
            title=name,
            **_up_extra,
        )
        eut = time.time()
        utime = tf(eut - sut)

        # Check if upload stage was cancelled
        tg_result = upload_stage.telegram
        tr_result = upload_stage.turbo
        upload_was_cancelled = (
            (tg_result and not tg_result.success and tg_result.state == "CANCELLED")
            or (tr_result and not tr_result.success and tr_result.state == "CANCELLED" and not (tg_result and tg_result.success))
        )
        if upload_was_cancelled:
            # Preserve original cancellation behavior
            m = f"`Upload of {out} was cancelled!`"
            if msg_p:
                await edit_message(
                    msg_p,
                    m,
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tg_gate.PRIORITY_P1_IMPORTANT,
                )
            if op:
                await edit_message(
                    op,
                    m,
                    buttons=[],
                    force=True,
                    min_interval=0.0,
                    priority=tg_gate.PRIORITY_P1_IMPORTANT,
                )
            skip(queue_id, force=True)
            mark_file_as_done(einfo.select, queue_id)
            await save2db()
            await save2db("batches")
            s_remove(thumb2)
            if not kept_original_path and not (dl and os.path.abspath(out) == os.path.abspath(dl)):
                s_remove(out)
            return

        # Get the Telegram message object(s) for subsequent operations (copy, forward, reply)
        up = tg_result.message if tg_result and tg_result.success else None
        _tg_msgs = (
            list(tg_result.messages)
            if (tg_result and tg_result.success and getattr(tg_result, "messages", None))
            else ([up] if up else [])
        )

        # Log upload stage summary
        LOGS.info(f"[thing] {upload_stage.summary}")

        # If no destination succeeded, check if retryable or fail cleanly
        retryable_delivery = any(
            result is not None and not result.success and getattr(result, "retryable", False)
            for result in (tg_result, tr_result)
        )
        if not upload_stage.overall_success or (
            retryable_delivery and queue_id in get_queue()
            and retry_attempts(queue_id) + 1 < MAX_JOB_RETRIES
        ):
            _errors = []
            if tg_result and not tg_result.success:
                _errors.append(f"Telegram: {tg_result.error}")
            tr_result = upload_stage.turbo
            if tr_result and not tr_result.success:
                _errors.append(f"Turbo: {tr_result.error}")
            _err_detail = "; ".join(_errors) if _errors else "unknown"
            _active_results = [r for r in (tg_result, tr_result) if r is not None and not r.success]
            _can_retry_upload = (
                bool(_active_results)
                and any(getattr(r, "retryable", False) for r in _active_results)
                and queue_id is not None
                and defer_retry(queue_id, _err_detail, scope=upload_retry_scope(_active_results))
            )
            if _can_retry_upload:
                s_remove(thumb2)
                keep_journal_ckpt = True
                LOGS.warning(
                    f"[thing] Retryable upload failure (attempt {_job_attempts[queue_id]}/{MAX_JOB_RETRIES}): {_err_detail}"
                )
                try:
                    if msg_p:
                        await edit_message(
                            msg_p,
                            f"`⚠️ Upload failed temporarily (attempt {_job_attempts[queue_id]}/{MAX_JOB_RETRIES}). Retrying…`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    if op:
                        await edit_message(
                            op,
                            f"`⚠️ Upload failed temporarily (attempt {_job_attempts[queue_id]}/{MAX_JOB_RETRIES}). Retrying…`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                except Exception:
                    pass
                keep_job_map = True
                keep_ejob_state, keep_cached_download = await _prepare_retry_state(
                    queue_id,
                    download,
                    download_ready,
                    dl,
                    self_cached,
                    using_cached_self,
                    used_prefetch=used_prefetch,
                )
                if keep_journal_ckpt:
                    keep_cached_download = True
                await save2db()
                await save2db("batches")
                return
            s_remove(thumb2)
            if not kept_original_path and not (dl and os.path.abspath(out) == os.path.abspath(dl)):
                s_remove(out)
            LOGS.error(f"[thing] ALL UPLOADS FAILED | {_err_detail}")
            _record_failed_job(
                queue_id,
                name,
                _err_detail or "Upload failed",
                job_val=job_val,
                err_type="UPLOAD",
            )
            _record_quiet_job_outcome(ok=False)
            try:
                if msg_p:
                    await edit_message(
                        msg_p,
                        f"`Upload failed: {_err_detail}`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
                if op:
                    await edit_message(
                        op,
                        f"`Upload failed: {_err_detail}`",
                        buttons=[],
                        force=True,
                        min_interval=0.0,
                        priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    )
            except Exception:
                pass
            skip(queue_id, force=True)
            mark_file_as_done(einfo.select, queue_id)
            if _id:
                e_cancel().pop(_id, None)
            await save2db()
            await save2db("batches")
            return

        if msg_p:
            try:
                await msg_p.delete()
            except Exception:
                pass
        if op:
            try:
                await op.delete()
            except Exception:
                pass
        if _tg_msgs and op:
            for _part_msg in _tg_msgs:
                if hasattr(_part_msg, "copy"):
                    try:
                        await tg_gate.execute(
                            _part_msg.copy,
                            chat_id=log_channel,
                            priority=tg_gate.PRIORITY_NORMAL,
                            max_retries=2,
                        )
                    except Exception:
                        pass

        org_s = size_of(dl) if (dl and file_exists(dl)) else int((_ckpt or {}).get("dl_size") or 0)
        out_s = size_of(out) if (out and file_exists(out)) else 0
        pe = (100 - ((out_s / org_s) * 100)) if org_s > 0 else 0.0
        per = f"{pe:.2f}%"
        mux_msg = f"Muxed in {mtime}\n" if mux_args else ""
        oom_fallback_used = bool(getattr(encode, "_oom_fallback_used", False))
        detail_notes: list[str] = []
        if _job_preset_name:
            detail_notes.append(f"🎛 Preset: {_job_preset_name}")
        if target_size_note:
            detail_notes.append(target_size_note)
        if watermark_note:
            detail_notes.append(f"💧 Watermark: {watermark_note}")
        if hdr_note:
            detail_notes.append(f"🌈 Tonemap: {hdr_note}")
        if vfr_guard_note:
            detail_notes.append(f"🎞 VFR Guard: {vfr_guard_note}")
        if container_guard_note:
            detail_notes.append(f"📦 Container Guard: {container_guard_note}")
        if size_guard_note:
            detail_notes.append(size_guard_note)
        if autocrop_note:
            detail_notes.append(f"✂️ Auto-Crop: {autocrop_note}")
        if hardsub_note:
            detail_notes.append(f"📝 Hardsub: {hardsub_note}")
        if loudnorm_note:
            detail_notes.append(f"🔊 Loudness: {loudnorm_note}")
        if smart_audio_note:
            detail_notes.append(f"🎵 {smart_audio_note}")
        if acrf_note:
            detail_notes.append(f"🎯 {acrf_note}")
        if track_policy_note:
            detail_notes.append(f"🎛 Tracks Rule: {track_policy_note}")
        if autorule_note:
            detail_notes.append(f"🧭 Auto-Rule: {autorule_note}")
        if _job_spoiler:
            detail_notes.append("🫣 Privacy: Spoiler Mode")
        if resumed_stage:
            detail_notes.append(f"♻️ Resumed: {resumed_stage} checkpoint")
        if upload_stage.telegram and getattr(upload_stage.telegram, "part_count", 1) > 1:
            detail_notes.append(f"✂️ Telegram Auto-Split: {upload_stage.telegram.part_count} parts")
        if _dup_info:
            detail_notes.append(f"♻️ History match: {_dup_info['match_kind']}")
        if smart_remuxed:
            detail_notes.append(f"⚡ Mode: Smart Remuxed ({smart_remux_note})")
        if hw_fallback_used:
            detail_notes.append("🔄 Fallback: Software Encoder Retry")
        if oom_fallback_used:
            detail_notes.append("🧠 Fallback: Low-Memory OOM Retry")

        try:
            _rec_height = int(
                (_src_meta or {}).get("height")
                or ((_qmeta_job or {}).get("height") if isinstance(_qmeta_job, dict) else 0)
                or 0
            )
            _rec_uid = str((_qmeta_job or {}).get("file_unique_id") or "") if isinstance(_qmeta_job, dict) else ""
            _seq_avg_fps = 0.0
            try:
                _sp_fps = getattr(getattr(encode, "_progress_state", None), "fps", None)
                if isinstance(_sp_fps, (int, float)) and float(_sp_fps) > 0:
                    _seq_avg_fps = float(_sp_fps)
                elif not smart_remuxed and (eet - _set) > 0.1 and float(input_duration or 0.0) > 0:
                    _seq_src_fps = float((_src_meta or {}).get("fps") or 0.0)
                    if _seq_src_fps > 0:
                        _seq_avg_fps = (float(input_duration) * _seq_src_fps) / max(0.1, eet - _set)
            except Exception:
                _seq_avg_fps = 0.0
            from bot.utils.quarantine_utils import success
            from bot.workers.uploaders.coordinator import make_delivery_receipt

            success(queue_id)
            await record_encode_history(
                name=path_split(out)[1] if out else name,
                input_bytes=org_s,
                output_bytes=out_s,
                elapsed_s=max(0.0, eet - _set),
                codec=("copy" if kept_original_path else _extract_target_codec(nani, remuxed=smart_remuxed)),
                preset=_job_preset_name or "",
                remuxed=smart_remuxed,
                fallback=bool(hw_fallback_used or oom_fallback_used),
                media_seconds=float(input_duration or 0.0),
                dl_seconds=max(0.0, edt - sdt),
                up_seconds=max(0.0, eut - sut),
                height=_rec_height,
                file_unique_id=_rec_uid,
                delivery_receipt=make_delivery_receipt(
                    _variant_fp, tg_result, chat_id, saved_bytes=org_s,
                    encode_sec=max(0.0, eet - _set), caption=pcap, parse_mode=_cap_parse_mode,
                ),
                avg_fps=_seq_avg_fps,
                lineage=job_lineage(decisions, tg_result, chat_id),
            )
        except Exception as _hist_exc:
            LOGS.warning(f"[thing] Failed to record encode history: {_hist_exc}")

        _record_quiet_job_outcome(
            ok=True,
            saved_bytes=max(0, org_s - out_s),
            name=name,
            input_bytes=org_s,
            output_bytes=out_s,
            auto_healed=bool(oom_fallback_used),
            chat_id=chat_id,
        )

        _out_profile = dict(_cap_out_profile) if isinstance(_cap_out_profile, dict) else None
        mi = ejob.sminfo
        _eff_fc_seq = conf.FCHANNEL if _job_fchannel is None else _job_fchannel
        _need_mi = bool(up) and (not quiet_mode or bool(_eff_fc_seq))
        _want_dl_mi = bool(_need_mi and not mi and dl and file_exists(dl))
        _mi_fetched = bool(mi)
        forward_task = None
        if up:
            async def _fetch_dl_mi():
                nonlocal mi, _mi_fetched
                if _mi_fetched or not (dl and file_exists(dl)):
                    return
                _mi_fetched = True
                try:
                    mi = ejob.sminfo = await info(dl)
                except Exception:
                    mi = None

            try:
                from bot.utils.compare_utils import record_compare_pair

                _up_mid = getattr(up, "id", None)
                if isinstance(_up_mid, int) and not isinstance(_up_mid, bool):
                    _raw_src_uri = getattr(einfo, "uri", None)
                    _http_src_uri = (
                        str(_raw_src_uri)
                        if _raw_src_uri and str(_raw_src_uri).lower().startswith(("http://", "https://"))
                        else None
                    )
                    record_compare_pair(
                        extract_chat_id(msg_t, fallback=chat_id),
                        _up_mid,
                        src_chat_id=chat_id,
                        src_msg_id=source_msg_id,
                        src_path=dl if (dl and file_exists(dl)) else None,
                        src_name=name,
                        enc_name=fname,
                        src_uri=_http_src_uri,
                    )
            except Exception:
                pass
            # Generate and upload 10-screenshot gallery (and synced adaptive Auto-Sample when enabled)
            _shared_pool_dir = None
            _shared_pool_frames: list[tuple[float, str]] = []

            async def _run_gallery():
                ss_items = []
                gal_owned_dir = None
                try:
                    import shutil as _shutil
                    from bot.utils.screenshot_utils import (
                        cleanup_screenshots,
                        format_timestamp,
                        generate_screenshots,
                        overlay_timestamp_badge,
                    )
                    from bot.workers.uploaders.gallery import copy_gallery_to_log, upload_screenshot_gallery

                    if _shared_pool_frames:
                        # Reuse 10 evenly spaced raw frames from the shared 16-frame pool (zero extra FFmpeg!)
                        n_pool = len(_shared_pool_frames)
                        pick_count = min(10, n_pool)
                        if pick_count == n_pool:
                            chosen = list(_shared_pool_frames)
                        else:
                            chosen = [
                                _shared_pool_frames[int(round(i * (n_pool - 1) / max(1, pick_count - 1)))]
                                for i in range(pick_count)
                            ]
                        gal_owned_dir = safe_join_under("temp", f"gal_{uuid.uuid4().hex[:10]}")
                        os.makedirs(gal_owned_dir, exist_ok=True)
                        dur_ref = float((_out_profile or {}).get("duration") or input_duration or 0.0)
                        _gal_sem = asyncio.Semaphore(2)

                        async def _prep_gal_frame(idx: int, ts_v: float, src_p: str):
                            async with _gal_sem:
                                dst_p = os.path.join(gal_owned_dir, f"screenshot_{idx:03d}.jpg")
                                await sync_to_async(_shutil.copy2, src_p, dst_p)
                                ts_str = format_timestamp(ts_v, dur_ref or ts_v)
                                await sync_to_async(overlay_timestamp_badge, dst_p, ts_str, title=name)
                                return (ts_v, dst_p)

                        ss_items = list(
                            await asyncio.gather(
                                *(_prep_gal_frame(i, t, p) for i, (t, p) in enumerate(chosen, start=1))
                            )
                        )
                    else:
                        LOGS.info(f"[thing] Generating 10 screenshots from final video: {out}")
                        ss_items = await generate_screenshots(
                            video_path=out,
                            title=name,
                            count=10,
                        )
                    if ss_items:
                        gallery_reply_id = up.id if hasattr(up, "id") else None
                        target_chat = extract_chat_id(msg_t, fallback=chat_id)
                        gallery_res = await upload_screenshot_gallery(
                            chat_id=target_chat,
                            screenshot_items=ss_items,
                            reply_to_message_id=gallery_reply_id,
                            title=name,
                            **({"screenshot_dir": gal_owned_dir} if gal_owned_dir else {}),
                            **({"has_spoiler": True} if _job_spoiler else {}),
                        )
                        if gallery_res and log_channel and op:
                            await copy_gallery_to_log(gallery_res, log_channel, source_chat_id=target_chat)
                except Exception as e:
                    LOGS.error(f"[thing] Screenshot gallery stage failed: {e}")
                finally:
                    if gal_owned_dir:
                        s_remove(gal_owned_dir, folders=True)
                    elif ss_items:
                        try:
                            from bot.utils.screenshot_utils import cleanup_screenshots
                            cleanup_screenshots(ss_items)
                        except Exception:
                            pass

            async def _run_auto_sample():
                _sample_dir = None
                try:
                    from bot.utils.sample_utils import (
                        build_auto_sample_options,
                        format_auto_sample_caption,
                        generate_sample_montage,
                        get_effective_auto_sample_min_duration,
                    )
                    from bot.workers.uploaders.upload import Uploader as _SampleUploader

                    _valid_out_profile = (
                        _out_profile
                        if isinstance(_out_profile, dict) and float(_out_profile.get("duration") or 0.0) > 0.0
                        else None
                    )
                    _meta = _valid_out_profile or await asyncio.wait_for(
                        probe_media_details(out, timeout=20.0), timeout=25.0
                    )
                    _dur = _meta.get("duration") if isinstance(_meta, dict) else None
                    _min_dur = get_effective_auto_sample_min_duration()
                    _s_opts, _plan = build_auto_sample_options(
                        _dur,
                        getattr(conf, "AUTO_SAMPLE_ARGS", "-res 720 -q 26"),
                        min_duration=_min_dur,
                    )
                    if _s_opts is None or _plan is None:
                        _dur_s = f"{float(_dur):.1f}s" if _dur is not None else "unknown"
                        LOGS.info(
                            f"[AutoSample] Skipped: duration {_dur_s} < min {_min_dur}s"
                        )
                        return

                    _sample_dir = safe_join_under("temp", f"sample_{uuid.uuid4().hex[:10]}")
                    _sample_path, _s_segs, _ = await asyncio.wait_for(
                        generate_sample_montage(
                            out,
                            _sample_dir,
                            _s_opts,
                            output_name=fname,
                            prefetched_meta=_meta,
                        ),
                        timeout=180.0,
                    )
                    _num_c, _clip_s = _plan
                    _s_cap = format_auto_sample_caption(
                        fname,
                        _dur,
                        len(_s_segs) or _num_c,
                        _clip_s,
                        segments=_s_segs,
                    )
                    _s_up = _SampleUploader(sender_id_num, f"as:{target_c_id}:{getattr(up, 'id', 0)}")
                    _s_msg = await asyncio.wait_for(
                        _s_up.start(
                            extract_chat_id(msg_t, fallback=chat_id),
                            _sample_path,
                            None,
                            None,
                            _s_cap,
                            up,
                            force_video=True,
                            has_spoiler=_job_spoiler,
                        ),
                        timeout=180.0,
                    )
                    if _s_msg and log_channel and op and hasattr(_s_msg, "copy"):
                        await tg_gate.execute(
                            _s_msg.copy,
                            chat_id=log_channel,
                            priority=tg_gate.PRIORITY_NORMAL,
                            max_retries=2,
                        )
                except asyncio.TimeoutError:
                    LOGS.warning("[AutoSample] Timed out generating/uploading highlights (non-fatal)")
                except asyncio.CancelledError:
                    LOGS.info("[AutoSample] Cancelled (non-fatal)")
                    cur = asyncio.current_task()
                    if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                        raise
                except Exception as _as_exc:
                    LOGS.error(f"[AutoSample] Stage failed (non-fatal): {_as_exc}")
                finally:
                    if _sample_dir:
                        s_remove(_sample_dir, folders=True)

            async def _run_auto_sheet():
                _sheet_dir = None
                try:
                    from bot.utils.sheet_utils import (
                        SheetOptions,
                        format_sheet_caption,
                        generate_contact_sheet,
                        upload_contact_sheet,
                    )

                    _sheet_opts = SheetOptions(rows=4, cols=4, as_doc=False)
                    _sheet_dir = safe_join_under("temp", f"sheet_{uuid.uuid4().hex[:10]}")
                    _valid_sheet_meta = (
                        _out_profile
                        if isinstance(_out_profile, dict) and float(_out_profile.get("duration") or 0.0) > 0.0
                        else None
                    )
                    _sheet_path, _smeta = await asyncio.wait_for(
                        generate_contact_sheet(
                            out,
                            _sheet_dir,
                            _sheet_opts,
                            display_name=fname,
                            prefetched_meta=_valid_sheet_meta,
                            prefetched_frames=_shared_pool_frames or None,
                        ),
                        timeout=120.0,
                    )
                    _sh_cap = format_sheet_caption(fname, _sheet_opts, _smeta)
                    _sh_msg = await asyncio.wait_for(
                        upload_contact_sheet(
                            extract_chat_id(msg_t, fallback=chat_id),
                            _sheet_path,
                            _sh_cap,
                            reply_to_msg=up,
                            as_doc=False,
                            has_spoiler=_job_spoiler,
                        ),
                        timeout=60.0,
                    )
                    if _sh_msg and log_channel and op and hasattr(_sh_msg, "copy"):
                        await tg_gate.execute(
                            _sh_msg.copy,
                            chat_id=log_channel,
                            priority=tg_gate.PRIORITY_NORMAL,
                            max_retries=2,
                        )
                except asyncio.TimeoutError:
                    LOGS.warning("[AutoSheet] Timed out generating/uploading contact sheet (non-fatal)")
                except asyncio.CancelledError:
                    LOGS.info("[AutoSheet] Cancelled (non-fatal)")
                    cur = asyncio.current_task()
                    if cur and hasattr(cur, "cancelling") and cur.cancelling() > 0:
                        raise
                except Exception as _sh_exc:
                    LOGS.error(f"[AutoSheet] Stage failed (non-fatal): {_sh_exc}")
                finally:
                    if _sheet_dir:
                        s_remove(_sheet_dir, folders=True)

            if file_exists(out) and not quiet_mode:
                want_sample = bool(getattr(_bot, "auto_sample", conf.AUTO_SAMPLE))
                want_sheet = bool(getattr(_bot, "auto_sheet", getattr(conf, "AUTO_SHEET", False)))
                if _out_profile is None:
                    try:
                        from bot.utils.media_profile import probe_media_profile

                        _out_profile = await asyncio.wait_for(probe_media_profile(out, timeout=20.0), timeout=25.0)
                    except Exception:
                        _out_profile = None
                try:
                    if want_sheet:
                        # Extract 16 clean raw frames ONCE and share between Gallery (10 stamped) & Sheet (16)!
                        try:
                            from bot.utils.screenshot_utils import generate_screenshots
                            from bot.utils.sheet_utils import get_sheet_frame_semaphore

                            _shared_pool_dir = safe_join_under("temp", f"fpool_{uuid.uuid4().hex[:10]}")
                            os.makedirs(_shared_pool_dir, exist_ok=True)
                            async with get_sheet_frame_semaphore():
                                _shared_pool_frames = await asyncio.wait_for(
                                    generate_screenshots(
                                        video_path=out,
                                        title=name,
                                        count=16,
                                        work_dir=_shared_pool_dir,
                                        overlay_timestamps=False,
                                    ),
                                    timeout=90.0,
                                )
                        except Exception as _pool_exc:
                            LOGS.debug(f"[thing] Shared frame pool skipped: {_pool_exc}")
                            _shared_pool_frames = []

                    post_tasks = [_run_gallery()]
                    if want_sample:
                        post_tasks.append(_run_auto_sample())
                    if want_sheet:
                        post_tasks.append(_run_auto_sheet())
                    if _want_dl_mi and not _mi_fetched:
                        post_tasks.append(_fetch_dl_mi())
                    if len(post_tasks) == 1:
                        await post_tasks[0]
                    else:
                        await asyncio.gather(*post_tasks)
                finally:
                    if _shared_pool_dir:
                        s_remove(_shared_pool_dir, folders=True)

            if _want_dl_mi and not _mi_fetched:
                await _fetch_dl_mi()

            forward_task = track_background_task(
                forward_(
                    name,
                    out,
                    _tg_msgs if len(_tg_msgs) > 1 else up,
                    mi,
                    f,
                    ani,
                    n,
                    param_file,
                    queue_id=queue_id,
                    fchannel=_job_fchannel,
                ),
                name=f"forward:{queue_id}",
            )

        # Build upload stats (Turbo info if available)
        if upload_stage.turbo and upload_stage.turbo.success:
            _ti = upload_stage.turbo
            detail_notes.append(f"TurboViPlay Status: {_ti.state}")
            if _ti.video_id:
                detail_notes.append(f"TurboViPlay video_id: {_ti.video_id}")
        elif upload_stage.turbo and not upload_stage.turbo.success:
            _ti = upload_stage.turbo
            _err_txt = _ti.error or "Upload failed"
            detail_notes.append(f"TurboViPlay: ❌ {_ti.state} ({_err_txt})")

        dl_verb = "Cached" if einfo.cached_dl else "Downloaded"
        phase_lines = [
            f"• {dl_verb} in {dtime}",
            f"• Encoded in {etime}",
        ]
        if mux_msg:
            phase_lines.append(f"• {mux_msg.strip()}")
        phase_lines.append(f"• Uploaded in {utime}")
        phase_lines.extend(detail_notes)

        # Build compact Before -> After /diff using already-probed MediaProfile dicts (zero extra ffprobe!)
        try:
            from bot.utils.media_profile import probe_media_profile
            from bot.utils.ui_utils import format_encode_diff

            if _out_profile is None and out and file_exists(out):
                try:
                    _out_profile = await asyncio.wait_for(probe_media_profile(out, timeout=15.0), timeout=20.0)
                except Exception:
                    _out_profile = None
            if _src_meta is None and dl and file_exists(dl):
                try:
                    _src_meta = await asyncio.wait_for(probe_media_profile(dl, timeout=15.0), timeout=20.0)
                except Exception:
                    _src_meta = None

            _diff_fname = path_split(out)[1] if out else name
            _diff_mode_notes = " · ".join(
                x for x in (
                    f"Preset: {_job_preset_name}" if _job_preset_name else "",
                    smart_remux_note if smart_remuxed else "",
                    hdr_note or "",
                    autocrop_note or "",
                    track_policy_note or "",
                )
                if x
            )
            _diff_inline = format_encode_diff(
                _src_meta,
                _out_profile,
                input_bytes=org_s,
                output_bytes=out_s,
                elapsed_s=max(0.0, eet - _set),
                filename=_diff_fname,
                mode_note=_diff_mode_notes,
                as_card=False,
            )
            _diff_card = format_encode_diff(
                _src_meta,
                _out_profile,
                input_bytes=org_s,
                output_bytes=out_s,
                elapsed_s=max(0.0, eet - _set),
                filename=_diff_fname,
                mode_note=_diff_mode_notes,
                as_card=True,
            )
            _bot.last_encode_diff = _diff_card
            if not isinstance(getattr(_bot, "recent_encode_diffs", None), list):
                _bot.recent_encode_diffs = []
            _bot.recent_encode_diffs.append(_diff_card)
            if len(_bot.recent_encode_diffs) > 10:
                del _bot.recent_encode_diffs[:-10]
            if _diff_inline:
                phase_lines.append("")
                phase_lines.extend(_diff_inline.splitlines())
        except Exception as _diff_exc:
            LOGS.debug(f"[diff] Diff card generation skipped: {_diff_exc}")

        from bot.workers.auto.pipeline import build_encode_stats_html

        stats_html = build_encode_stats_html(
            path_split(out)[1] if out else name,
            org_s,
            out_s,
            per,
            phase_lines,
        )

        _mi_parts = []
        if rlsgrp:
            _mi_parts.append(f"<b>🏷 Source:</b> <code>[{html_escape(rlsgrp)}]</code>")
        if mi:
            _mi_parts.append(f'<b>📊 MediaInfo:</b> <a href="{html_escape(mi)}">View Report</a>')
        mi_html = "\n\n".join(_mi_parts)

        if up:
            if not quiet_mode:
                if mi_html:
                    try:
                        mi_msg = await tg_gate.execute(
                            up.reply,
                            mi_html,
                            parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                            disable_web_page_preview=True,
                            max_retries=2,
                        )
                        if mi_msg and op:
                            try:
                                await tg_gate.execute(
                                    mi_msg.copy,
                                    chat_id=log_channel,
                                    priority=tg_gate.PRIORITY_NORMAL,
                                    max_retries=2,
                                )
                            except Exception:
                                pass
                    except Exception:
                        pass

                try:
                    st_msg = await tg_gate.execute(
                        up.reply,
                        stats_html,
                        parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                        disable_web_page_preview=True,
                        max_retries=2,
                    )
                    if st_msg and op:
                        try:
                            await tg_gate.execute(
                                st_msg.copy,
                                chat_id=log_channel,
                                priority=tg_gate.PRIORITY_NORMAL,
                                max_retries=2,
                            )
                        except Exception:
                            pass
                except Exception:
                    pass
            elif op:
                try:
                    await reply_message(
                        op,
                        stats_html,
                        quote=True,
                        parse_mode="html",
                        disable_preview=True,
                        max_retries=2,
                        max_wait=5.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
            if forward_task:
                await forward_task
        else:
            # Remote-only mode: log stats to LOG_CHANNEL via op if available
            if op:
                try:
                    await reply_message(
                        op,
                        stats_html,
                        quote=True,
                        parse_mode="html",
                        disable_preview=True,
                        max_retries=2,
                        max_wait=5.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass

        _job_attempts.pop(queue_id, None)
        (_bot.queue_meta.get(queue_id) or {}).pop("retry", None)
        skip(queue_id)
        remaining_pass = bool(ejob.pending())
        if remaining_pass:
            keep_job_map = True
            keep_ejob_state = True
            keep_cached_download = bool(
                download_ready
                and dl
                and file_exists(dl)
                and (
                    (
                        download is not None
                        and (self_cached or using_cached_self or getattr(ejob, "prev_dl_client", None) is download)
                    )
                    or used_prefetch
                    or resumed_stage is not None
                )
            )
            if keep_cached_download:
                if queue_id is not None and dl:
                    _prev_pass_dl_paths[queue_id] = dl
                await cache_dl(cached=True, active_queue_id=queue_id)
            if queue_id is not None:
                try:
                    record_checkpoint(
                        queue_id,
                        "DOWNLOADED" if (keep_cached_download and dl and file_exists(dl)) else "PASS_DONE",
                        pass_index=_pass_idx + 1,
                        dl_path=dl if (keep_cached_download and dl and file_exists(dl)) else None,
                        batch_select=einfo.select,
                        source_name=name,
                        completed_passes=[_pass_idx],
                    )
                    keep_journal_ckpt = True
                except Exception:
                    pass
        else:
            if queue_id is not None:
                _prev_pass_dl_paths.pop(queue_id, None)
                try:
                    from bot.utils.journal_utils import clear_checkpoint as _clr_ckpt_done

                    _clr_ckpt_done(queue_id)
                except Exception:
                    pass
            keep_ejob_state = False
            keep_cached_download = False
            keep_journal_ckpt = False
            mark_file_as_done(einfo.select, queue_id)
        await save2db()
        await save2db("batches")
        try:
            s_remove(thumb2)
            _out_is_dl = bool(kept_original_path or (dl and out and os.path.abspath(out) == os.path.abspath(dl)))
            if not (_out_is_dl and keep_cached_download):
                s_remove(out)
        except Exception as _cln_exc:
            LOGS.debug(f"[thing] Post-complete cleanup warning: {_cln_exc}")

    except asyncio.CancelledError:
        LOGS.info(f"[thing] Transcode task cancelled for queue_id={queue_id}")
        keep_ejob_state = False
        _still_queued = queue_id is not None and (queue_id in get_queue() or queue_id in get_bqueue())
        _ckpt_c = None
        if queue_id is not None and _still_queued:
            try:
                from bot.utils.journal_utils import load_valid_checkpoint as _lvc

                _ckpt_c = _lvc(
                    queue_id,
                    pass_index=_pass_idx,
                    batch_select=einfo.select,
                    source_name=name,
                )
            except Exception:
                _ckpt_c = None
        _has_ckpt = _still_queued and _ckpt_c is not None
        _valid_ckpt_out = (
            os.path.abspath(_ckpt_c["out_path"])
            if (
                _has_ckpt
                and _ckpt_c.get("stage") in ("ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO")
                and _ckpt_c.get("out_path")
            )
            else None
        )
        keep_journal_ckpt = _has_ckpt
        keep_cached_download = _has_ckpt
        if getattr(_bot, "shutting_down", False) and _still_queued:
            keep_job_map = True
            if not keep_cached_download and download_ready and dl and file_exists(dl):
                keep_cached_download = True
        if dump_task and not dump_task.done():
            dump_task.cancel()
        if forward_task and not forward_task.done():
            forward_task.cancel()
        try:
            for tmp_p in (out, o_out, _out):
                if tmp_p and (_valid_ckpt_out is None or os.path.abspath(tmp_p) != _valid_ckpt_out):
                    s_remove(tmp_p)
            if thumb2:
                s_remove(thumb2)
            if isolated_thumb:
                s_remove(isolated_thumb)
                isolated_thumb = None
            if _id:
                e_cancel().pop(_id, None)
            if queue_id is not None:
                clear_self_cache(target_qid=queue_id)
        except Exception:
            pass
        raise

    except Exception as _exc:
        import traceback as _tb
        _tb_str = _tb.format_exc()
        await logger(_exc)
        # Classify error: only pause on truly critical/fatal errors.
        _exc_lower = str(_exc).lower()
        _is_flood = any(x in _exc_lower for x in ['floodwait', 'flood_wait', 'flood'])
        _critical = any(x in _exc_lower for x in [
            'pickle', 'database', 'mongodb',
            'permission denied', 'memoryerror',
            'out of memory', 'cannot allocate',
        ])
        # Always attempt cleanup regardless of critical/non-critical.
        try:
            # Clean up any partially-encoded or mux output files (never delete source `dl` when kept_original_path=True)
            if out and not kept_original_path and (not dl or os.path.abspath(out) != os.path.abspath(dl)):
                s_remove(out)
            if o_out:
                s_remove(o_out)
            if _out:
                s_remove(_out)
            if thumb2:
                s_remove(thumb2)
            if isolated_thumb:
                s_remove(isolated_thumb)
                isolated_thumb = None
        except Exception:
            pass

        _q_id = queue_id
        _e_id = _id

        if _is_flood:
            # Tier 1: Telegram FloodWait / Rate-control — preserve job in queue
            keep_job_map = True
            LOGS.warning(f"[thing] Preserving queue job {_q_id} due to Telegram rate limiting: {_exc}")
        elif _critical:
            # Tier 3 (Critical): System/DB failure — preserve job and pause bot, do NOT discard job
            keep_job_map = True
            LOGS.error(
                f"[thing] CRITICAL error: {type(_exc).__name__}: {_exc}\n"
                f"Traceback: {_tb_str}"
            )
            try:
                if _e_id:
                    e_cancel().pop(_e_id, None)
                await save2db()
                await save2db("batches")
            except Exception:
                pass
            error = (
                f"Critical error in encoding pipeline:\n"
                f"`{type(_exc).__name__}: {_exc}`\n"
                "Bot has been paused. Use /pause to unpause."
            )
            l_msg = await bc_msg(error)
            entime.pause_indefinitely(l_msg)
        else:
            # Tier 2: Transient / Unexpected runtime errors vs Corrupt/Rejected Poison failures
            attempts = retry_attempts(_q_id) + 1
            _err_cat, _ = classify_failure_category(str(_exc), type(_exc).__name__)
            _is_poison_exc = _err_cat in ("CORRUPT_MEDIA", "UPLOAD_REJECTED")
            if _q_id is not None and not _is_poison_exc and attempts < MAX_JOB_RETRIES:
                if _err_cat == "TRANSIENT_NET":
                    defer_retry(_q_id, type(_exc).__name__)
                else:
                    _job_attempts[_q_id] = attempts
                LOGS.warning(
                    f"[thing] Preserving queue job {_q_id} for retry "
                    f"(attempt {attempts}/{MAX_JOB_RETRIES}) after error ({type(_exc).__name__}): {_exc}"
                )
                if msg_t:
                    try:
                        await edit_message(
                            msg_t,
                            f"`⚠️ Transcode attempt {attempts}/{MAX_JOB_RETRIES} failed ({type(_exc).__name__}). Retrying…`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    except Exception:
                        pass
                keep_job_map = True
                keep_ejob_state, keep_cached_download = await _prepare_retry_state(
                    _q_id,
                    download,
                    download_ready,
                    dl,
                    self_cached,
                    using_cached_self,
                    used_prefetch=used_prefetch,
                )
                try:
                    if _e_id:
                        e_cancel().pop(_e_id, None)
                    await save2db()
                    await save2db("batches")
                except Exception:
                    pass
            else:
                # Retries exhausted or permanent error: explicitly mark failed and advance queue
                _job_attempts.pop(_q_id, None)
                LOGS.error(f"[thing] Pipeline job failed ({type(_exc).__name__}): {_exc}")
                LOGS.error(f"[thing] Traceback: {_tb_str}")
                try:
                    if _q_id is not None:
                        _q_entry = get_queue().get(_q_id)
                        _j_name = _q_entry[0] if isinstance(_q_entry, (list, tuple)) and _q_entry else str(_q_id)
                        _record_failed_job(
                            _q_id,
                            _j_name,
                            f"{type(_exc).__name__}: {_exc}",
                            job_val=_q_entry,
                            err_type=type(_exc).__name__,
                        )
                        _record_quiet_job_outcome(ok=False)
                        skip(_q_id, force=True)
                    if einfo.select is not None:
                        mark_file_as_done(einfo.select, _q_id)
                    if _e_id:
                        e_cancel().pop(_e_id, None)
                    await save2db()
                    await save2db("batches")
                except Exception:
                    pass
                if msg_t:
                    try:
                        await edit_message(
                            msg_t,
                            f"`❌ Encoding pipeline failed ({type(_exc).__name__}):` `{_exc}`",
                            buttons=[],
                            force=True,
                            min_interval=0.0,
                            priority=tg_gate.PRIORITY_P1_IMPORTANT,
                        )
                    except Exception:
                        pass

    finally:
        if _hardsub_tmp_dir:
            try:
                import shutil as _shutil_hs

                _shutil_hs.rmtree(_hardsub_tmp_dir, ignore_errors=True)
            except Exception:
                pass
        if forward_task is not None:
            if not forward_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(forward_task), timeout=15)
                except asyncio.TimeoutError:
                    forward_task.cancel()
                except Exception:
                    pass
            try:
                await forward_task
            except (asyncio.CancelledError, Exception):
                pass
        if dump_task is not None:
            if not dump_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(dump_task), timeout=30)
                except asyncio.TimeoutError:
                    LOGS.warning(f"[thing] dump_task timed out after 30s; cancelling before cleanup (queue_id={queue_id})")
                    dump_task.cancel()
                except Exception:
                    pass
            try:
                await dump_task
            except (asyncio.CancelledError, Exception):
                pass
        einfo.reset()
        if keep_journal_ckpt:
            keep_cached_download = True
        if not keep_cached_download:
            if download:
                if conf.COMP_MODE and not download_unregistered:
                    download.un_register(True)
                await download.clean_download()
                if queue_id is not None and (self_cached or using_cached_self or getattr(ejob, "prev_dl_client", None) is download):
                    cancel_prefetch(target_qid=queue_id)
                    clear_self_cache(target_qid=queue_id)
            elif used_prefetch or resumed_stage:
                if dl:
                    s_remove(dl, f"{dl}.temp")
                if queue_id is not None:
                    cancel_prefetch(target_qid=queue_id)
                    clear_self_cache(target_qid=queue_id)
        if not keep_journal_ckpt and queue_id is not None:
            try:
                from bot.utils.journal_utils import clear_checkpoint as _clr_ckpt

                _clr_ckpt(queue_id)
            except Exception:
                pass
        if not handed_off_to_pipeline:
            if _id:
                e_cancel().pop(_id, None)
                while _id in u_cancelled():
                    u_cancelled().remove(_id)
            _op_cid = extract_chat_id(op, fallback=None) if op is not None else None
            _op_mid = getattr(op, "id", None) if op is not None else None
            if _op_cid is not None and _op_mid is not None:
                _log_enc_id = f"{_op_cid}:{_op_mid}"
            if _log_enc_id:
                e_cancel().pop(_log_enc_id, None)
        if not keep_job_map and queue_id is not None:
            clear_job_map_override(queue_id)
        if not keep_ejob_state:
            if queue_id is not None:
                _prev_pass_dl_paths.pop(queue_id, None)
            ejob.reset(force=True)
        if (
            not handed_off_to_pipeline
            and not lookup_error
            and queue_id is not None
            and not getattr(_bot, "shutting_down", False)
        ):
            _digest_chat = queue_id[0] if isinstance(queue_id, tuple) and queue_id else None
            if _digest_chat is not None:
                if _is_quiet_mode():
                    if get_queue():
                        await _maybe_send_quiet_milestone_digest(_digest_chat)
                    elif not upload_pipeline.is_active:
                        await _maybe_send_quiet_digest(_digest_chat)
                elif not get_queue() and not upload_pipeline.is_active:
                    await _maybe_send_run_recap(_digest_chat)
        if queue_id is not None or download_ready or encode is not None:
            try:
                gc.collect()
            except Exception:
                pass
        if not getattr(_bot, "shutting_down", False):
            _base_sleep = 5.0 if tg_gate.is_flooded() else (0.0 if handed_off_to_pipeline else 1.0)
            _cooldown_s = float(
                getattr(_bot, "inter_job_cooldown_sec", getattr(conf, "INTER_JOB_COOLDOWN_SEC", 0.0)) or 0.0
            )
            if _cooldown_s > _base_sleep and (download_ready or encode is not None) and bool(get_queue()):
                LOGS.info(f"[thing] Polite inter-job cooldown: sleeping {_cooldown_s:.0f}s before next queued job…")
                await asyncio.sleep(_cooldown_s)
            elif _base_sleep > 0:
                await asyncio.sleep(_base_sleep)
            else:
                await asyncio.sleep(0)


def telegram_media_dc(message) -> int | None:
    from struct import error as StructError

    from pyrogram.file_id import FileId

    media = getattr(message, "video", None) or getattr(message, "document", None)
    file_id = getattr(media, "file_id", None)
    if isinstance(file_id, str):
        try:
            return FileId.decode(file_id).dc_id
        except (ValueError, TypeError, KeyError, IndexError, StructError):
            pass
    return None


def _resolve_encode_template(qid, param_file):
    template = ejob.get_template(param_file)
    if param_file != ffmpeg_file:
        return template, None, None
    preset, command = resolve_job_preset_command(qid)
    if command:
        return command, preset, command
    preset, command, _window = resolve_night_preset_override(has_explicit_or_autorule_preset=bool(preset))
    return (command, preset, command) if command else (template, None, None)


def exact_variant_recipe(qid, job, template, preset, message) -> str | None:
    """Allow the cached path only for a single, deterministic Telegram output."""
    from bot.utils.autorule_utils import evaluate_autorules
    from bot.utils.history_utils import compute_recipe_fingerprint
    from bot.utils.track_utils import get_track_policy
    from bot.utils.watermark_utils import load_watermark_config
    from bot.workers.handlers.settings import snapshot_runtime_settings

    if not getattr(_bot, "reuse_exact_variant", conf.REUSE_EXACT_VARIANT):
        return None
    media = getattr(message, "video", None) or getattr(message, "document", None)
    uid = getattr(media, "file_unique_id", None)
    meta = dict(_bot.queue_meta.get(qid) or {})
    name, _, options = job
    direct = options[3]
    if (
        not isinstance(uid, str) or not uid or uid != meta.get("file_unique_id")
        or ejob.jobs() != 1 or bool(options[4][1])
        or tuple(conf.UPLOAD_TARGETS) != ("telegram",)
        or not isinstance(template, str) or not template.strip()
        or _has_unquoted_shell_syntax(template) or file_exists(mux_file)
        or options[4][0]
        or peek_effective_job_map(qid, consume_pending=False)
    ):
        return None
    argv = shlex.split(template)
    if (
        not argv or os.path.basename(argv[0]) != "ffmpeg" or argv.count("-i") != 1
        or argv.index("-i") + 1 >= len(argv) or argv[argv.index("-i") + 1] != "{}"
        or any(option in template for option in ("movie=", "subtitles=", "drawtext=", "-attach", "-filter_complex_script"))
    ):
        return None
    settings = snapshot_runtime_settings()
    from bot.utils.video_intel import enabled
    if enabled(settings) or settings["auto_quality_check"] or settings["auto_visual_diff"]:
        return None
    if (
        get_track_policy().get("enabled") or load_watermark_config().get("enabled")
        or any(meta.get(k) for k in ("target_size_bytes", "norm", "hardsub", "watermark", "autocrop", "fchannel", "skip"))
        or any(settings[k] for k in ("auto_crop", "smart_remux", "caption_template", "auto_sample", "auto_sheet"))
        or (meta.get("smart_audio") or settings["smart_audio_policy"]) != "off"
        or (meta.get("adaptive_crf") or settings["adaptive_crf_mode"]) != "off"
        or conf.FCHANNEL
    ):
        return None
    context = dict(meta, filename=name, chat_id=meta.get("source_chat_id", qid[0]),
                   duration=meta.get("media_seconds"))
    if evaluate_autorules(context, stage="enqueue", explicit_fields=meta.get("explicit_fields"))["pending_probe_rules"]:
        return None
    from bot import filter_file, release_name, release_name_b, rename_file, thumb

    files = {}
    for path in (filter_file, rename_file, thumb):
        if file_exists(path):
            try:
                with open(path, "rb") as handle:
                    payload = handle.read(1024 * 1024 + 1)
                if len(payload) > 1024 * 1024:
                    return None
                files[path] = hashlib.sha256(payload).hexdigest()
            except OSError:
                return None
    try:
        return compute_recipe_fingerprint({
            "version": 1, "template": template, "preset": preset, "source_name": name,
            "release_names": [release_name, release_name_b, conf.C_LINK],
            "filename_stem": split_ext(direct or name)[0], "job_options": options,
            "rename": getattr(_bot, "custom_rename", None), "assets": files,
            "media_flags": {key: meta.get(key) for key in ("spoiler", "tonemap", "smart_audio", "adaptive_crf")},
            "settings": {key: settings[key] for key in (
                "smart_thumb", "clean_metadata", "clean_filename_enabled", "spoiler_mode",
                "hdr_mode", "use_caption", "upload_as_video", "larger_output_policy",
                "bloat_guard", "max_output_ratio", "upload_targets", "auto_split_2gb",
            )},
        })
    except (TypeError, ValueError):
        return None
