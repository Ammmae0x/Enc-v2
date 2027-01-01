from __future__ import annotations

import asyncio
from typing import Any

from bot.utils.file_io import file_io


def _shell_safe_meta(value: str) -> str:
    """Neutralize shell metacharacters when a string command fallback is unavoidable."""
    s = str(value if value is not None else "")
    s = s.replace("\x00", "").replace("\r", " ").replace("\n", " ")
    for ch in (
        "\\",
        "'",
        '"',
        "$",
        "`",
        ";",
        "|",
        "&",
        "<",
        ">",
        "(",
        ")",
        "{",
        "}",
        "*",
        "?",
        "[",
        "]",
        "~",
        "!",
    ):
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


async def another(
    text, title, epi, sea, metadata, dl, *, keep_placeholders: bool = False
):
    from . import transcode as facade

    a_auto_disp = "-disposition:a auto"
    s_auto_disp = "-disposition:s auto"
    a_pos_in_stm = None
    s_pos_in_stm = None
    if a_auto_disp in text or s_auto_disp in text:
        _stm_result = await facade.pos_in_stm(dl)
        a_pos_in_stm = _stm_result[0] if _stm_result else None
        s_pos_in_stm = _stm_result[1] if _stm_result else None

    ep_info, meta_val = facade._compute_another_subs(title, epi, sea, metadata)

    if not keep_placeholders:
        if ep_info and "This Episode" in text:
            text = text.replace("This Episode", facade._shell_safe_meta(ep_info))
        if "Fileinfo" in text:
            text = text.replace("Fileinfo", facade._shell_safe_meta(meta_val or ""))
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


def _has_unquoted_shell_syntax(tmpl: str) -> bool:
    """Return True if template contains shell operators, redirections, subshells, or unescaped command substitution."""
    from . import transcode as facade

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
        lex = facade.shlex.shlex(tmpl, posix=True, punctuation_chars="();<>|&")
        lex.whitespace_split = False
        for tok in lex:
            if tok in facade._SHELL_OPS:
                return True
    except ValueError:
        return True
    return False


def _find_ffmpeg_binary_index(argv: list[str]) -> int | None:
    """Return index of ffmpeg/ffmpeg.exe executable after skipping supported process wrappers."""
    from . import transcode as facade

    n = len(argv)
    i = 0
    while i < n:
        tok = str(argv[i])
        base = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base in ("ffmpeg", "ffmpeg.exe"):
            return i
        if base not in facade._FFMPEG_WRAPPERS:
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
                if t in (
                    "-u",
                    "--unset",
                    "-C",
                    "--chdir",
                    "-S",
                    "--split-string",
                    "-a",
                    "--argv0",
                ):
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
                if t in (
                    "-c",
                    "--class",
                    "-n",
                    "--classdata",
                    "-p",
                    "--pid",
                    "-P",
                    "--pgid",
                    "-u",
                    "--uid",
                ):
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
                if t in (
                    "-T",
                    "--sched-runtime",
                    "-P",
                    "--sched-period",
                    "-D",
                    "--sched-deadline",
                    "-p",
                    "--pid",
                ):
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            if i < n and facade._re.fullmatch(r"-?\d+", str(argv[i])):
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
                if (
                    nxt_base not in ("ffmpeg", "ffmpeg.exe")
                    and nxt_base not in facade._FFMPEG_WRAPPERS
                ):
                    i += 1
            continue

    return None


def _ensure_nonblocking_ffmpeg_args(argv: list[str]) -> list[str]:
    """Ensure FFmpeg invocations carry -y (unless -n explicitly requested) after the ffmpeg executable."""
    from . import transcode as facade

    if not argv:
        return argv
    ffmpeg_idx = facade._find_ffmpeg_binary_index(argv)
    if ffmpeg_idx is None:
        return argv
    ff_args = argv[ffmpeg_idx + 1 :]
    if "-y" not in ff_args and "-n" not in ff_args:
        return [*argv, "-y"]
    return argv


def _quote_unquoted_shell_arg(value: str) -> str:
    from . import transcode as facade

    s = str(value).replace("\x00", "")
    return (
        facade.shlex.quote(s)
        if facade.os.name != "nt"
        else facade.subprocess.list2cmdline([s])
    )


def _format_shell_placeholder_value(value: str, quote_ctx: str) -> str:
    from . import transcode as facade

    clean = str(value if value is not None else "").replace("\x00", "")
    if quote_ctx == "single":
        return clean.replace("'", "'\\''")
    if quote_ctx == "double":
        escaped = clean
        for ch in ("\\", '"', "$", "`"):
            escaped = escaped.replace(ch, "\\" + ch)
        return escaped
    return facade._quote_unquoted_shell_arg(clean)


def _substitute_shell_template(
    template: str,
    src: str,
    dst: str,
    ep_info: str | None = None,
    metadata: str | None = None,
) -> str:
    """Single-pass POSIX-quote-aware placeholder substitution for fallback shell commands."""
    from . import transcode as facade

    src_dst = (str(src), str(dst))
    path_idx = 0
    out_parts: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(template)

    while i < n:
        ctx = "single" if in_single else ("double" if in_double else "none")
        if (
            not in_single
            and not in_double
            and template.startswith('"""{}"""', i)
            and path_idx < 2
        ):
            out_parts.append(
                facade._format_shell_placeholder_value(src_dst[path_idx], "none")
            )
            path_idx += 1
            i += 8
            continue
        if template.startswith("{}", i) and path_idx < 2:
            out_parts.append(
                facade._format_shell_placeholder_value(src_dst[path_idx], ctx)
            )
            path_idx += 1
            i += 2
            continue
        if ep_info is not None and template.startswith("This Episode", i):
            out_parts.append(facade._format_shell_placeholder_value(ep_info, ctx))
            i += len("This Episode")
            continue
        if metadata is not None and template.startswith("Fileinfo", i):
            out_parts.append(facade._format_shell_placeholder_value(metadata, ctx))
            i += len("Fileinfo")
            continue

        ch = template[i]
        if in_single:
            if ch == "'":
                in_single = False
            out_parts.append(ch)
            i += 1
        elif in_double:
            if (
                ch == "\\"
                and i + 1 < n
                and template[i + 1] in ("$", "`", '"', "\\", "\n")
            ):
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
    from . import transcode as facade

    cmd = facade._re.sub(r"[ \t]*(?<!\\)\\[ \t]*\r?\n[ \t]*", " ", str(cmd or ""))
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
            if (
                c == "\\"
                and idx + 1 < len(cmd)
                and cmd[idx + 1] in ("$", "`", '"', "\\", "\n")
            ):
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
        seg_tokens = facade.shlex.split(ff_seg, posix=True)
    except ValueError:
        return cmd
    ffmpeg_idx = facade._find_ffmpeg_binary_index(seg_tokens)
    if ffmpeg_idx is None:
        return cmd
    ff_args = seg_tokens[ffmpeg_idx + 1 :]
    if "-y" in ff_args or "-n" in ff_args:
        return cmd
    ff_raw = seg_tokens[ffmpeg_idx]
    m_bin = facade._re.search(
        r"(?<!\S)" + facade._re.escape(ff_raw) + r"(?=\s|$)", ff_seg
    )
    if m_bin:
        return f"{ff_seg[: m_bin.end()]} -y{ff_seg[m_bin.end() :]}{rest}"
    stripped_seg = ff_seg.rstrip()
    trailing_ws = ff_seg[len(stripped_seg) :]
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
        rem = (
            len(job_obj.get_pending())
            if hasattr(job_obj, "get_pending")
            else int(job_obj.jobs() or 0)
        )
        if total_snaps >= rem and total_snaps > 0:
            return max(0, total_snaps - rem)
    except Exception:
        pass
    return 0


def _extract_target_codec(cmd_or_tpl: Any, *, remuxed: bool = False) -> str:
    """Extract normalized video codec label from FFmpeg argv/template for history analytics."""
    from . import transcode as facade

    if remuxed:
        return "remux"
    try:
        if isinstance(cmd_or_tpl, (list, tuple)):
            tokens = [str(t) for t in cmd_or_tpl]
        else:
            from bot.workers.encoders.encode import sanitize_ffmpeg_template

            tokens = facade.shlex.split(
                sanitize_ffmpeg_template(str(cmd_or_tpl or "")), posix=True
            )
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
    from . import transcode as facade

    if direct_override or not bool(
        getattr(facade._bot, "clean_filename_enabled", False)
    ):
        return raw_name
    try:
        from bot.utils.caption_template import clean_filename

        target_vc = facade._extract_target_codec(cmd_or_tpl)
        cleaned = clean_filename(raw_name, target_vcodec=target_vc or None)
        return cleaned or raw_name
    except Exception:
        return raw_name


def evaluate_media_os_workflows(
    queue_id: Any,
    *,
    name: str,
    src_meta: Any,
    input_duration: float,
    qmeta_dict: dict[str, Any],
    decisions: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate opt-in DAG workflows (`workflow_engine`) without overriding explicit CLI flags."""
    from bot.utils import workflow_engine
    from bot.utils.autorule_utils import apply_autorule_actions_to_meta
    from bot.utils.video_filters import is_hdr_profile

    if not workflow_engine.is_enabled():
        return {}
    rules = workflow_engine.list_workflows(include_legacy=False)
    if not rules:
        return {}
    meta = src_meta if isinstance(src_meta, dict) else {}
    explicit = set(qmeta_dict.get("explicit_fields") or ())
    if "priority" in explicit:
        explicit.add("pri")
    item = {
        "id": str(queue_id),
        "name": str(name or ""),
        "size_bytes": int(meta.get("size_bytes") or qmeta_dict.get("size_bytes") or 0),
        "height": int(meta.get("height") or qmeta_dict.get("height") or 0),
        "hdr": bool(is_hdr_profile(meta) or meta.get("is_hdr") or decisions.get("is_hdr")),
        "codec": str(meta.get("vcodec") or meta.get("codec") or ""),
        "duration_sec": float(input_duration or meta.get("duration") or 0.0),
        "content_class": str(decisions.get("category") or qmeta_dict.get("category") or "general"),
    }
    sim = workflow_engine.dry_run(rules, [item], trigger="on_probe")
    if not sim.get("matched_count"):
        sim = workflow_engine.dry_run(rules, [item], trigger="on_enqueue")
    if not sim.get("matched_count"):
        return {}
    match = sim["matches"][0]
    applied: dict[str, Any] = {}
    for act in match.get("planned_actions") or ():
        kind = act.get("type")
        params = act.get("params") or {}
        if kind == "select_preset" and params.get("preset") and "preset" not in explicit:
            preset_name = str(params["preset"]).strip().lower()
            if preset_name:
                qmeta_dict["preset"] = preset_name
                applied["preset"] = preset_name
        elif kind == "set_priority" and params.get("priority") is not None:
            if apply_autorule_actions_to_meta(qmeta_dict, {"pri": params["priority"]}, explicit_fields=explicit):
                applied["priority"] = params["priority"]
        elif kind == "set_target_size" and params.get("target_size"):
            if apply_autorule_actions_to_meta(qmeta_dict, {"target": params["target_size"]}, explicit_fields=explicit):
                applied["target_size"] = str(params["target_size"])
        elif kind == "adaptive_per_title":
            mode = str(params.get("mode") or "recommend").strip().lower()
            if mode in ("recommend", "auto"):
                decisions["workflow_adaptive_mode"] = mode
                applied["adaptive_per_title"] = mode
        elif kind == "enable_preprocess":
            decisions["workflow_preprocess"] = dict(params)
            applied["enable_preprocess"] = dict(params)
    if match.get("matched_workflows"):
        decisions["workflow_matches"] = list(match["matched_workflows"])
    return applied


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
) -> tuple[dict[str, Any], str | None, Any, dict[str, Any] | None]:
    """Evaluate post-probe autorules (`height`/`dur`) without overriding explicit CLI flags."""
    from . import transcode as facade

    qmeta_map = getattr(facade._bot, "queue_meta", None)
    qmeta_existing = (
        qmeta_map.get(queue_id)
        if (queue_id is not None and isinstance(qmeta_map, dict))
        else None
    )
    qmeta_dict = dict(qmeta_existing) if isinstance(qmeta_existing, dict) else {}

    try:
        from bot.utils.autorule_utils import (
            apply_autorule_actions_to_meta,
            evaluate_autorules,
            extract_profile_autorule_fields,
            load_autorules,
            rule_has_probe_matchers,
        )

        rules = await file_io(load_autorules)
        from bot.utils import intel_settings, workflow_engine
        from bot.utils.content_classifier import classify, detect
        from bot.utils.preset_utils import get_preset

        policies = policies or intel_settings.snapshot(facade._bot)
        decisions = decisions if decisions is not None else {}
        overrides = policies.get("classifier_overrides", {})
        mode = policies["content_classifier_mode"]
        wf_active = workflow_engine.is_enabled()
        classify_job = (
            mode != "off"
            or overrides
            or policies["auto_visual_diff"]
            or any(r["matchers"].get("category") for r in rules)
        )
        if not classify_job and not wf_active and not any(rule_has_probe_matchers(r) for r in rules):
            return {}, None, src_meta, (qmeta_dict or qmeta_existing)

        if src_meta is None and dl and await file_io(facade.file_exists, dl):
            src_meta = await facade.probe_media_details(dl)

        if classify_job:
            if not decisions.get("category"):
                nsfw_mode = policies.get("nsfw_visual_mode", "off") if mode != "off" else "off"
                scan_options = {}
                if nsfw_mode != "off":
                    nsfw_outcome = {"status": "unavailable", "reason": "incomplete", "mode": nsfw_mode}
                    decisions["nsfw_scan"] = nsfw_outcome
                    scan_options = {"nsfw_mode": nsfw_mode, "nsfw_outcome": nsfw_outcome}
                try:
                    async with facade.asyncio.timeout(20):
                        kind, score = await detect(
                            dl,
                            name,
                            src_meta or {},
                            overrides,
                            mode != "off"
                            and policies.get("classifier_visual_probe", True)
                            and bool((src_meta or {}).get("duration")),
                            **scan_options,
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
            facade.LOGS.info("Category %s for %s", decisions["category"], name)

        wf_applied = {}
        if wf_active:
            try:
                # Use the available classification before evaluating on-probe rules.
                # When classification is disabled, only use metadata for workflow matching.
                wf_decisions = decisions
                if not decisions.get("category") and not qmeta_dict.get("category"):
                    kind, _ = classify(name, src_meta or {}, overrides=overrides)
                    wf_decisions = {**decisions, "category": kind}
                wf_applied = await file_io(
                    evaluate_media_os_workflows,
                    queue_id,
                    name=name,
                    src_meta=src_meta,
                    input_duration=input_duration,
                    qmeta_dict=qmeta_dict,
                    decisions=wf_decisions,
                )
                if wf_decisions is not decisions:
                    for key in ("workflow_matches", "workflow_adaptive_mode", "workflow_preprocess"):
                        if key in wf_decisions:
                            decisions[key] = wf_decisions[key]
                if wf_applied and queue_id is not None and isinstance(qmeta_map, dict):
                    qmeta_map[queue_id] = qmeta_dict
            except Exception as wf_exc:  # noqa: BLE001
                facade.LOGS.debug(f"[workflow_engine] Evaluation skipped: {wf_exc}")
        height_val = (
            int((src_meta or {}).get("height") or qmeta_dict.get("height") or 0) or None
        )
        dur_val = (
            float(
                input_duration
                or (src_meta or {}).get("duration")
                or qmeta_dict.get("media_seconds")
                or 0.0
            )
            or None
        )
        size_val = (
            await file_io(facade.size_of, dl) if (dl and await file_io(facade.file_exists, dl)) else 0
        ) or int(qmeta_dict.get("size_bytes") or 0)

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
        ev = evaluate_autorules(
            ar_ctx, rules=rules, stage="post_probe", explicit_fields=explicit_fields
        )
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
        if not actions and not wf_applied:
            return {}, None, src_meta, (qmeta_dict or qmeta_existing)

        applied = {**wf_applied, **apply_autorule_actions_to_meta(
            qmeta_dict, actions, explicit_fields=explicit_fields
        )}
        if applied and queue_id is not None and isinstance(qmeta_map, dict):
            qmeta_map[queue_id] = qmeta_dict

        note = None
        if applied:
            parts = [
                f"{k}={'on' if v else 'off'}" if isinstance(v, bool) else f"{k}={v}"
                for k, v in applied.items() if k != "caption_template"
            ]
            note = ", ".join(parts)
            facade.LOGS.info(
                f"[autorule] Post-probe applied ({note}) for queue_id={queue_id}"
            )
        return applied, note, src_meta, (qmeta_dict or qmeta_existing)
    except Exception as exc:
        facade.LOGS.debug(
            f"[autorule] Post-probe evaluation skipped (non-fatal): {exc}"
        )
        return {}, None, src_meta, (qmeta_dict or qmeta_existing)


def _extract_map_kept_stream_indices(
    map_args: list[str],
    src_meta: dict[str, Any] | None,
) -> tuple[list[int] | None, list[int] | None]:
    """Resolve ordered kept source stream indices for audio and subtitle from `map_args`."""
    if not map_args or not isinstance(src_meta, dict):
        return None, None
    src_a = [
        s
        for s in (src_meta.get("audio_streams") or [])
        if isinstance(s, dict) and s.get("index") is not None
    ]
    src_s = [
        s
        for s in (src_meta.get("subtitle_streams") or [])
        if isinstance(s, dict) and s.get("index") is not None
    ]
    a_by_abs = {int(s["index"]): int(s["index"]) for s in src_a}
    s_by_abs = {int(s["index"]): int(s["index"]) for s in src_s}

    kept_a: list[int] = []
    kept_s: list[int] = []
    saw_map = False
    i = 0
    while i < len(map_args):
        tok = str(map_args[i])
        spec: str | None = None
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
        clean = spec.rstrip("?")
        if clean.startswith("-"):
            neg = clean[1:]
            if neg == "0":
                kept_a.clear()
                kept_s.clear()
            elif neg == "0:a":
                kept_a.clear()
            elif neg == "0:s":
                kept_s.clear()
            elif neg.startswith("0:a:") and neg[4:].isdigit():
                rel = int(neg[4:])
                if 0 <= rel < len(src_a):
                    tgt = int(src_a[rel]["index"])
                    kept_a = [x for x in kept_a if x != tgt]
            elif neg.startswith("0:s:") and neg[4:].isdigit():
                rel = int(neg[4:])
                if 0 <= rel < len(src_s):
                    tgt = int(src_s[rel]["index"])
                    kept_s = [x for x in kept_s if x != tgt]
            elif neg.startswith("0:") and neg[2:].isdigit():
                abs_i = int(neg[2:])
                if abs_i in a_by_abs:
                    kept_a = [x for x in kept_a if x != abs_i]
                elif abs_i in s_by_abs:
                    kept_s = [x for x in kept_s if x != abs_i]
            continue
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
    src_meta: dict[str, Any] | None,
) -> Any:
    """Remap or clear stale `-disposition:a*`/`-disposition:s*` indices after `/tracks` subsetting."""
    from . import transcode as facade

    if not cmd or not map_args:
        return cmd
    is_list = isinstance(cmd, (list, tuple))
    if not is_list and facade._has_unquoted_shell_syntax(str(cmd)):
        return cmd

    from bot.workers.encoders.encode import _cmd_tokens

    tokens = _cmd_tokens(cmd)
    if not tokens:
        return cmd

    has_disp = any(
        str(t).lower().startswith(("-disposition:a", "-disposition:s")) for t in tokens
    )
    if not has_disp:
        return cmd

    has_map_disp_a = any(str(t).lower().startswith("-disposition:a") for t in map_args)
    has_map_disp_s = any(str(t).lower().startswith("-disposition:s") for t in map_args)
    kept_a, kept_s = facade._extract_map_kept_stream_indices(map_args, src_meta)

    src_a = [
        s
        for s in ((src_meta or {}).get("audio_streams") or [])
        if isinstance(s, dict) and s.get("index") is not None
    ]
    src_s = [
        s
        for s in ((src_meta or {}).get("subtitle_streams") or [])
        if isinstance(s, dict) and s.get("index") is not None
    ]

    def _remap_kind(
        kind: str,
        has_map_disp: bool,
        src_list: list[dict[str, Any]],
        kept: list[int] | None,
        tok_list: list[str],
    ) -> list[str]:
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
                suffix = low[len(prefix_idx) :]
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
    return " ".join(facade.shlex.quote(t) if t != "{}" else '"{}"' for t in rewritten)


def _build_ffmpeg_exec(
    template: str,
    src: str,
    dst: str,
    ep_info: str | None = None,
    metadata: str | None = None,
    *,
    allow_shell_fallback: bool = True,
):
    """Build a direct execve argv list for FFmpeg templates when free of shell operators,
    falling back to a safely quoted shell command only for genuine multi-command pipelines.
    """
    from bot.workers.encoders.encode import sanitize_ffmpeg_template

    from . import transcode as facade

    tmpl = sanitize_ffmpeg_template(str(template or ""))
    for _tok in (facade._SRC_TOK, facade._DST_TOK):
        if '"""{}"""' in tmpl:
            tmpl = tmpl.replace('"""{}"""', _tok, 1)
        elif "{}" in tmpl:
            tmpl = tmpl.replace("{}", _tok, 1)

    if ep_info is not None and "This Episode" in tmpl:
        tmpl = tmpl.replace("This Episode", facade._EP_TOK)
    if metadata is not None and "Fileinfo" in tmpl:
        tmpl = tmpl.replace("Fileinfo", facade._META_TOK)

    if not facade._has_unquoted_shell_syntax(tmpl):
        try:
            argv = facade.shlex.split(tmpl, posix=True)
            subs = {
                facade._SRC_TOK: str(src),
                facade._DST_TOK: str(dst),
                facade._EP_TOK: str(ep_info) if ep_info is not None else "",
                facade._META_TOK: str(metadata) if metadata is not None else "",
            }
            resolved = []
            for item in argv:
                val = item
                for tok, rep in subs.items():
                    if tok in val:
                        val = val.replace(tok, rep)
                resolved.append(val)
            if resolved:
                return facade._ensure_nonblocking_ffmpeg_args(resolved)
        except ValueError:
            if not allow_shell_fallback:
                raise

    if not allow_shell_fallback:
        raise ValueError("Custom presets cannot use shell pipeline execution.")

    built = facade._substitute_shell_template(
        sanitize_ffmpeg_template(str(template or "")),
        src,
        dst,
        ep_info=ep_info,
        metadata=metadata,
    )
    return facade._ensure_nonblocking_ffmpeg_shell(built)


def _build_ffmpeg_cmd(template: str, src: str, dst: str) -> str:
    """Safely inject input/output paths into ffmpeg templates without str.format() failures."""
    from bot.workers.encoders.encode import sanitize_ffmpeg_template

    from . import transcode as facade

    return facade._substitute_shell_template(
        sanitize_ffmpeg_template(str(template or "")), src, dst
    )


def _disambiguate_protected_out_path(
    out_path: str,
    *,
    queue_id: Any,
    upload_pipeline: Any = None,
) -> str:
    """Return a non-colliding output path if `out_path` conflicts with another job's
    preserved journal checkpoint or an active Stage 3 upload path.
    """
    from . import transcode as facade

    if not out_path:
        return out_path
    protected: set[str] = set()
    try:
        from bot.utils.journal_utils import get_protected_journal_paths

        other_qids = [k for k in facade.get_queue() if k != queue_id]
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
            norm_real = facade.os.path.normcase(facade.os.path.realpath(path_str))
        except OSError:
            norm_real = ""
        try:
            norm_abs = facade.os.path.normcase(facade.os.path.abspath(str(path_str)))
        except OSError:
            norm_abs = str(path_str)
        return (bool(norm_real) and norm_real in protected) or (norm_abs in protected)

    if not _is_protected(out_path):
        return out_path

    stem, ext = facade.split_ext(out_path)
    short_hash = facade.hashlib.sha1(
        f"{queue_id}:{out_path}".encode("utf-8", errors="ignore")
    ).hexdigest()[:6]
    cand = f"{stem}_{short_hash}{ext}"
    attempt = 0
    while _is_protected(cand) or facade.os.path.exists(cand):
        attempt += 1
        cand = f"{stem}_{short_hash}_{attempt}{ext}"
    facade.LOGS.warning(
        f"[thing] Output path collides with protected checkpoint/active Stage 3 path; "
        f"disambiguating {out_path} -> {cand}"
    )
    return cand


class EncodeMemoryDeferred(RuntimeError):
    """The current cgroup has insufficient headroom to launch an encoder."""


async def _check_software_encode_headroom(cmd):
    from bot.utils.encode_ram_governor import MIB, pressure_sample
    from bot.utils.telemetry import read_container_memory
    from bot.utils.video_filters import _detect_cmd_video_target

    codec, _, _ = _detect_cmd_video_target(cmd)
    if codec not in ("libx264", "libx264rgb", "libx265"):
        return
    sample = pressure_sample(await asyncio.to_thread(read_container_memory))
    floor = (96 if codec == "libx265" else 64) * MIB
    if sample and sample.available < floor and (sample.used >= 90 or sample.non_reclaimable >= 85):
        raise EncodeMemoryDeferred(f"{codec} waiting for {floor // MIB} MiB cgroup headroom")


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
    content_category: str | None = None,
):
    """Run encode stage with stall-retry, HW->SW startup fallback, and OOM retry."""
    from . import transcode as facade

    async def _run_attempt(attempt_cmd, label: str = "Encoder"):
        from bot.utils.encode_ram_governor import runtime_hooks
        from bot.utils.encode_staging import maybe_stage_input_to_shm

        hooks = runtime_hooks.get()
        if (not hooks or hooks.decisions.get("ram_launch_tier") not in ("BOOST", "BALANCED")
                or not isinstance(attempt_cmd, (list, tuple)) or "-i" not in attempt_cmd):
            return await _start_attempt(attempt_cmd, label)
        index = attempt_cmd.index("-i") + 1
        if index >= len(attempt_cmd) or attempt_cmd[index] != dl or not dl:
            return await _start_attempt(attempt_cmd, label)
        minimum = (480 if hooks.decisions["ram_launch_tier"] == "BOOST" else 300) << 20
        minimum = max(minimum, hooks.decisions.get("ram_minimum_bytes", 0))
        async with maybe_stage_input_to_shm(dl, enc_id, minimum=minimum) as staged:
            hooks.decisions["ram_shm_staged"] = staged != dl
            if staged != dl:
                attempt_cmd = list(attempt_cmd)
                attempt_cmd[index] = staged
            hooks.source = staged
            try:
                return await _start_attempt(attempt_cmd, label)
            finally:
                hooks.source = dl

    async def _start_attempt(attempt_cmd, label):
        await _check_software_encode_headroom(attempt_cmd)
        enc_obj = facade.encoder(
            enc_id, sender, msg_t, op, True, duration=input_duration, client=facade.pyro
        )
        enc_obj.content_category = content_category
        entered_wait = False
        await enc_obj.start(attempt_cmd)
        try:
            try:
                await enc_obj.callback(dl, out, msg_t, sender_id, stime=stime)
            except Exception as e:
                facade.LOGS.warning(
                    f"[thing] {label} callback UI error (non-fatal): {e}"
                )
            entered_wait = True
            out_b, err_b = await enc_obj.await_completion()
            return enc_obj, out_b, err_b
        finally:
            if not entered_wait:
                try:
                    grace = (
                        1.2 if getattr(facade._bot, "shutting_down", False) else 10.0
                    )
                    await enc_obj.abort_unawaited(grace_timeout=grace)
                except Exception:
                    pass

    final_cmd = cmd
    encode, stdout, stderr = await _run_attempt(final_cmd, "Encoder")

    if getattr(facade._bot, "shutting_down", False):
        try:
            encode._oom_fallback_used = False
        except Exception:
            pass
        return encode, stdout, stderr, final_cmd, False

    stall_retries = 0
    while (
        getattr(encode, "_stall_action", None) == "retry"
        and stall_retries < 2
        and not getattr(facade._bot, "shutting_down", False)
    ):
        stall_retries += 1
        facade.LOGS.warning(
            f"[thing] Retrying stalled encode attempt {stall_retries}/2 for {dl}"
        )
        await file_io(facade.s_remove, out)
        stall_notice = f"<b>🔁 Retrying Stalled Encode</b> (<code>attempt {stall_retries}/2</code>)…"
        for target_msg in (msg_t, op):
            if target_msg:
                try:
                    await facade.tg_gate.safe_edit_message(
                        target_msg,
                        stall_notice,
                        force=True,
                        max_wait=2.0,
                        raise_on_flood=False,
                        priority=facade.tg_gate.PRIORITY_HIGH,
                        parse_mode="html",
                    )
                except Exception:
                    pass
        encode, stdout, stderr = await _run_attempt(final_cmd, "Stall-retry encoder")

    if getattr(facade._bot, "shutting_down", False):
        try:
            encode._oom_fallback_used = False
        except Exception:
            pass
        return encode, stdout, stderr, final_cmd, False

    if getattr(encode, "_stall_action", None) == "retry" and stall_retries >= 2:
        facade.LOGS.error(
            f"[thing] Stall retry limit reached (2/2) for {dl}; failing current encode."
        )
        cap_notice = "<b>⚠️ Stall Retry Limit Reached (2/2).</b> Failing current encode."
        for target_msg in (msg_t, op):
            if target_msg:
                try:
                    await facade.tg_gate.safe_edit_message(
                        target_msg,
                        cap_notice,
                        force=True,
                        max_wait=2.0,
                        raise_on_flood=False,
                        priority=facade.tg_gate.PRIORITY_HIGH,
                        parse_mode="html",
                    )
                except Exception:
                    pass

    hw_fallback_used = False
    _watchdog_killed = getattr(encode, "_killed_by_watchdog", False) is True or getattr(
        encode, "_stall_action", None
    ) in ("retry", "skip")
    if (
        encode.process
        and encode.process.returncode != 0
        and not encode.is_cancelled
        and not _watchdog_killed
        and not getattr(facade._bot, "shutting_down", False)
        and getattr(
            facade._bot, "hw_sw_fallback", getattr(facade.conf, "HW_SW_FALLBACK", True)
        )
    ):
        stderr_text = (
            encode.get_stderr_text()
            if hasattr(encode, "get_stderr_text")
            else stderr.decode("utf-8", errors="replace")
        )
        if facade.detect_hw_encoder_failure(
            stderr_text, getattr(encode, "_progress_state", None), cmd
        ):
            sw_cmd, codec_pair = facade.rewrite_hw_to_sw_command(cmd)
            if codec_pair is not None:
                hw_c, sw_c = codec_pair
                facade.LOGS.warning(
                    f"[thing] HW encoder ({hw_c}) failed at startup (0 frames); "
                    f"auto-falling back to software ({sw_c})."
                )
                await file_io(facade.s_remove, out)
                notice = (
                    f"⚠️ **HW encoder** `{hw_c}` **failed at startup (0 frames).**\n"
                    f"🔄 **Retrying with software encoder** `{sw_c}`…"
                )
                for target_msg in (msg_t, op):
                    if target_msg:
                        try:
                            await facade.tg_gate.safe_edit_message(
                                target_msg,
                                notice,
                                force=True,
                                max_wait=2.0,
                                raise_on_flood=False,
                                priority=facade.tg_gate.PRIORITY_HIGH,
                            )
                        except Exception:
                            pass

                hw_fallback_used = True
                final_cmd = sw_cmd
                encode, stdout, stderr = await _run_attempt(sw_cmd, "Fallback encoder")

    if getattr(facade._bot, "shutting_down", False):
        try:
            encode._oom_fallback_used = False
        except Exception:
            pass
        return encode, stdout, stderr, final_cmd, hw_fallback_used

    oom_fallback_used = False
    _watchdog_killed = getattr(encode, "_killed_by_watchdog", False) is True or getattr(
        encode, "_stall_action", None
    ) in ("retry", "skip")
    if (
        encode.process
        and encode.process.returncode != 0
        and not encode.is_cancelled
        and not _watchdog_killed
        and not getattr(facade._bot, "shutting_down", False)
    ):
        stderr_text = (
            encode.get_stderr_text()
            if hasattr(encode, "get_stderr_text")
            else stderr.decode("utf-8", errors="replace")
        )
        if facade.detect_oom_failure(encode.process.returncode, stderr_text):
            from bot.utils.encode_ram_governor import runtime_hooks
            from bot.utils.encode_ram_state import record_oom

            record_oom()
            hooks = runtime_hooks.get()
            if hooks:
                hooks.decisions.update(ram_initial_tier=hooks.decisions.get("ram_launch_tier"),
                                       ram_launch_tier="CONSERVATIVE", ram_launch_reason="oom_cooldown",
                                       ram_oom_cooldown_s=600, ram_effective_threads=1,
                                       ram_filter_threads=1, ram_lookahead=None)
            oom_cmd, oom_changed, oom_note = facade.build_low_memory_command(final_cmd)
            if oom_changed:
                facade.LOGS.warning(
                    f"[thing] FFmpeg OOM/SIGKILL detected (rc={encode.process.returncode}); "
                    f"retrying once with low-memory profile ({oom_note})."
                )
                await file_io(facade.s_remove, out)
                oom_notice = (
                    f"<b>⚠️ Out-of-Memory (exit <code>{encode.process.returncode}</code>) detected.</b>\n"
                    f"🔄 <b>Retrying with reduced memory settings</b> (<code>{facade.html_escape(oom_note)}</code>)…"
                )
                for target_msg in (msg_t, op):
                    if target_msg:
                        try:
                            await facade.tg_gate.safe_edit_message(
                                target_msg,
                                oom_notice,
                                force=True,
                                max_wait=2.0,
                                raise_on_flood=False,
                                priority=facade.tg_gate.PRIORITY_HIGH,
                                parse_mode="html",
                            )
                        except Exception:
                            pass
                oom_fallback_used = True
                final_cmd = oom_cmd
                encode, stdout, stderr = await _run_attempt(
                    oom_cmd, "OOM-retry encoder"
                )

            if (
                getattr(facade._bot, "oom_codec_fallback", False)
                and encode.process and encode.process.returncode
                and not encode.is_cancelled and not getattr(facade._bot, "shutting_down", False)
                and getattr(encode, "_killed_by_watchdog", False) is not True
                and getattr(encode, "_stall_action", None) not in ("retry", "skip")
                and facade.detect_oom_failure(encode.process.returncode, encode.get_stderr_text()
                    if hasattr(encode, "get_stderr_text") else stderr.decode(errors="replace"))
            ):
                from bot import pyro_errors
                from bot.workers.encoders.encode import build_oom_hevc_command

                hevc = build_oom_hevc_command(final_cmd)
                if hevc:
                    notice = "SVT-AV1 exhausted memory after capping. Retrying once with 10-bit HEVC (libx265)."
                    facade.LOGS.warning(notice)
                    for target in (msg_t, op):
                        if target:
                            try:
                                await facade.tg_gate.safe_edit_message(target, notice, force=True, max_wait=2)
                            except (OSError, RuntimeError, ValueError, pyro_errors.RPCError) as exc:
                                facade.LOGS.exception("OOM notice failed: %s", exc)
                    await file_io(facade.s_remove, out)
                    final_cmd = hevc
                    oom_fallback_used = True
                    encode, stdout, stderr = await _run_attempt(hevc, "OOM HEVC fallback")
                    encode.oom_codec_changed = True
                    facade.LOGS.info("OOM HEVC fallback rc=%s", encode.process.returncode)

    try:
        encode._oom_fallback_used = oom_fallback_used
    except Exception:
        pass
    return encode, stdout, stderr, final_cmd, hw_fallback_used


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
    from . import transcode as facade

    template = facade.ejob.get_template(param_file)
    if param_file != facade.ffmpeg_file:
        return template, None, None
    preset, command = facade.resolve_job_preset_command(qid)
    if command:
        return command, preset, command
    preset, command, _window = facade.resolve_night_preset_override(
        has_explicit_or_autorule_preset=bool(preset)
    )
    if command:
        return command, preset, command
    from bot.utils.preset_utils import get_preset, load_presets

    from bot.utils.intel_settings import get_runtime_flag

    if workflow_preset := get_runtime_flag("workflow_preset"):
        workflow = get_preset(workflow_preset)
        if workflow and workflow.get("command"):
            return workflow["command"], workflow["name"], workflow["command"]
    active = next((name for name, row in load_presets().items()
                   if row["command"].strip() == str(template).strip()), None)
    return template, active, None


def exact_variant_recipe(qid, job, template, preset, message) -> str | None:
    """Allow the cached path only for a single, deterministic Telegram output."""
    from bot.utils.autorule_utils import evaluate_autorules
    from bot.utils.history_utils import compute_recipe_fingerprint
    from bot.utils.track_utils import get_track_policy
    from bot.utils.watermark_utils import load_watermark_config
    from bot.workers.handlers.settings import snapshot_runtime_settings

    from . import transcode as facade

    if not getattr(facade._bot, "reuse_exact_variant", facade.conf.REUSE_EXACT_VARIANT):
        return None
    media = getattr(message, "video", None) or getattr(message, "document", None)
    uid = getattr(media, "file_unique_id", None)
    meta = dict(facade._bot.queue_meta.get(qid) or {})
    name, _, options = job
    direct = options[3]
    if (
        not isinstance(uid, str)
        or not uid
        or uid != meta.get("file_unique_id")
        or facade.ejob.jobs() != 1
        or bool(options[4][1])
        or tuple(facade.conf.UPLOAD_TARGETS) != ("telegram",)
        or not isinstance(template, str)
        or not template.strip()
        or facade._has_unquoted_shell_syntax(template)
        or facade.file_exists(facade.mux_file)
        or options[4][0]
        or facade.peek_effective_job_map(qid, consume_pending=False)
    ):
        return None
    argv = facade.shlex.split(template)
    if (
        not argv
        or facade.os.path.basename(argv[0]) != "ffmpeg"
        or argv.count("-i") != 1
        or argv.index("-i") + 1 >= len(argv)
        or argv[argv.index("-i") + 1] != "{}"
        or any(
            option in template
            for option in (
                "movie=",
                "subtitles=",
                "drawtext=",
                "-attach",
                "-filter_complex_script",
            )
        )
    ):
        return None
    settings = snapshot_runtime_settings()
    from bot.utils.intel_settings import JOB_PRESENTATION_KEYS, media_output_policy
    from bot.utils.video_intel import enabled

    aux_meta = facade._bot.queue_meta.get(qid) or {}
    if aux_meta.get("map_args") or aux_meta.get("web_subtitle") or any(k in aux_meta for k in JOB_PRESENTATION_KEYS):
        return None
    jmo = getattr(facade._bot, "job_map_overrides", None) or {}
    if jmo and (
        qid in jmo
        or (isinstance(qid, tuple) and len(qid) == 2 and (f"{qid[0]}:{qid[1]}" in jmo or str(qid) in jmo))
    ):
        return None
    if (
        media_output_policy(settings)
        or enabled(settings)
        or settings["auto_quality_check"]
        or settings["auto_visual_diff"]
        or settings.get("auto_compare_sheet")
        or settings.get("quality_guard_enabled")
        or str(settings.get("visual_restore", "off") or "off").strip().lower() != "off"
        or str(settings.get("smart_audio_mode", "off") or "off").strip().lower() != "off"
        or not bool(settings.get("hd_video_cover", True))
        or bool(settings.get("anilist_video_cover"))
        or settings.get("video_cover_mode", "smart_frame") != "smart_frame"
        or settings.get("size_guard_policy", "legacy") != "legacy"
        or any(key in meta for key in ("video_cover_mode", "caption_template", "telegram_caption_above_media", "delivery_chat_id"))
        or any(settings.get(key) for key in (
            "telegram_video_chapters", "telegram_expandable_details",
            "telegram_caption_above_media", "telegram_start_at_chapter",
            "filename_template", "preferred_audio_languages", "preferred_subtitle_languages",
            "preferred_default_subtitle", "size_guard_min_savings_pct", "workflow_delivery_chat",
        ))
    ):
        return None
    if (
        get_track_policy().get("enabled")
        or load_watermark_config().get("enabled")
        or any(
            meta.get(k)
            for k in (
                "ladder",
                "target_size_bytes",
                "retry_crf",
                "norm",
                "hardsub",
                "watermark",
                "autocrop",
                "fchannel",
                "skip",
            )
        )
        or any(
            settings[k]
            for k in (
                "auto_crop",
                "smart_remux",
                "caption_template",
                "auto_sample",
                "auto_preview_clip",
                "auto_sheet",
            )
        )
        or (meta.get("smart_audio") or settings["smart_audio_policy"]) != "off"
        or (meta.get("adaptive_crf") or settings["adaptive_crf_mode"]) != "off"
        or facade.conf.FCHANNEL
    ):
        return None
    context = dict(
        meta,
        filename=name,
        chat_id=meta.get("source_chat_id", qid[0]),
        duration=meta.get("media_seconds"),
    )
    if evaluate_autorules(
        context, stage="enqueue", explicit_fields=meta.get("explicit_fields")
    )["pending_probe_rules"]:
        return None
    from bot import filter_file, release_name, release_name_b, rename_file, thumb

    files = {}
    for path in (filter_file, rename_file, thumb):
        if facade.file_exists(path):
            try:
                with open(path, "rb") as handle:
                    payload = handle.read(1024 * 1024 + 1)
                if len(payload) > 1024 * 1024:
                    return None
                files[path] = facade.hashlib.sha256(payload).hexdigest()
            except OSError:
                return None
    try:
        return compute_recipe_fingerprint(
            {
                "version": 1,
                "template": template,
                "preset": preset,
                "source_name": name,
                "release_names": [release_name, release_name_b, facade.conf.C_LINK],
                "filename_stem": facade.split_ext(direct or name)[0],
                "job_options": options,
                "rename": getattr(facade._bot, "custom_rename", None),
                "assets": files,
                "media_flags": {
                    key: meta.get(key)
                    for key in ("spoiler", "tonemap", "smart_audio", "adaptive_crf")
                },
                "settings": {
                    key: settings[key]
                    for key in (
                        "smart_thumb",
                        "clean_metadata",
                        "clean_filename_enabled",
                        "spoiler_mode",
                        "hdr_mode",
                        "use_caption",
                        "upload_as_video",
                        "larger_output_policy",
                        "bloat_guard",
                        "max_output_ratio",
                        "upload_targets",
                        "auto_split_2gb",
                    )
                },
            }
        )
    except (TypeError, ValueError):
        return None
