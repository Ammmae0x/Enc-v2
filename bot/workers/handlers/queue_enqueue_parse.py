from __future__ import annotations

from typing import Any



def _extract_yt_collection_flags(
    raw_args: str,
) -> tuple[str, int | None, int | None, int | None, str, bool, str | None]:
    """Strip --limit/-limit, --start/-start, --end/-end, --order/-order, and -y from -yt args."""
    import shlex

    try:
        tokens = shlex.split(raw_args)
    except ValueError:
        tokens = raw_args.split()
    kept: list[str] = []
    limit_val: int | None = None
    start_val: int | None = None
    end_val: int | None = None
    order_val = "as-listed"
    skip_preview = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-y", "--yes"):
            skip_preview = True
            i += 1
            continue
        matched = False
        for key, names in (
            ("limit", ("--limit", "-limit")),
            ("start", ("--start", "-start")),
            ("end", ("--end", "-end")),
            ("order", ("--order", "-order")),
        ):
            val = None
            for nm in names:
                if low == nm:
                    if i + 1 >= len(tokens):
                        return raw_args, None, None, None, order_val, skip_preview, f"Missing value for {nm}"
                    val = tokens[i + 1]
                    i += 2
                    matched = True
                    break
                if low.startswith(nm + "="):
                    val = tok.split("=", 1)[1]
                    i += 1
                    matched = True
                    break
            if matched:
                if key == "order":
                    ov = str(val).strip().lower()
                    if ov not in ("as-listed", "newest", "oldest"):
                        return (
                            raw_args,
                            None,
                            None,
                            None,
                            order_val,
                            skip_preview,
                            "Order must be one of: as-listed, newest, oldest",
                        )
                    order_val = ov
                else:
                    raw_val = str(val).strip()
                    if key == "limit" and raw_val.lower() == "all":
                        from bot.utils.ytdlp_utils import MAX_PLAYLIST_ITEMS_LIMIT

                        limit_val = MAX_PLAYLIST_ITEMS_LIMIT
                    elif not raw_val.isdigit():
                        return (
                            raw_args,
                            None,
                            None,
                            None,
                            order_val,
                            skip_preview,
                            f"Invalid integer for --{key}: {val}",
                        )
                    else:
                        num = int(raw_val)
                        if key == "limit":
                            from bot.utils.ytdlp_utils import MAX_PLAYLIST_ITEMS_LIMIT

                            if not 1 <= num <= MAX_PLAYLIST_ITEMS_LIMIT:
                                return (
                                    raw_args,
                                    None,
                                    None,
                                    None,
                                    order_val,
                                    skip_preview,
                                    f"Item limit must be between 1 and {MAX_PLAYLIST_ITEMS_LIMIT} (or 'all')",
                                )
                            limit_val = num
                        elif key == "start":
                            if num < 1:
                                return raw_args, None, None, None, order_val, skip_preview, "Start index must be >= 1"
                            start_val = num
                        elif key == "end":
                            if num < 1:
                                return raw_args, None, None, None, order_val, skip_preview, "End index must be >= 1"
                            end_val = num
                break
        if not matched:
            kept.append(tok)
            i += 1
    if start_val is not None and end_val is not None and end_val < start_val:
        return raw_args, None, None, None, order_val, skip_preview, "End index must be >= start index"
    cleaned = " ".join(shlex.quote(t) for t in kept)
    return cleaned, limit_val, start_val, end_val, order_val, skip_preview, None


def _resolve_priority_flag(flag) -> tuple[int, str | None]:
    from . import queue as facade

    raw = getattr(flag, "pri", None) if flag is not None else None
    if raw is None or str(raw).strip() == "":
        return 1, None
    key = str(raw).strip().lower()
    if key not in facade._PRIORITY_MAP:
        return (
            1,
            f"Unknown priority `{raw}`. Use `-pri high`, `-pri normal`, or `-pri low`.",
        )
    return facade._PRIORITY_MAP[key], None


def _resolve_preset_flag_name(flag) -> tuple[str | None, str | None]:
    raw = getattr(flag, "pre", None) if flag is not None else None
    if not raw:
        return None, None
    from bot.utils.preset_utils import get_preset

    entry = get_preset(raw)
    if not entry:
        return None, f"Unknown preset `{raw}`. Use `/preset` to view saved presets."
    return entry["name"], None


def _resolve_target_size_flag(flag) -> tuple[int | None, str | None, str | None]:
    raw = getattr(flag, "target", None) if flag is not None else None
    if not raw:
        return None, None, None
    from bot.utils.target_size import parse_target_size_spec

    try:
        t_bytes, t_label = parse_target_size_spec(raw)
        return t_bytes, t_label, None
    except ValueError as exc:
        return None, None, f"`{exc}`"


def _resolve_tonemap_flag(flag) -> tuple[str | None, str | None]:
    raw = getattr(flag, "tonemap", None) if flag is not None else None
    if raw is None or str(raw).strip() == "":
        return None, None
    from bot.utils.video_filters import VALID_HDR_MODES

    val = str(raw).strip().lower()
    if val not in VALID_HDR_MODES:
        return (
            None,
            f"Unknown tonemap mode `{raw}`. Use `-tonemap auto|hable|mobius|preserve|off`.",
        )
    return val, None


def _extract_preencode_intel_flags(
    raw_args: str | None,
) -> tuple[str, str | None, str | None, str | None]:
    """Extract per-job `-sa [off|copy|surround]` and `-acrf [on|nudge|skip|off]` flags cleanly.

    Returns `(remaining_args_str, sa_flag_or_None, acrf_flag_or_None, err_msg_or_None)`.
    """
    import shlex as _shlex

    from . import queue as facade

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    sa_val: str | None = None
    acrf_val: str | None = None
    kept: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if low == "-sa" or low.startswith("-sa="):
            from bot.utils.audio_utils import parse_smart_audio_flag

            if "=" in tok:
                val_str = tok.split("=", 1)[1].strip()
                try:
                    sa_val = parse_smart_audio_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                if sa_val is None:
                    return raw, None, None, "`-sa requires off, copy, or surround.`"
                i += 1
                continue
            if (
                nxt is not None
                and not facade.is_url(nxt)
                and not facade.is_magnet(nxt)
                and not nxt.startswith("-")
            ):
                try:
                    sa_val = parse_smart_audio_flag(nxt)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                i += 2
                continue
            return raw, None, None, "`-sa requires off, copy, or surround.`"

        if low == "-acrf" or low.startswith("-acrf="):
            from bot.utils.target_size import parse_adaptive_crf_flag

            if "=" in tok:
                val_str = tok.split("=", 1)[1].strip()
                try:
                    acrf_val = parse_adaptive_crf_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                if acrf_val is None:
                    return raw, None, None, "`-acrf requires on, nudge, skip, or off.`"
                i += 1
                continue
            if nxt is not None and nxt.strip().lower() in facade._ACRF_INLINE_VALUES:
                try:
                    acrf_val = parse_adaptive_crf_flag(nxt)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                i += 2
                continue
            acrf_val = "nudge"
            i += 1
            continue

        kept.append(tok)
        i += 1

    def _quote_for_line_split(tok: str) -> str:
        if not tok:
            return '""'
        if any(ch.isspace() for ch in tok):
            return f'"{tok}"'
        return tok

    remaining = " ".join(_quote_for_line_split(t) for t in kept)
    return remaining, sa_val, acrf_val, None


def _extract_studio_job_flags(
    raw_args: str | None,
) -> tuple[str, Any, str | None, str | None]:
    """Extract optional-value `-norm [mode]` and `-hardsub [idx|lang]` flags cleanly before `get_args()`.

    Returns `(remaining_args_str, norm_value_or_None, hardsub_selector_or_None, err_msg_or_None)`.
    """
    import shlex as _shlex

    from . import queue as facade

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    norm_val: Any = None
    hardsub_val: str | None = None
    kept: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None

        if low == "-norm" or low.startswith("-norm="):
            from bot.utils.audio_utils import parse_norm_flag

            if "=" in tok:
                val_str = tok.split("=", 1)[1].strip()
                try:
                    parsed = parse_norm_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                norm_val = val_str.lower() if parsed else None
                i += 1
                continue
            if nxt is not None and (
                nxt.strip().lower() in facade._NORM_INLINE_VALUES
                or (
                    nxt.strip().startswith("-")
                    and nxt.strip()[1:].rstrip("lufsdbf").replace(".", "", 1).isdigit()
                )
            ):
                val_str = nxt.strip().lower()
                try:
                    parsed = parse_norm_flag(val_str)
                except ValueError as exc:
                    return raw, None, None, f"`{exc}`"
                norm_val = val_str if parsed else None
                i += 2
                continue
            norm_val = True
            i += 1
            continue

        if low == "-hardsub" or low.startswith("-hardsub="):
            if "=" in tok:
                sel = tok.split("=", 1)[1].strip()
                hardsub_val = sel if sel else "auto"
                i += 1
                continue
            if (
                nxt is not None
                and not nxt.startswith("-")
                and not facade.is_url(nxt)
                and not facade.is_magnet(nxt)
            ):
                hardsub_val = nxt.strip()
                i += 2
                continue
            hardsub_val = "auto"
            i += 1
            continue

        kept.append(tok)
        i += 1

    def _quote_for_line_split(tok: str) -> str:
        if not tok:
            return '""'
        if any(ch.isspace() for ch in tok):
            return f'"{tok}"'
        return tok

    remaining = " ".join(_quote_for_line_split(t) for t in kept)
    return remaining, norm_val, hardsub_val, None


def _extract_autosub_flag(raw_args: str | None) -> tuple[str, str | None, str | None]:
    """Extract `--autosub` / `--autosub-hard` (or `--autosub=soft|hard|off`) flags cleanly."""
    import shlex as _shlex

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None
    if "autosub" not in raw.lower():
        return raw, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    mode: str | None = None
    kept: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in ("--autosub-hard", "-autosub-hard"):
            mode = "hard"
        elif low in ("--autosub", "-autosub"):
            mode = "soft"
        elif low.startswith(("--autosub=", "-autosub=")):
            val = tok.split("=", 1)[1].strip().lower()
            if val in ("soft", "hard", "off"):
                mode = val
            else:
                return raw, None, "`Invalid --autosub value (use soft, hard, or off)`"
        else:
            kept.append(tok)

    def _quote_tok(t: str) -> str:
        if not t:
            return '""'
        if any(ch.isspace() for ch in t):
            return f'"{t}"'
        return t

    return " ".join(_quote_tok(t) for t in kept), mode, None


def _extract_explicit_autorule_fields(
    flag: Any,
    *,
    norm: Any = None,
    hardsub: Any = None,
) -> set[str]:
    """Return the set of autorule action fields explicitly specified via CLI flags."""
    explicit: set[str] = set()
    if flag is not None:
        if getattr(flag, "pre", None):
            explicit.add("preset")
        if getattr(flag, "target", None):
            explicit.add("target")
        if getattr(flag, "spoiler", False):
            explicit.add("spoiler")
        raw_pri = getattr(flag, "pri", None)
        if raw_pri is not None and str(raw_pri).strip() != "":
            explicit.add("pri")
        if getattr(flag, "autocrop", False):
            explicit.add("autocrop")
        raw_tm = getattr(flag, "tonemap", None)
        if raw_tm is not None and str(raw_tm).strip() != "":
            explicit.add("tonemap")
        if getattr(flag, "wm", False):
            explicit.add("wm")
    if norm is not None:
        explicit.add("norm")
    if hardsub is not None:
        explicit.add("hardsub")
    return explicit


def _apply_enqueue_autorules(
    *,
    chat_id: Any,
    filename: str,
    size_bytes: int = 0,
    forward_from_chat_id: int | None = None,
    explicit_fields: set[str] | None = None,
    preset_name: str | None = None,
    target_size_bytes: int | None = None,
    target_size_label: str | None = None,
    spoiler_flag: bool | None = None,
    priority_val: int = 1,
    tonemap_flag: str | None = None,
    autocrop_flag: bool | None = None,
) -> tuple[
    str | None,
    int | None,
    str | None,
    bool | None,
    int,
    str | None,
    bool | None,
    dict[str, Any],
]:
    """Evaluate enqueue-time autorules (`chat`/`re`/`size`) without overriding explicit CLI flags."""
    try:
        from bot.utils.autorule_utils import PRIORITY_CANON_TO_INT, evaluate_autorules
        from bot.utils.target_size import parse_target_size_spec

        explicit_set = set(explicit_fields or ())
        ctx = {
            "chat_id": chat_id,
            "forward_from_chat_id": forward_from_chat_id,
            "filename": str(filename or ""),
            "size_bytes": int(size_bytes or 0),
        }
        ev = evaluate_autorules(ctx, stage="enqueue", explicit_fields=explicit_set)
        actions = ev.get("actions") or {}
        if not actions:
            return (
                preset_name,
                target_size_bytes,
                target_size_label,
                spoiler_flag,
                priority_val,
                tonemap_flag,
                autocrop_flag,
                {},
            )

        if "preset" in actions and "preset" not in explicit_set:
            preset_name = str(actions["preset"])
        if "target" in actions and "target" not in explicit_set:
            try:
                t_b, t_lbl = parse_target_size_spec(actions["target"])
                target_size_bytes, target_size_label = int(t_b), str(t_lbl)
            except ValueError:
                pass
        if "spoiler" in actions and "spoiler" not in explicit_set:
            spoiler_flag = bool(actions["spoiler"])
        if "pri" in actions and "pri" not in explicit_set:
            priority_val = PRIORITY_CANON_TO_INT.get(str(actions["pri"]).lower(), 1)
        if "tonemap" in actions and "tonemap" not in explicit_set:
            tonemap_flag = str(actions["tonemap"]).lower()
        if "autocrop" in actions and "autocrop" not in explicit_set:
            autocrop_flag = bool(actions["autocrop"])

        return (
            preset_name,
            target_size_bytes,
            target_size_label,
            spoiler_flag,
            priority_val,
            tonemap_flag,
            autocrop_flag,
            actions,
        )
    except Exception:
        return (
            preset_name,
            target_size_bytes,
            target_size_label,
            spoiler_flag,
            priority_val,
            tonemap_flag,
            autocrop_flag,
            {},
        )
