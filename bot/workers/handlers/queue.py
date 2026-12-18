from collections import OrderedDict
import copy
import hashlib
import os
import re
import secrets
import time
from typing import Any, Optional
import weakref

from bot import asyncio, dl_pause, errors, itertools, pyro, pyro_errors, queue_lock
from bot.config import _bot
from bot.fun.quips import enquip4
from bot.utils.ani_utils import qparse
from bot.utils.batch_utils import batch_preview, clean_batch
from bot.utils.bot_utils import (
    acquire_pause_lease,
    bot_is_paused,
    check_cmds,
    encode_info as einfo,
    get_bqueue,
    get_f,
    get_filename,
    get_preview,
    get_previewer,
    get_queue,
    get_v,
    get_var,
    hbs,
    is_magnet,
    is_url,
    is_video_file,
    release_pause_lease,
    release_pause_lease_now,
    sdict,
    split_text,
    string_escape,
    track_background_task,
    video_mimetype,
)
from bot.utils.callback_protocol import (
    build_confirm_keyboard,
    create_confirmation_token,
    extract_callback_identity,
    safe_callback_answer,
)
from bot.utils.db_utils import save2db
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    edit_message,
    extract_chat_id,
    get_args,
    msg_sleep_delete,
    reply_message,
    try_delete,
    user_is_allowed,
    user_is_owner,
    valid_range,
)
from bot.utils.queue_utils import bump_queue_version, get_queue_msg, q_dup_check, queue_status
from bot.utils.tg_gate import tg_gate
from bot.utils.ui_utils import expandable_quote, html_escape, ui_button
from bot.workers.downloaders.dl_helpers import get_leech_name, get_torrent

# O(1) active queue file_unique_id ledger (uid -> queue_id) & Force Enqueue token store
_active_queue_uids: dict[str, Any] = {}
_DUP_FORCE_TOKENS: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_DUP_FORCE_CAP = 256
_DUP_FORCE_TTL = 1800.0

_PRIORITY_MAP = {
    "high": 2,
    "hi": 2,
    "h": 2,
    "2": 2,
    "normal": 1,
    "norm": 1,
    "med": 1,
    "n": 1,
    "1": 1,
    "low": 0,
    "lo": 0,
    "l": 0,
    "0": 0,
}


def sync_active_queue_uids() -> dict[str, Any]:
    """Rebuild O(1) `_active_queue_uids` from current `_bot.queue` and `_bot.queue_meta`."""
    _active_queue_uids.clear()
    q_map = getattr(_bot, "queue", None) or {}
    meta_map = getattr(_bot, "queue_meta", None) or {}
    for qid in q_map:
        meta = meta_map.get(qid)
        if isinstance(meta, dict):
            uid = str(meta.get("file_unique_id") or "").strip()
            if uid:
                _active_queue_uids[uid] = qid
    return _active_queue_uids


def remove_active_queue_uid(qid: Any, uid: Optional[str] = None) -> None:
    """Remove `qid` (and optional `uid`) from `_active_queue_uids`."""
    if uid:
        u_str = str(uid).strip()
        if _active_queue_uids.get(u_str) == qid:
            _active_queue_uids.pop(u_str, None)
            return
    for k, v in list(_active_queue_uids.items()):
        if v == qid:
            _active_queue_uids.pop(k, None)


def _extract_media_unique_id(message: Any) -> Optional[str]:
    """Return real string `file_unique_id` from Telegram video/document (ignores mock placeholders)."""
    for attr in ("video", "document"):
        media = getattr(message, attr, None)
        if media is None:
            continue
        raw = getattr(media, "file_unique_id", None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _disambiguate_filename(name: str, unique_id: Optional[str], existing_names: set[str]) -> str:
    """Auto-disambiguate colliding generic filenames (`video.mp4` -> `video_a1b2.mp4`) for distinct files."""
    if name not in existing_names:
        return name
    stem, ext = os.path.splitext(str(name or "video.mp4"))
    seed = f"{unique_id or name}:{time.time_ns()}".encode("utf-8", errors="ignore")
    h4 = hashlib.blake2s(seed, digest_size=2).hexdigest()
    cand = f"{stem}_{h4}{ext}"
    counter = 1
    while cand in existing_names:
        cand = f"{stem}_{h4}{counter}{ext}"
        counter += 1
    return cand


def _format_age_short(ts: float) -> str:
    delta = max(0.0, time.time() - float(ts or 0.0))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _register_dup_force_token(
    chat_id: Any, msg_id: Any, args: Any, sender_id: Any, flag: Any = None
) -> str:
    now = time.time()
    for k in list(_DUP_FORCE_TOKENS.keys()):
        if (now - float(_DUP_FORCE_TOKENS[k].get("ts", 0.0))) > _DUP_FORCE_TTL:
            _DUP_FORCE_TOKENS.pop(k, None)
    # Strip multi-video numeric countdown so Force Enqueue only re-queues this single message
    safe_args = None if (args is not None and str(args).strip().isdigit()) else args
    tok = secrets.token_hex(4)
    _DUP_FORCE_TOKENS[tok] = {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "args": safe_args,
        "flag": flag,
        "sender_id": sender_id,
        "ts": now,
    }
    while len(_DUP_FORCE_TOKENS) > _DUP_FORCE_CAP:
        _DUP_FORCE_TOKENS.popitem(last=False)
    return tok


def _resolve_priority_flag(flag) -> tuple[int, Optional[str]]:
    raw = getattr(flag, "pri", None) if flag is not None else None
    if raw is None or str(raw).strip() == "":
        return 1, None
    key = str(raw).strip().lower()
    if key not in _PRIORITY_MAP:
        return 1, f"Unknown priority `{raw}`. Use `-pri high`, `-pri normal`, or `-pri low`."
    return _PRIORITY_MAP[key], None


def _get_item_priority(meta_map: dict, qid: Any) -> int:
    meta = meta_map.get(qid)
    if isinstance(meta, dict):
        try:
            return int(meta.get("priority", 1))
        except (ValueError, TypeError):
            return 1
    return 1


def _get_in_flight_upload_qids() -> frozenset[Any]:
    try:
        from bot.workers.auto.pipeline import upload_pipeline

        return upload_pipeline.in_flight_qids
    except Exception:
        return frozenset()


def _insert_queue_item_with_priority(
    queue: dict,
    qid: Any,
    entry: list,
    priority: int,
    meta_map: dict,
) -> int:
    """Insert `(qid, entry)` into `queue` respecting priority lanes (HIGH=2 > NORMAL=1 > LOW=0)
    without ever displacing index 0 / active Stage 2 or Stage 3 upload jobs."""
    if not queue:
        queue[qid] = entry
        return 0
    if priority <= 0:
        queue[qid] = entry
        return len(queue) - 1

    items = list(queue.items())
    active_id = getattr(einfo, "queue_id", None)
    protected_ids = set(_get_in_flight_upload_qids())
    if active_id is not None:
        protected_ids.add(active_id)
    # Find protected prefix end (at least index 0, plus any active Stage 2 / Stage 3 job)
    start_pending = 1
    if protected_ids:
        for idx, (k, _) in enumerate(items):
            if k in protected_ids:
                start_pending = max(start_pending, idx + 1)

    # Fast path for NORMAL priority when no LOW items exist in pending tail
    if priority == 1:
        has_low = any(_get_item_priority(meta_map, k) < 1 for k, _ in items[start_pending:])
        if not has_low:
            queue[qid] = entry
            return len(queue) - 1

    # Find insertion slot after all pending items with priority >= new item's priority
    insert_at = start_pending
    for idx in range(start_pending, len(items)):
        k = items[idx][0]
        if _get_item_priority(meta_map, k) >= priority:
            insert_at = idx + 1
        else:
            break

    items.insert(insert_at, (qid, entry))
    queue.clear()
    queue.update(items)
    return insert_at


def _resolve_preset_flag_name(flag) -> tuple[Optional[str], Optional[str]]:
    raw = getattr(flag, "pre", None) if flag is not None else None
    if not raw:
        return None, None
    from bot.utils.preset_utils import get_preset

    entry = get_preset(raw)
    if not entry:
        return None, f"Unknown preset `{raw}`. Use `/preset` to view saved presets."
    return entry["name"], None


def _resolve_target_size_flag(flag) -> tuple[Optional[int], Optional[str], Optional[str]]:
    raw = getattr(flag, "target", None) if flag is not None else None
    if not raw:
        return None, None, None
    from bot.utils.target_size import parse_target_size_spec

    try:
        t_bytes, t_label = parse_target_size_spec(raw)
        return t_bytes, t_label, None
    except ValueError as exc:
        return None, None, f"`{exc}`"


def _resolve_tonemap_flag(flag) -> tuple[Optional[str], Optional[str]]:
    raw = getattr(flag, "tonemap", None) if flag is not None else None
    if raw is None or str(raw).strip() == "":
        return None, None
    from bot.utils.video_filters import VALID_HDR_MODES

    val = str(raw).strip().lower()
    if val not in VALID_HDR_MODES:
        return None, f"Unknown tonemap mode `{raw}`. Use `-tonemap auto|hable|mobius|preserve|off`."
    return val, None


_NORM_INLINE_VALUES = frozenset({"auto", "on", "off", "true", "false", "yes", "no", "aac", "opus", "libopus", "stereo", "force"})
_ACRF_INLINE_VALUES = frozenset({"on", "off", "true", "false", "1", "0", "nudge", "skip", "nudge_or_skip", "auto", "both"})


def _extract_preencode_intel_flags(
    raw_args: Optional[str],
) -> tuple[str, Optional[str], Optional[str], Optional[str]]:
    """Extract per-job `-sa [off|copy|surround]` and `-acrf [on|nudge|skip|off]` flags cleanly.

    Returns `(remaining_args_str, sa_flag_or_None, acrf_flag_or_None, err_msg_or_None)`.
    """
    import shlex as _shlex

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    sa_val: Optional[str] = None
    acrf_val: Optional[str] = None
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
            if nxt is not None and not is_url(nxt) and not is_magnet(nxt) and not nxt.startswith("-"):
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
            if nxt is not None and nxt.strip().lower() in _ACRF_INLINE_VALUES:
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


def _extract_studio_job_flags(raw_args: Optional[str]) -> tuple[str, Any, Optional[str], Optional[str]]:
    """Extract optional-value `-norm [mode]` and `-hardsub [idx|lang]` flags cleanly before `get_args()`.

    Returns `(remaining_args_str, norm_value_or_None, hardsub_selector_or_None, err_msg_or_None)`.
    """
    import shlex as _shlex

    raw = str(raw_args or "").strip()
    if not raw:
        return "", None, None, None
    try:
        tokens = _shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    norm_val: Any = None
    hardsub_val: Optional[str] = None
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
                nxt.strip().lower() in _NORM_INLINE_VALUES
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
                and not is_url(nxt)
                and not is_magnet(nxt)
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
    forward_from_chat_id: Optional[int] = None,
    explicit_fields: Optional[set[str]] = None,
    preset_name: Optional[str] = None,
    target_size_bytes: Optional[int] = None,
    target_size_label: Optional[str] = None,
    spoiler_flag: Optional[bool] = None,
    priority_val: int = 1,
    tonemap_flag: Optional[str] = None,
    autocrop_flag: Optional[bool] = None,
) -> tuple[
    Optional[str],
    Optional[int],
    Optional[str],
    Optional[bool],
    int,
    Optional[str],
    Optional[bool],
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


def _attach_queue_meta(
    qid,
    *,
    size_bytes: int = 0,
    media_seconds: float = 0.0,
    preset: Optional[str] = None,
    target_size_bytes: Optional[int] = None,
    target_size_label: Optional[str] = None,
    spoiler: Optional[bool] = None,
    watermark: Optional[bool] = None,
    priority: Optional[int] = None,
    file_unique_id: Optional[str] = None,
    height: int = 0,
    tonemap: Optional[str] = None,
    autocrop: Optional[bool] = None,
    norm: Any = None,
    hardsub: Optional[str] = None,
    smart_audio: Optional[str] = None,
    adaptive_crf: Optional[str] = None,
    fchannel: Optional[int] = None,
    skip: Optional[str] = None,
    autorule_actions: Optional[dict[str, Any]] = None,
    source_chat_id: Optional[int] = None,
    forward_from_chat_id: Optional[int] = None,
    explicit_fields: Optional[set[str] | list[str] | tuple[str, ...]] = None,
    force_dup: Optional[bool] = None,
) -> None:
    if qid is None:
        return
    try:
        meta = dict(_bot.queue_meta.get(qid) or {})
        if media_seconds:
            meta["media_seconds"] = float(media_seconds)
        if size_bytes:
            meta["size_bytes"] = int(size_bytes)
        if preset:
            meta["preset"] = str(preset)
        if target_size_bytes:
            meta["target_size_bytes"] = int(target_size_bytes)
            if target_size_label:
                meta["target_size_label"] = str(target_size_label)
        if spoiler is not None:
            meta["spoiler"] = bool(spoiler)
        if watermark is not None:
            meta["watermark"] = bool(watermark)
        if priority is not None and int(priority) != 1:
            meta["priority"] = int(priority)
        elif priority == 1 and "priority" in meta:
            meta.pop("priority", None)
        if file_unique_id:
            meta["file_unique_id"] = str(file_unique_id)
        if height and int(height) > 0:
            meta["height"] = int(height)
        if tonemap:
            meta["tonemap"] = str(tonemap)
        if autocrop is not None:
            meta["autocrop"] = bool(autocrop)
        if norm:
            meta["norm"] = norm if isinstance(norm, (bool, str)) else True
        if hardsub:
            meta["hardsub"] = str(hardsub).strip()
        if smart_audio is not None:
            meta["smart_audio"] = str(smart_audio).strip().lower()
        if adaptive_crf is not None:
            meta["adaptive_crf"] = str(adaptive_crf).strip().lower()
        if fchannel is not None and not isinstance(fchannel, bool):
            meta["fchannel"] = int(fchannel)
        if skip is not None:
            meta["skip"] = str(skip).strip().lower()
        if isinstance(autorule_actions, dict) and autorule_actions:
            exp_set = {str(x).strip().lower() for x in (explicit_fields or ()) if x}
            if "norm" in autorule_actions and "norm" not in exp_set:
                meta["norm"] = autorule_actions["norm"]
            if "hardsub" in autorule_actions and "hardsub" not in exp_set:
                meta["hardsub"] = autorule_actions["hardsub"]
            if "wm" in autorule_actions and "wm" not in exp_set:
                meta["watermark"] = bool(autorule_actions["wm"])
            if "fchannel" in autorule_actions and "fchannel" not in exp_set:
                meta["fchannel"] = int(autorule_actions["fchannel"])
            if "skip" in autorule_actions and "skip" not in exp_set:
                meta["skip"] = str(autorule_actions["skip"]).strip().lower()
        if source_chat_id is not None and isinstance(source_chat_id, int) and not isinstance(source_chat_id, bool):
            meta["source_chat_id"] = int(source_chat_id)
        if (
            forward_from_chat_id is not None
            and isinstance(forward_from_chat_id, int)
            and not isinstance(forward_from_chat_id, bool)
        ):
            meta["forward_from_chat_id"] = int(forward_from_chat_id)
        if explicit_fields:
            meta["explicit_fields"] = sorted({str(x).strip().lower() for x in explicit_fields if x})
        if force_dup:
            meta["force_dup"] = True
        if meta:
            _bot.queue_meta[qid] = meta
    except Exception:
        pass

str_esc = string_escape
_pencode_queues = weakref.WeakKeyDictionary()
_pencode_workers = weakref.WeakKeyDictionary()


async def _pencode_worker(loop, q: asyncio.Queue):
    try:
        while True:
            msg = await q.get()
            try:
                await pencode(msg)
            except Exception as exc:
                await logger(exc)
            finally:
                q.task_done()
    except asyncio.CancelledError:
        pass
    finally:
        if _pencode_workers.get(loop) is asyncio.current_task():
            _pencode_workers.pop(loop, None)


def enqueue_pencode_message(message) -> None:
    """Enqueue an incoming Pyro media message for ordered background queuing without blocking HandlerTasks."""
    loop = asyncio.get_running_loop()
    q = _pencode_queues.get(loop)
    if q is None:
        q = asyncio.Queue()
        _pencode_queues[loop] = q
    q.put_nowait(message)
    worker = _pencode_workers.get(loop)
    if worker is None or worker.done():
        _pencode_workers[loop] = track_background_task(
            _pencode_worker(loop, q),
            name="pencode_fifo_worker",
        )


async def listqueue(event, args, client, deletable=True):
    """
    List items in queue in paged format
    with 10 items per page.

    Argument:
     -e (to edit configurations for queued items)
     -f <idx> (to promote queued item at index <idx> to run next)
     -p (for parsed queue)
     -dry (preview original → parsed rename output without touching files)
       Not live (Doesn't reflect changes to actual queue)
       for additional help send without additional arguments
    """
    if deletable:
        if not user_is_allowed(event.sender_id):
            return await try_delete(event)
        if event.is_channel and not event.is_group:
            return
    if args:
        or_args = args
        flag, args = get_args(
            ["-e", "store_true"],
            ["-f", "store_true"],
            ["-p", "store_true"],
            ["-dry", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.dry:
            return await queue_dry_run_preview(event, args, client)
        if flag.e:
            if not args:
                return await event.reply(f"`{edit_queue.__doc__}`")
            return await edit_queue(event, or_args, client)
        if flag.f:
            if not args:
                return await event.reply(f"`{promote_queue.__doc__}`")
            return await promote_queue(event, args, client)
        if flag.p:
            if not args:
                return await event.reply(f"`{listqueuep.__doc__}`")
            return await listqueuep(event, or_args, client)
        return await event.reply(f"Unknown args: {args}")
    queue = get_queue()
    empty_queue_msg = "`I'm as free as a bird 🦅`"
    lst_queue_msg = "`Listing queue pls wait…`"
    no_queued_msg = "`Nothing Here, yet! 💖`"
    if not queue:
        await msg_sleep_delete(event, empty_queue_msg)
        return await try_delete(event) if deletable else None
    event2 = await reply_message(event, lst_queue_msg)
    if not event2:
        return
    await queue_status(event2)
    await asyncio.sleep(0.5)
    from bot.utils import queue_utils as _qu

    _qu.PAGE_NO = 1
    _qu.STATUS_START = 1

    for _attempt in range(3):
        try:
            _ev2_cid = getattr(getattr(event2, "chat", None), "id", None) or getattr(event2, "chat_id", None)
            _ev2_mid = getattr(event2, "id", None)
            if (_ev2_cid, _ev2_mid) in getattr(_bot, "queue_manage_msgs", set()):
                break
            _is_duplicate = await q_dup_check(event2)
            if _is_duplicate:
                await event2.delete()
                break
            msg, button = await get_queue_msg()
            if not msg:
                await msg_sleep_delete(event2, no_queued_msg, edit=True)
                break
            await tg_gate.safe_edit_message(
                event2,
                msg,
                buttons=button,
                force=True,
                min_interval=0.0,
                priority=tg_gate.PRIORITY_P2_NORMAL,
                parse_mode="html",
                disable_preview=True,
            )
            await asyncio.sleep(0)
            break
        except errors.rpcerrorlist.MessageNotModifiedError:
            break
        except (errors.FloodWaitError, pyro_errors.FloodWait) as e:
            wait_s = getattr(e, "seconds", None)
            if wait_s is None:
                wait_s = getattr(e, "value", 30)
            wait_s = float(wait_s if wait_s is not None else 30)
            await tg_gate.record_flood_wait(wait_s, method="edit")
            await asyncio.sleep(min(wait_s, 30.0))
            continue
        except Exception as exc:
            await logger(exc)
            break
    if deletable:
        await try_delete(event)
    return


async def listqueuep(event, args, client):
    """
    Send a range of number or number of item in queue to be parsed.\nrange maximum 10.
    if using range first and last number must be within the limits of the number of items on queue and must be less than or equal to 10.
    for instance /queue -p 1-10 to print the parsed list of all queued items indexed 1-10.
    pass 0 as number to get currently encoding.
    """
    if not user_is_allowed(event.sender_id):
        return await try_delete(event)
    async with queue_lock:
        queue_vals = list(get_queue().values())
    empty_queue_msg = "`Nothing In Queue`"
    if not queue_vals:
        await msg_sleep_delete(event, empty_queue_msg, time=3)
        return await try_delete(event)
    if not args:
        return await event.reply(f"`{listqueuep.__doc__}`")
    flag, args = get_args(["-p", "store_true"], to_parse=args, get_unknown=True)
    rply = ""
    try:
        if args.isdigit():
            idx = int(args)
            if idx >= len(queue_vals):
                return await event.reply("`Kindly pass a valid queue number.`")
            file = queue_vals[idx]
            v, f, m, n, au = file[2]
            p_file_name = (
                await qparse(file[0], v, f, n, au[0])
                if not m[1].lower() == "batch."
                else "[Batch]: " + file[0]
            )
            return await event.reply(str(idx) + ". `" + p_file_name + "`")

        if not valid_range(args):
            return await event.reply(
                "Send a range of number or number of item in queue to be parsed.\n**Range:** `1-10` Maximum 10."
            )
        x, y = map(int, args.split("-"))
        if x < 0 or y < x or (y - x) >= 10 or y == x or x >= len(queue_vals) or y >= len(queue_vals):
            return await event.reply(
                "First and last number must be within the limits of the number of items on queue and must be less than or equal to 10."
            )
        footer_note = "\n**Queue based on auto-generated filename if you want the actual queue use the command** /queue"
        max_len = 3900 - len(footer_note)
        for file, i in zip(queue_vals[x : y + 1], itertools.count(start=x)):
            v, f, m, n, au = file[2]
            file_name = (
                await qparse(file[0], v, f, n, au[0])
                if not m[1].lower() == "batch."
                else "[Batch]: " + file[0]
            )
            entry_line = f"{i}. `{file_name}`\n\n"
            if len(rply) + len(entry_line) > max_len:
                rply += "… (truncated)\n"
                break
            rply += entry_line
        if rply:
            rply += footer_note

    except Exception as exc:
        rply = "__An error occurred.__"
        await logger(exc)
    return await event.reply(rply or "`Nothing to display.`")


async def enleech(event, args: str, client, direct=False):
    """
    Adds a link or torrent link to encoding queue:
        Requires a reply to link or the link as argument
        can also add consecutive items to queue by replying
        to the first link and a number of how many links to add to queue
    Accepts the following flags:
        -da Disables anilist for the item
        -f filter (only use if familiar with filter format)
        -rm what_to_remove (keyword to remove from torrent file_name)
        -n new_filename.mp4 (rename the processed file.)
        -tc caption_tag (tag caption type as…)
        -tf file_tag (tag file_as)
        -v number (tag according to version number)
        -pre preset_name (use saved named preset from /preset)
    Both flags override /filter & /v

    :: filter format-
        what_to_remove\\ntag_file_as\\ntag_caption_as
    ::
    """
    chat_id = event.chat_id
    user_id = event.sender_id
    if not (user_is_allowed(user_id) or direct):
        return
    if not _bot.sas:
        return await event.reply(
            "⚠️ **Direct link and torrent processing is currently disabled on this backend.**\n"
            "Please upload or forward media files directly."
        )
    anilist = True
    cust_fil = cust_v = str()
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    tonemap_flag = None
    autocrop_flag = None
    norm_flag = None
    hardsub_flag = None
    sa_flag = None
    acrf_flag = None
    spoiler_flag = None
    wm_flag = None
    priority_val = 1
    explicit_ar_fields: set[str] = set()
    mode = "None"
    o_args = None
    queue = get_queue()
    topic_id = None
    invalid_msg = "`Invalid torrent/direct link`"
    no_uri_msg = (
        "`uhm you need to reply to or send command alongside a uri/direct link`"
    )
    no_dl_spt_msg = "`File to download is…\neither not a video\nor is a batch torrent which is currently not supported.`"
    if args:
        o_args = args
        args, norm_flag, hardsub_flag, studio_err = _extract_studio_job_flags(args)
        if studio_err:
            return await event.reply(studio_err)
        args, sa_flag, acrf_flag, intel_err = _extract_preencode_intel_flags(args)
        if intel_err:
            return await event.reply(intel_err)
        flag, args = get_args(
            "-f",
            "-rm",
            "-n",
            "-tc",
            "-tf",
            "-v",
            "-pre",
            "-target",
            "-pri",
            "-tonemap",
            ["-da", "store_false"],
            ["-autocrop", "store_true"],
            ["-spoiler", "store_true"],
            ["-wm", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += str().join(
                f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
            )
        else:
            cust_fil = str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        force_name = flag.n
        preset_name, pre_err = _resolve_preset_flag_name(flag)
        if pre_err:
            return await event.reply(pre_err)
        target_size_bytes, target_size_label, t_err = _resolve_target_size_flag(flag)
        if t_err:
            return await event.reply(t_err)
        priority_val, pri_err = _resolve_priority_flag(flag)
        if pri_err:
            return await event.reply(pri_err)
        tonemap_flag, tm_err = _resolve_tonemap_flag(flag)
        if tm_err:
            return await event.reply(tm_err)
        if getattr(flag, "autocrop", False):
            autocrop_flag = True
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
        explicit_ar_fields = _extract_explicit_autorule_fields(
            flag, norm=norm_flag, hardsub=hardsub_flag
        )
    if getattr(event.reply_to, "forum_topic", None):
        topic_id = (
            top if (top := event.reply_to.reply_to_top_id) else event.reply_to_msg_id
        )
    pause_token = None
    try:
        if event.is_reply and not direct and topic_id != event.reply_to_msg_id:
            rep_event = await event.get_reply_message()
            if rep_event.file:
                await event.reply("**Warning:** `Use /add for files instead.`")
                return await addqueue(event, o_args, client)
            if args:
                if not args.isdigit():
                    return await event.reply(
                        f"**Yeah No.**\n`Error: expected a number but received '{args}'.`"
                    )
                args = int(args)
                msg = None
                for _none, _id in zip(
                    range(args), itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            f"Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    if not (is_url(uri) or is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    file = await get_leech_name(uri)
                    if file.error:
                        await event2.reply(f"`{file.error}`")
                        await asyncio.sleep(10)
                        continue
                    if not is_video_file(file.name):
                        await event2.reply(no_dl_spt_msg)
                        await asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with queue_lock:
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                        if not already_in_queue:
                            if pause_token is None:
                                pause_token = acquire_pause_lease(dl_pause)
                            _l_qid = (chat_id, event2.id)
                            _l_entry = [
                                file.name,
                                (user_id, None),
                                (
                                    cust_v or get_v(),
                                    cust_fil or get_f(),
                                    ("aria2", mode),
                                    force_name,
                                    (anilist, uri),
                                ),
                            ]
                            _l_sz = int(getattr(file, "size", 0) or 0)
                            (
                                _eff_pre,
                                _eff_tb,
                                _eff_tl,
                                _eff_sp,
                                _eff_pri,
                                _eff_tm,
                                _eff_ac,
                                _ar_actions,
                            ) = _apply_enqueue_autorules(
                                chat_id=chat_id,
                                filename=file.name,
                                size_bytes=_l_sz,
                                explicit_fields=explicit_ar_fields,
                                preset_name=preset_name,
                                target_size_bytes=target_size_bytes,
                                target_size_label=target_size_label,
                                spoiler_flag=spoiler_flag,
                                priority_val=priority_val,
                                tonemap_flag=tonemap_flag,
                                autocrop_flag=autocrop_flag,
                            )
                            _attach_queue_meta(
                                _l_qid,
                                size_bytes=_l_sz,
                                preset=_eff_pre,
                                target_size_bytes=_eff_tb,
                                target_size_label=_eff_tl,
                                spoiler=_eff_sp,
                                watermark=wm_flag,
                                priority=_eff_pri,
                                tonemap=_eff_tm,
                                autocrop=_eff_ac,
                                norm=norm_flag,
                                hardsub=hardsub_flag,
                                smart_audio=sa_flag,
                                adaptive_crf=acrf_flag,
                                autorule_actions=_ar_actions,
                                source_chat_id=chat_id,
                                explicit_fields=explicit_ar_fields,
                            )
                            l_pos = _insert_queue_item_with_priority(
                                queue, _l_qid, _l_entry, _eff_pri, _bot.queue_meta
                            )
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await asyncio.sleep(5)
                        continue
                    await save2db()

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{l_pos}`\n`Please Wait , Encode will start soon`",
                    )
                    await asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    track_background_task(
                        listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await event.reply(no_uri_msg)
        if not (is_url(uri) or is_magnet(uri)):
            return await event.reply(invalid_msg)
        file = await get_leech_name(uri)
        if file.error:
            return await event.reply(f"`{file.error}`")
        if not is_video_file(file.name):
            return await event.reply(no_dl_spt_msg)
        already_in_queue = False
        async with queue_lock:
            for item in queue.values():
                if file.name in item:
                    already_in_queue = True
                    break
            if not already_in_queue:
                _l_qid = (chat_id, event.id)
                _l_entry = [
                    file.name,
                    (user_id, None),
                    (
                        cust_v or get_v(),
                        cust_fil or get_f(),
                        ("aria2", mode),
                        force_name,
                        (anilist, uri),
                    ),
                ]
                _l_sz = int(getattr(file, "size", 0) or 0)
                (
                    _eff_pre,
                    _eff_tb,
                    _eff_tl,
                    _eff_sp,
                    _eff_pri,
                    _eff_tm,
                    _eff_ac,
                    _ar_actions,
                ) = _apply_enqueue_autorules(
                    chat_id=chat_id,
                    filename=file.name,
                    size_bytes=_l_sz,
                    explicit_fields=explicit_ar_fields,
                    preset_name=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler_flag=spoiler_flag,
                    priority_val=priority_val,
                    tonemap_flag=tonemap_flag,
                    autocrop_flag=autocrop_flag,
                )
                _attach_queue_meta(
                    _l_qid,
                    size_bytes=_l_sz,
                    preset=_eff_pre,
                    target_size_bytes=_eff_tb,
                    target_size_label=_eff_tl,
                    spoiler=_eff_sp,
                    watermark=wm_flag,
                    priority=_eff_pri,
                    tonemap=_eff_tm,
                    autocrop=_eff_ac,
                    norm=norm_flag,
                    hardsub=hardsub_flag,
                    smart_audio=sa_flag,
                    adaptive_crf=acrf_flag,
                    autorule_actions=_ar_actions,
                    source_chat_id=chat_id,
                    explicit_fields=explicit_ar_fields,
                )
                l_pos = _insert_queue_item_with_priority(
                    queue, _l_qid, _l_entry, _eff_pri, _bot.queue_meta
                )
        if already_in_queue:
            return await event.reply(
                "**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**"
            )
        await save2db()
        if len(queue) > 1 or bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{l_pos}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                track_background_task(
                    listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await logger(e)
        release_pause_lease_now(pause_token)
        return await event.reply(f"An error Occurred:\n - {e}")
    finally:
        release_pause_lease_now(pause_token)


async def enleech2(event, args: str, client, direct=False):
    """
    Adds a torrent link to encoding queue using qbittorrent:
        Requires a reply to link or the link as argument
        can also add consecutive items to queue by replying
        to the first link and a number of how many links to add to queue
        (doesn't work if -b is specified)
    Accepts the following flags:
        -b (To force encode batch)
        -d set name for batch or selected file in batch (useful to avoid duplication)
        -da Disables anilist for the item
        -y (in conjunction with -b) add all batch to queue without preview
        -f filter (only use if familiar with filter format)
        -rm what_to_remove (keyword to remove from torrent file_name)
        -n new_filename.mp4 (rename the processed file.)
        -s (select a file for encoding __ through indexing)
        -tc caption_tag (tag caption type as…)
        -tf file_tag (tag file_as)
        -v number (tag according to version number)
        -pre preset_name (use saved named preset from /preset)
    Both flags override /filter & /v

    :: filter format-
        what_to_remove\\ntag_file_as\\ntag_caption_as
    ::
    """
    chat_id = event.chat_id
    user_id = event.sender_id
    if not (user_is_allowed(user_id) or direct):
        return
    if not _bot.sqs:
        return await event.reply(
            "⚠️ **Torrent processing (qBittorrent) is currently disabled on this backend.**\n"
            "Please upload or forward media files directly."
        )
    anilist = True
    cust_fil = cust_v = flag = str()
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    tonemap_flag = None
    autocrop_flag = None
    norm_flag = None
    hardsub_flag = None
    sa_flag = None
    acrf_flag = None
    spoiler_flag = None
    wm_flag = None
    priority_val = 1
    explicit_ar_fields: set[str] = set()
    queue = get_queue()
    invalid_msg = "`Invalid torrent/direct link`"
    mode = "None"
    no_uri_msg = (
        "`uhm you need to reply to or send command alongside a uri/direct link`"
    )
    no_bt_spt_msg = "`Torrent is a batch torrent.\nTo add to queue use -b`"
    no_fl_spt_msg = "`File is not a video.`"
    or_event = event
    topic_id = None
    if args:
        args, norm_flag, hardsub_flag, studio_err = _extract_studio_job_flags(args)
        if studio_err:
            return await event.reply(studio_err)
        args, sa_flag, acrf_flag, intel_err = _extract_preencode_intel_flags(args)
        if intel_err:
            return await event.reply(intel_err)
        flag, args = get_args(
            "-d",
            "-f",
            "-rm",
            "-n",
            "-s",
            "-tc",
            "-tf",
            "-v",
            "-pre",
            "-target",
            "-pri",
            "-tonemap",
            ["-b", "store_true"],
            ["-da", "store_false"],
            ["-y", "store_true"],
            ["-autocrop", "store_true"],
            ["-spoiler", "store_true"],
            ["-wm", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += str().join(
                f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
            )
        else:
            cust_fil = str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        force_name = flag.n
        preset_name, pre_err = _resolve_preset_flag_name(flag)
        if pre_err:
            return await event.reply(pre_err)
        target_size_bytes, target_size_label, t_err = _resolve_target_size_flag(flag)
        if t_err:
            return await event.reply(t_err)
        priority_val, pri_err = _resolve_priority_flag(flag)
        if pri_err:
            return await event.reply(pri_err)
        tonemap_flag, tm_err = _resolve_tonemap_flag(flag)
        if tm_err:
            return await event.reply(tm_err)
        if getattr(flag, "autocrop", False):
            autocrop_flag = True
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
        explicit_ar_fields = _extract_explicit_autorule_fields(
            flag, norm=norm_flag, hardsub=hardsub_flag
        )
        if flag.s and not flag.s.isdigit():
            return await event.reply("`Value for '-s' arg has to be digit.`")
    if getattr(event.reply_to, "forum_topic", None):
        topic_id = (
            top if (top := event.reply_to.reply_to_top_id) else event.reply_to_msg_id
        )
    pause_token = None
    try:
        if event.is_reply and not direct and topic_id != event.reply_to_msg_id:
            rep_event = await event.get_reply_message()
            if rep_event.file:
                return await event.reply("**Error:** `Use /add for files instead.`")
            if args:
                if not args.isdigit():
                    return await event.reply(
                        f"**Yeah No.**\n`Error: expected a number but received '{args}'.`"
                    )
                if flag.b and not flag.y:
                    await event.reply(
                        "Warning: '-b' flag ignored!\nAdd -y to bypass this warning."
                    )
                if flag.s and not flag.y:
                    await event.reply(
                        "Warning: '-s' flag ignored!\nAdd -y to bypass this warning."
                    )
                args = int(args)
                msg = None
                for _none, _id in zip(
                    range(args), itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            f"Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    if not (is_url(uri) or is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await release_pause_lease(pause_token, delay=5)
                    file = await get_torrent(uri)
                    if file.error:
                        await event2.reply(file.error)
                        await asyncio.sleep(10)
                        continue
                    item_mode = "None"
                    item_force_name = force_name
                    if (flag.b and flag.y) and file.count > 1:
                        file.name = flag.d or file.name
                        item_mode = "Batch."
                        item_force_name = None
                    elif (flag.s and flag.y) and file.count > 1:
                        if (ind := int(flag.s)) > (file.count - 1):
                            await event2.reply(
                                f"'-s': `{flag.s} is more than last file_id :- {file.count - 1}\n"
                                f"Total files in folder :- {file.count}`"
                            )
                            await asyncio.sleep(5)
                            continue
                        if not is_video_file(file.file_list[ind]):
                            await event2.reply("'-s': " + no_fl_spt_msg)
                            await asyncio.sleep(5)
                            continue
                        item_mode = f"Select. {flag.s}"
                        file.name = flag.d or (file.file_list[ind].split("/"))[-1]
                    elif file.count > 1:
                        await event2.reply(no_bt_spt_msg)
                        await asyncio.sleep(3)
                        continue
                    elif not is_video_file(file.name):
                        await event2.reply(no_fl_spt_msg)
                        await asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with queue_lock:
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await asyncio.sleep(5)
                        continue
                    if file.count > 1 and (flag.b and flag.y):
                        result = await batch_preview(
                            event2,
                            file,
                            chat_id,
                            event2.id,
                            cust_v or get_v(),
                            cust_fil or get_f(),
                            user=user_id,
                            select_all=flag.y,
                        )
                        if not result:
                            await event2.reply(
                                "'-b': `Not added to queue due to unknown error!`"
                            )
                            await asyncio.sleep(5)
                            continue
                    async with queue_lock:
                        if pause_token is None:
                            pause_token = acquire_pause_lease(dl_pause)
                        _ql_qid = (chat_id, event2.id)
                        _ql_entry = [
                            file.name,
                            (user_id, None),
                            (
                                cust_v or get_v(),
                                cust_fil or get_f(),
                                ("qbit", item_mode),
                                item_force_name,
                                (anilist, uri),
                            ),
                        ]
                        (
                            _eff_pre,
                            _eff_tb,
                            _eff_tl,
                            _eff_sp,
                            _eff_pri,
                            _eff_tm,
                            _eff_ac,
                            _ar_actions,
                        ) = _apply_enqueue_autorules(
                            chat_id=chat_id,
                            filename=file.name,
                            size_bytes=int(getattr(file, "size", 0) or 0),
                            explicit_fields=explicit_ar_fields,
                            preset_name=preset_name,
                            target_size_bytes=target_size_bytes,
                            target_size_label=target_size_label,
                            spoiler_flag=spoiler_flag,
                            priority_val=priority_val,
                            tonemap_flag=tonemap_flag,
                            autocrop_flag=autocrop_flag,
                        )
                        _attach_queue_meta(
                            _ql_qid,
                            preset=_eff_pre,
                            target_size_bytes=_eff_tb,
                            target_size_label=_eff_tl,
                            spoiler=_eff_sp,
                            watermark=wm_flag,
                            priority=_eff_pri,
                            tonemap=_eff_tm,
                            autocrop=_eff_ac,
                            norm=norm_flag,
                            hardsub=hardsub_flag,
                            smart_audio=sa_flag,
                            adaptive_crf=acrf_flag,
                            autorule_actions=_ar_actions,
                            source_chat_id=chat_id,
                            explicit_fields=explicit_ar_fields,
                        )
                        ql_pos = _insert_queue_item_with_priority(
                            queue, _ql_qid, _ql_entry, _eff_pri, _bot.queue_meta
                        )
                    await save2db()

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{ql_pos}`\n`Please Wait , Encode will start soon`",
                    )
                    await asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    track_background_task(
                        listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await event.reply(no_uri_msg)
        if not (is_url(uri) or is_magnet(uri)):
            return await event.reply(invalid_msg)
        file = await get_torrent(uri)
        if file.error:
            return await event.reply(f"`{file.error}`")
        if flag and flag.b and file.count > 1:
            file.name = flag.d or file.name
            mode = "Batch."
            force_name = None
        elif flag and flag.s and file.count > 1:
            if (ind := int(flag.s)) > (file.count - 1):
                return await event.reply(
                    f"'-s': `{flag.s} is more than last file_id :- {file.count - 1}\n"
                    f"Total files in folder :- {file.count}`"
                )
            if not is_video_file(file.file_list[ind]):
                return await event.reply("'-s': " + no_fl_spt_msg)
            mode = f"Select. {flag.s}"
            file.name = flag.d or (file.file_list[ind].split("/"))[-1]
        elif file.count > 1:
            return await event.reply(no_bt_spt_msg)
        elif not is_video_file(file.name):
            return await event.reply(no_fl_spt_msg)
        already_in_queue = False
        async with queue_lock:
            for item in queue.values():
                if file.name in item:
                    already_in_queue = True
                    break
        if already_in_queue:
            return await event.reply(
                "**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**"
            )
        if file.count > 1 and (flag and flag.b):
            result = await batch_preview(
                event,
                file,
                chat_id,
                event.id,
                cust_v or get_v(),
                cust_fil or get_f(),
                user=user_id,
                select_all=flag.y,
            )
            if not result:
                return await or_event.delete()
        async with queue_lock:
            _ql_qid = (chat_id, event.id)
            _ql_entry = [
                file.name,
                (user_id, None),
                (
                    cust_v or get_v(),
                    cust_fil or get_f(),
                    ("qbit", mode),
                    force_name,
                    (anilist, uri),
                ),
            ]
            (
                _eff_pre,
                _eff_tb,
                _eff_tl,
                _eff_sp,
                _eff_pri,
                _eff_tm,
                _eff_ac,
                _ar_actions,
            ) = _apply_enqueue_autorules(
                chat_id=chat_id,
                filename=file.name,
                size_bytes=int(getattr(file, "size", 0) or 0),
                explicit_fields=explicit_ar_fields,
                preset_name=preset_name,
                target_size_bytes=target_size_bytes,
                target_size_label=target_size_label,
                spoiler_flag=spoiler_flag,
                priority_val=priority_val,
                tonemap_flag=tonemap_flag,
                autocrop_flag=autocrop_flag,
            )
            _attach_queue_meta(
                _ql_qid,
                preset=_eff_pre,
                target_size_bytes=_eff_tb,
                target_size_label=_eff_tl,
                spoiler=_eff_sp,
                watermark=wm_flag,
                priority=_eff_pri,
                tonemap=_eff_tm,
                autocrop=_eff_ac,
                norm=norm_flag,
                hardsub=hardsub_flag,
                smart_audio=sa_flag,
                adaptive_crf=acrf_flag,
                autorule_actions=_ar_actions,
                source_chat_id=chat_id,
                explicit_fields=explicit_ar_fields,
            )
            ql_pos = _insert_queue_item_with_priority(
                queue, _ql_qid, _ql_entry, _eff_pri, _bot.queue_meta
            )
        await save2db()
        if len(queue) > 1 or bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{ql_pos}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                track_background_task(
                    listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await logger(e)
        release_pause_lease_now(pause_token)
        return await event.reply(f"An error Occurred.\n - {e}")
    finally:
        release_pause_lease_now(pause_token)


async def enselect(event, args, client):
    """
    Select files in batch to encode or skip;
    flags:
        --all "enable" or "disable"
            select or deselect all files in a batch respectively.
        -e with a list of file_ids to encode
        -d with a list of file_ids to skip
    file_ids:- numbers next to the files in batch preview
    list:- numbers separated by spaces (must be in quotes)
    *Requires a batch preview to be active.
    */batch
    """
    user = event.sender_id
    if not (user_is_owner(user) or user == get_previewer()):
        return await try_delete(event)
    preview_list = get_preview(list=True)
    preview_queue = get_preview()
    if not preview_list:
        return await event.reply("`Nothing to Select.`")
    try:
        flag, args = get_args("-e", "-d", "--all", to_parse=args, get_unknown=True)
        if not (flag.d or flag.e or flag.all):
            return await event.reply(f"`{enselect.__doc__}`")
        err = str()
        msg = str()
        sall = None
        if flag.all:
            if flag.all.casefold() == "disable":
                msg = "`Unselected all files.`"
                sall = 0
            elif flag.all.casefold() == "enable":
                msg = "`Selected all files`"
                sall = 1
            else:
                return await event.reply(f"`Invalid argument '{flag.all}' for --all.`")
            for i in list(preview_queue.keys()):
                v = preview_queue.get(i)
                if v != 3:
                    preview_queue.update({i: sall})
            reply = await event.reply(msg)
            await asyncio.sleep(10)
            await reply.delete()
            return await try_delete(event)
        if flag.e:
            if valid_range(flag.e):
                _start, _end = map(int, flag.e.split("-"))
                enable_list = [str(x) for x in range(_start, (_end + 1))]
            else:
                enable_list = flag.e.split() if "," not in flag.e else flag.e.split(",")
            msg += "**Will Encode:**\n"
            for i in enable_list:
                i = int(i) if i.isdigit() else i
                v = preview_queue.get(i, False)
                if v is False:
                    err += f"'{i}' - doesn't exist/not a valid index number.\n\n"
                elif v == 3:
                    err += (
                        f"{i} - `{preview_list[i].split('/')[-1]}` is not a video.\n"
                        "   State cannot be changed for non videos.\n\n"
                    )
                else:
                    preview_queue.update({i: 1})
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{sdict.get(v)}'"
                    msg += "\n\n"
            msg += "\n"
        if flag.d:
            if valid_range(flag.d):
                _start, _end = map(int, flag.d.split("-"))
                disable_list = [str(x) for x in range(_start, (_end + 1))]
            else:
                disable_list = (
                    flag.d.split() if "," not in flag.d else flag.d.split(",")
                )
            msg += "**Will Skip:-**\n"
            for i in disable_list:
                i = int(i) if i.isdigit() else i
                v = preview_queue.get(i, False)
                if v is False:
                    err += f"'{i}' - doesn't exist/not a valid index number.\n\n"
                elif v == 3:
                    err += (
                        f"{i} - `{preview_list[i].split('/')[-1]}` is not a video.\n"
                        "   State cannot be changed for non videos.\n\n"
                    )
                else:
                    preview_queue.update({i: 0})
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{sdict.get(v)}'"
                    msg += "\n\n"
        if err:
            msg += "\n**Errors:**\n"
            msg += err

        replies = []
        for msg_ in await split_text(msg):
            reply = await event.reply(msg_)
            replies.append(reply)
        await asyncio.sleep(10)
        for reply in replies:
            await try_delete(reply)
        await try_delete(event)
    except Exception as exc:
        await logger(exc)


async def pencode(message, args=None, sender_id=None, flag=None, *, force_dup: bool = False):
    try:
        if not (message.from_user or sender_id):
            await msg_sleep_delete(message, f"`{enquip4()}`", time=20)
            return False
        chat_id = extract_chat_id(message)
        if not chat_id:
            return False
        sender_id = sender_id or message.from_user.id
        if sender_id != chat_id and not get_var("groupenc"):
            await msg_sleep_delete(
                message,
                "**Pm me with files to encode instead\nOR\nSend** `/groupenc on` **to turn on group encoding!**\n__This message will self destruct in 10 seconds__",
            )
            return False
        if not (user_is_allowed(chat_id) or user_is_allowed(sender_id)):
            await message.delete()
            return False
        if message.document:
            if message.document.mime_type not in video_mimetype:
                return False
        xxx = None
        if get_queue() or bot_is_paused():
            xxx = await tg_gate.send_status_message(chat_id, message, "`Adding To Queue`", max_wait=2.0)
        raw_name = get_filename(message)
        name = raw_name
        file_uid = _extract_media_unique_id(message)
        is_duplicate = False
        dup_card_html = None
        dup_card_html = None
        dup_buttons = None
        queue_pos = -1
        priority_val = 1
        qid = (chat_id, message.id)
        anilist = True
        cust_fil = cust_v = str()
        force_name = None
        preset_name = None
        target_size_bytes = None
        target_size_label = None
        spoiler_flag = None
        wm_flag = None
        tonemap_flag = None
        autocrop_flag = None
        norm_flag = None
        hardsub_flag = None
        sa_flag = None
        acrf_flag = None
        uri = None
        if args:
            if not flag:
                args, norm_flag, hardsub_flag, studio_err = _extract_studio_job_flags(args)
                if studio_err:
                    if xxx:
                        await edit_message(xxx, studio_err, force=True, min_interval=0.0)
                    else:
                        await reply_message(message, studio_err, quote=True)
                    return False
                args, sa_flag, acrf_flag, intel_err = _extract_preencode_intel_flags(args)
                if intel_err:
                    if xxx:
                        await edit_message(xxx, intel_err, force=True, min_interval=0.0)
                    else:
                        await reply_message(message, intel_err, quote=True)
                    return False
                flag, args = get_args(
                    ["-da", "store_false"],
                    "-f",
                    "-rm",
                    "-n",
                    "-tc",
                    "-tf",
                    "-v",
                    "-pre",
                    "-target",
                    "-pri",
                    "-tonemap",
                    ["-autocrop", "store_true"],
                    ["-spoiler", "store_true"],
                    ["-wm", "store_true"],
                    to_parse=args,
                    get_unknown=True,
                )
                try:
                    setattr(flag, "_norm_flag", norm_flag)
                    setattr(flag, "_hardsub_flag", hardsub_flag)
                    setattr(flag, "_sa_flag", sa_flag)
                    setattr(flag, "_acrf_flag", acrf_flag)
                except Exception:
                    pass
            else:
                norm_flag = getattr(flag, "_norm_flag", None)
                hardsub_flag = getattr(flag, "_hardsub_flag", None)
                sa_flag = getattr(flag, "_sa_flag", None)
                acrf_flag = getattr(flag, "_acrf_flag", None)
            if flag.rm or flag.tc or flag.tf:
                cust_fil = flag.rm or "disabled__"
                cust_fil += str().join(
                    f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
                )
            else:
                cust_fil = str_esc(flag.f)
            anilist = flag.da
            cust_v = flag.v
            force_name = flag.n
            preset_name, pre_err = _resolve_preset_flag_name(flag)
            if pre_err:
                if xxx:
                    await edit_message(xxx, pre_err, force=True, min_interval=0.0)
                else:
                    await reply_message(message, pre_err, quote=True)
                return False
            target_size_bytes, target_size_label, t_err = _resolve_target_size_flag(flag)
            if t_err:
                if xxx:
                    await edit_message(xxx, t_err, force=True, min_interval=0.0)
                else:
                    await reply_message(message, t_err, quote=True)
                return False
            priority_val, pri_err = _resolve_priority_flag(flag)
            if pri_err:
                if xxx:
                    await edit_message(xxx, pri_err, force=True, min_interval=0.0)
                else:
                    await reply_message(message, pri_err, quote=True)
                return False
            tonemap_flag, tm_err = _resolve_tonemap_flag(flag)
            if tm_err:
                if xxx:
                    await edit_message(xxx, tm_err, force=True, min_interval=0.0)
                else:
                    await reply_message(message, tm_err, quote=True)
                return False
            if getattr(flag, "autocrop", False):
                autocrop_flag = True
            if getattr(flag, "spoiler", False):
                spoiler_flag = True
            if getattr(flag, "wm", False):
                wm_flag = True

        async with queue_lock:
            queue = get_queue()
            meta_map = getattr(_bot, "queue_meta", None)
            if not isinstance(meta_map, dict):
                meta_map = {}
                _bot.queue_meta = meta_map

            if _bot.quarantine and not force_dup:
                from bot.utils.quarantine_utils import key as quarantine_key
                token = quarantine_key(qid)
                if _bot.quarantine.get(token, {}).get("held"):
                    is_duplicate = True
                    dup_card_html = f"Job quarantined. Owner can use <code>/failed replay {token}</code>."

            # Keep O(1) active file_unique_id index in sync if queue was restored externally
            if file_uid and not _active_queue_uids and queue:
                sync_active_queue_uids()

            existing_names = {
                str(item[0]) for item in queue.values() if isinstance(item, (list, tuple)) and item
            }

            scope = (
                _bot.queue_dedup_scope
                if getattr(_bot, "queue_dedup_enabled", False)
                else "both"
            )
            if (
                scope == "history_only"
                and qid in queue
                and not force_dup
                and not is_duplicate
            ):
                is_duplicate = True
                tok = _register_dup_force_token(
                    chat_id, message.id, args, sender_id, flag=flag
                )
                dup_card_html = "This message is already queued."
                dup_buttons = [
                    [ui_button("Force Enqueue", data=f"dupf_{tok}", style="primary")]
                ]
            if not force_dup and not is_duplicate:
                if file_uid:
                    existing_qid = (
                        _active_queue_uids.get(file_uid)
                        if scope != "history_only"
                        else None
                    )
                    if existing_qid is not None and existing_qid not in queue:
                        _active_queue_uids.pop(file_uid, None)
                        existing_qid = None
                    if existing_qid is not None:
                        q_keys = list(queue.keys())
                        dup_pos = q_keys.index(existing_qid)
                        is_duplicate = True
                        tok = _register_dup_force_token(chat_id, message.id, args, sender_id, flag=flag)
                        dup_card_html = (
                            f"<b>♻️ Already Queued</b>\n"
                            f"<code>{html_escape(raw_name)}</code>\n"
                            f"• Already in queue at position <b>#{dup_pos}</b>."
                        )
                        dup_buttons = [[ui_button("➕ Force Enqueue", data=f"dupf_{tok}", style="primary")]]
                    else:
                        from bot.utils.history_utils import lookup_seen_unique_id

                        hist_hit = (
                            lookup_seen_unique_id(file_uid)
                            if scope != "queue_only"
                            else None
                        )
                        if hist_hit:
                            is_duplicate = True
                            age_str = _format_age_short(hist_hit.get("ts", 0.0))
                            prev_nm = str(hist_hit.get("name") or raw_name)
                            tok = _register_dup_force_token(chat_id, message.id, args, sender_id, flag=flag)
                            dup_card_html = (
                                f"<b>♻️ Already Encoded</b>\n"
                                f"<code>{html_escape(raw_name)}</code>\n"
                                f"• Previously encoded <b>{html_escape(age_str)}</b> as "
                                f"<code>{html_escape(prev_nm[:80])}</code>."
                            )
                            dup_buttons = [[ui_button("➕ Force Enqueue", data=f"dupf_{tok}", style="primary")]]
                else:
                    # Legacy fallback when message has no file_unique_id
                    if scope != "history_only" and name in existing_names:
                        is_duplicate = True

            if not force_dup and not is_duplicate and getattr(_bot, "queue_dedup_enabled", False):
                from bot.utils.history_utils import ensure_history_dict
                from bot.utils.queue_intel import duplicate

                media = getattr(message, "video", None) or getattr(message, "document", None)
                if duplicate(
                    name,
                    getattr(media, "duration", 0),
                    getattr(media, "file_size", 0),
                    queue,
                    meta_map,
                    ensure_history_dict()["records"],
                    _bot,
                ):
                    is_duplicate = True
                    tok = _register_dup_force_token(chat_id, message.id, args, sender_id, flag=flag)
                    dup_card_html = f"Possible duplicate by title, duration and size: {html_escape(name)}"
                    dup_buttons = [[ui_button("Force Enqueue", data=f"dupf_{tok}", style="primary")]]

            if not is_duplicate:
                # Auto-disambiguate colliding generic filenames (e.g. `video.mp4`) for distinct files or forced duplicates
                if (
                    file_uid or force_dup or scope == "history_only"
                ) and name in existing_names:
                    name = _disambiguate_filename(name, file_uid, existing_names)
                # Handle re-enqueueing the same (chat_id, msg_id) cleanly under force_dup
                is_forced_dup = bool(force_dup)
                if force_dup and qid in queue:
                    qid = (chat_id, f"{message.id}_{secrets.token_hex(2)}")
                    is_forced_dup = True

                entry_val = [
                    name,
                    (sender_id, None),
                    (
                        cust_v or get_v(),
                        cust_fil or get_f(),
                        ("tg", "None"),
                        force_name,
                        (anilist, uri),
                    ),
                ]
                m_obj = getattr(message, "video", None) or getattr(message, "document", None)
                dur_val = getattr(m_obj, "duration", 0) if m_obj is not None else 0
                sz_val = getattr(m_obj, "file_size", 0) if m_obj is not None else 0
                raw_h = getattr(m_obj, "height", 0) if m_obj is not None else 0
                h_val = int(raw_h) if isinstance(raw_h, int) and not isinstance(raw_h, bool) and raw_h > 0 else 0
                explicit_ar_fields = _extract_explicit_autorule_fields(
                    flag, norm=norm_flag, hardsub=hardsub_flag
                )
                from bot.utils.autorule_utils import extract_forward_chat_id

                fwd_chat_id = extract_forward_chat_id(message)
                (
                    preset_name,
                    target_size_bytes,
                    target_size_label,
                    spoiler_flag,
                    priority_val,
                    tonemap_flag,
                    autocrop_flag,
                    _ar_actions,
                ) = _apply_enqueue_autorules(
                    chat_id=chat_id,
                    filename=raw_name,
                    size_bytes=int(sz_val or 0),
                    forward_from_chat_id=fwd_chat_id,
                    explicit_fields=explicit_ar_fields,
                    preset_name=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler_flag=spoiler_flag,
                    priority_val=priority_val,
                    tonemap_flag=tonemap_flag,
                    autocrop_flag=autocrop_flag,
                )
                _attach_queue_meta(
                    qid,
                    size_bytes=int(sz_val or 0),
                    media_seconds=float(dur_val or 0),
                    preset=preset_name,
                    target_size_bytes=target_size_bytes,
                    target_size_label=target_size_label,
                    spoiler=spoiler_flag,
                    watermark=wm_flag,
                    priority=priority_val,
                    file_unique_id=file_uid,
                    height=h_val,
                    tonemap=tonemap_flag,
                    autocrop=autocrop_flag,
                    norm=norm_flag,
                    hardsub=hardsub_flag,
                    smart_audio=sa_flag,
                    adaptive_crf=acrf_flag,
                    autorule_actions=_ar_actions,
                    source_chat_id=chat_id,
                    forward_from_chat_id=fwd_chat_id,
                    explicit_fields=explicit_ar_fields,
                    force_dup=is_forced_dup,
                )
                from bot.workers.auto.transcode import telegram_media_dc

                dc_id = telegram_media_dc(message)
                if dc_id is not None:
                    _bot.queue_meta.setdefault(qid, {})["dc_id"] = dc_id
                queue_pos = _insert_queue_item_with_priority(
                    queue, qid, entry_val, priority_val, _bot.queue_meta
                )
                if file_uid and file_uid not in _active_queue_uids:
                    _active_queue_uids[file_uid] = qid

        if not is_duplicate:
            await save2db()

        if is_duplicate:
            if dup_card_html:
                if xxx:
                    await edit_message(
                        xxx,
                        dup_card_html,
                        buttons=dup_buttons,
                        force=True,
                        min_interval=0.0,
                        parse_mode="html",
                    )
                else:
                    await reply_message(
                        message,
                        dup_card_html,
                        buttons=dup_buttons,
                        quote=True,
                        parse_mode="html",
                    )
            elif xxx:
                try:
                    await tg_gate.execute(xxx.edit, "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**", max_retries=1, max_wait=2.0, raise_on_flood=False)
                except Exception:
                    pass
            else:
                try:
                    await tg_gate.execute(message.reply, "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**", max_retries=1, max_wait=2.0, raise_on_flood=False)
                except Exception:
                    pass
            await add_multi(message, args, sender_id, flag)
            return False

        if queue_pos > 0 or bot_is_paused():
            pri_suffix = " (🔺 HIGH)" if priority_val == 2 else (" (🔻 LOW)" if priority_val == 0 else "")
            text = (
                f"**Added To Queue ⏰, POS:** `{queue_pos}`{pri_suffix} \n`Please Wait , Encode will start soon`"
            )
            if xxx:
                try:
                    await tg_gate.execute(xxx.edit, text, max_retries=1, max_wait=2.0, raise_on_flood=False)
                except Exception:
                    pass
            elif tg_gate.get_flood_wait_remaining() == 0:
                try:
                    await tg_gate.execute(message.reply, text, max_retries=1, max_wait=2.0, raise_on_flood=False)
                except Exception:
                    pass
        await add_multi(message, args, sender_id, flag)
        return True
    except Exception as exc:
        await logger(exc)
        return False


async def dup_force_callback(client, query):
    """Handle `dupf_<tok>` Force Enqueue button from duplicate-detection cards."""
    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    tok = str(data or "")[len("dupf_"):].strip()
    entry = _DUP_FORCE_TOKENS.pop(tok, None)
    if not entry or (time.time() - float(entry.get("ts", 0.0))) > _DUP_FORCE_TTL:
        await safe_callback_answer(query, "Force-enqueue token expired.", show_alert=True)
        await edit_message(
            query,
            "<b>⏱ Force-enqueue button expired.</b> Re-send the file or use <code>/add</code>.",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    await safe_callback_answer(query, "Enqueuing duplicate…")
    try:
        cli = client or pyro
        media = await cli.get_messages(entry["chat_id"], entry["msg_id"])
        if media is None or getattr(media, "empty", False) is True:
            await edit_message(
                query,
                "<b>⚠️ Original media message could not be fetched.</b>",
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
            return
        ok = await pencode(
            media,
            entry.get("args"),
            entry.get("sender_id") or user_id,
            flag=entry.get("flag"),
            force_dup=True,
        )
        status_txt = "<b>✅ Force-enqueued into queue.</b>" if ok else "<b>⚠️ Could not enqueue file.</b>"
        await edit_message(
            query,
            status_txt,
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    except Exception as exc:
        await logger(exc)
        await edit_message(
            query,
            f"<b>🚨 Force enqueue failed:</b> <code>{html_escape(str(exc))}</code>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )


async def add_multi(message, args, sender_id, flag):
    if args and args.isdigit():
        args = int(args) - 1
        if args < 1:
            return
        else:
            args = str(args)
        media = await message._client.get_messages(message.chat.id, message.id + 1)
        if media.empty or not (media.document or media.video):
            return

        async def _delayed_pencode_multi():
            await asyncio.sleep(3)
            await pencode(media, args, sender_id, flag)

        track_background_task(
            _delayed_pencode_multi(),
            name="pencode_multi",
        )
        return


async def addqueue(event, args, client):
    """
    Add replied video to queue with args
    Accepts the same argument as /l
    can also be used to reuse a leech command
        if user is OWNER
    """
    user_id = event.sender_id
    if not user_is_allowed(user_id):
        return
    if not event.is_reply:
        return await event.reply("Command needs to be a replied message.")
    try:
        event_2 = await event.get_reply_message()
        if event_2.file:
            media = await client.get_messages(event.chat_id, event_2.id)
            if media.empty:
                return await event.reply("Try again!")
            await pencode(media, args, user_id)
            return
        if not user_is_owner(user_id):
            return
        command, args = (
            event_2.text.split(maxsplit=1)
            if (event_2.text and len(event_2.text.split()) > 1)
            else (event_2.text, None)
        )
        if not (command and check_cmds(command, "/l", "/ql", "/qbleech", "/leech")):
            return await event.reply(addqueue.__doc__)
        if check_cmds(command, "/l", "/leech"):
            track_background_task(enleech(event_2, args, client, True), name="addqueue_enleech")
        elif check_cmds(command, "/ql", "/qbleech"):
            track_background_task(enleech2(event_2, args, client, True), name="addqueue_enleech2")
    except Exception as exc:
        await logger(exc)
    finally:
        await try_delete(event)


async def clearqueue(event, args, client):
    """
    Clears an item or all items from queue
    Now requires an argument to prevent accidents.
        - pass a number or a range of numbers representing a queue item or queue items to remove __(check with queue)__
        - pass 'all' (not case sensitive) remove all 'pending' queue items
            if bot is paused, removes all queue items.
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)
    if not args:
        return await event.reply(f"`{clearqueue.__doc__}`")

    btch_clr_msg = "**Cleared the following files from queue:**\n"
    queue = get_queue()
    msg = None

    def _is_active_protected(q_map, target_key):
        if target_key in _get_in_flight_upload_qids():
            return True
        active_id = getattr(einfo, "queue_id", None)
        if active_id is not None and active_id in q_map:
            return target_key == active_id
        if not _bot.paused and q_map:
            return target_key == list(q_map.keys())[0]
        return False

    def _cleanup_cleared_job_state(keys_to_clean: list) -> None:
        from bot.workers.auto import transcode
        from bot.workers.downloaders.dl_helpers import cancel_prefetch

        for key in keys_to_clean:
            popped_meta = _bot.queue_meta.pop(key, None)
            remove_active_queue_uid(
                key,
                popped_meta.get("file_unique_id") if isinstance(popped_meta, dict) else None,
            )
            _bot.job_map_overrides.pop(key, None)
            transcode._job_attempts.pop(key, None)
            if isinstance(key, tuple) and len(key) == 2:
                str_colon = f"{key[0]}:{key[1]}"
                str_tup = str(key)
                _bot.job_map_overrides.pop(str_colon, None)
                _bot.job_map_overrides.pop(str_tup, None)
                transcode._job_attempts.pop(str_colon, None)
                transcode._job_attempts.pop(str_tup, None)
            cancel_prefetch(target_qid=key)

    async def _execute_clear_all(actor_id: int) -> tuple[str, int]:
        cleared_lines: list[str] = []
        cleared_keys = []
        pre_clear_backup_path: Optional[str] = None
        pre_clear_q_snap: Optional[dict[Any, Any]] = None
        pre_clear_qm_snap: Optional[dict[Any, Any]] = None
        async with queue_lock:
            has_clearable = any(
                val
                and not _is_active_protected(queue, key)
                and (user_is_owner(actor_id) or actor_id == val[1][0])
                for key, val in queue.items()
            )
            if has_clearable:
                from bot.utils.backup_utils import sanitize_queue_snapshot

                pre_clear_q_snap = sanitize_queue_snapshot(queue)
                pre_clear_qm_snap = copy.deepcopy(getattr(_bot, "queue_meta", None) or {})
        if pre_clear_q_snap is not None:
            try:
                from bot.utils.backup_utils import build_backup_payload, save_pre_clear_backup

                _snap_payload = build_backup_payload(
                    queue=pre_clear_q_snap,
                    queue_meta=pre_clear_qm_snap,
                )
                pre_clear_backup_path, _ = save_pre_clear_backup(payload=_snap_payload)
            except Exception as _bk_exc:
                await logger(_bk_exc)
        async with queue_lock:
            for key, idx_n in zip(list(queue.keys()), itertools.count(start=1)):
                val = queue.get(key)
                if not val:
                    continue
                if _is_active_protected(queue, key):
                    continue
                adder = val[1][0]
                if not user_is_owner(actor_id) and actor_id != adder:
                    continue
                cleared_lines.append(f"{idx_n}. {val[0]}")
                queue.pop(key, None)
                cleared_keys.append(key)
            _cleanup_cleared_job_state(cleared_keys)
        for key in cleared_keys:
            await clean_batch(key=key)
        await save2db()
        await save2db("batches")
        if not cleared_lines:
            return "<b>ℹ️ Nothing was cleared</b> (only active or unowned jobs remained).", 0, False
        summary = f"<b>🧹 Cleared <code>{len(cleared_lines)}</code> job(s) from queue:</b>\n"
        if len(cleared_lines) > 5:
            shown: list[str] = []
            char_budget = 0
            for ln in cleared_lines[:25]:
                short_ln = ln[:160] + ("…" if len(ln) > 160 else "")
                escaped_len = len(html_escape(short_ln)) + 1
                if shown and char_budget + escaped_len > 3200:
                    break
                shown.append(short_ln)
                char_budget += escaped_len
            rem_cnt = len(cleared_lines) - len(shown)
            if rem_cnt > 0:
                shown.append(f"… and +{rem_cnt} more")
            summary += expandable_quote("\n".join(shown))
        else:
            summary += "\n".join(
                f"• <code>{html_escape(line[:500] + ('…' if len(line) > 500 else ''))}</code>"
                for line in cleared_lines
            )
        if pre_clear_backup_path:
            summary += (
                f"\n<i>💾 Pre-clear backup saved: <code>{html_escape(os.path.basename(pre_clear_backup_path))}</code> "
                f"(restore with <code>/qimport last</code>)</i>"
            )
        return summary, len(cleared_lines), bool(pre_clear_backup_path)

    keep_msg = False
    raw_tokens = str(args or "").split()
    force_confirm = any(t.lower() in ("-y", "--yes", "--force") for t in raw_tokens)
    clean_args = " ".join(t for t in raw_tokens if t.lower() not in ("-y", "--yes", "--force")).strip()
    if not clean_args:
        return await event.reply(f"`{clearqueue.__doc__}`")
    args = clean_args

    async with queue_lock:
        q_len = len(queue)
    if q_len == 0:
        return await event.reply("`No Queued items.`")
    if args.isdigit():
        i = int(args)
        err_msg = None
        key = None
        q_values = None
        async with queue_lock:
            if i < 0 or i >= len(queue):
                err_msg = "Enter a valid queue number"
            else:
                key = list(queue.keys())[i]
                q_values = list(queue.values())[i]
                adder = q_values[1]
                if _is_active_protected(queue, key):
                    err_msg = "`Cannot clear the currently executing job.`"
                elif not user_is_owner(user) and user != adder[0]:
                    err_msg = "You didn't add this to queue so you can't remove it!"
                else:
                    queue.pop(key, None)
                    _cleanup_cleared_job_state([key])
        if err_msg:
            return await event.reply(err_msg)
        await clean_batch(key=key)
        await event.reply(f"`{q_values[0]}` has been removed from queue")
        await save2db()
        return await save2db("batches")
    if "-" in args and not valid_range(args):
        return await event.reply("Send a valid range of numbers")
    elif "-" in args:
        x, y = map(int, args.split("-"))
        cleared_items: list[str] = []
        cleared_keys = []
        skipped_active = False
        range_err = None
        async with queue_lock:
            keys_list = list(queue.keys())
            if x < 0 or y < x or x >= len(keys_list) or y >= len(keys_list):
                range_err = "Given range is more than total items on queue "
            else:
                for key, i in zip(keys_list[x : y + 1], itertools.count(start=1)):
                    val = queue.get(key)
                    if not val:
                        continue
                    if _is_active_protected(queue, key):
                        skipped_active = True
                        continue
                    adder = val[1][0]
                    if not user_is_owner(user) and user != adder:
                        continue
                    cleared_items.append("{0}. `{1}`\n".format(i, val[0]))
                    queue.pop(key, None)
                    cleared_keys.append(key)
                _cleanup_cleared_job_state(cleared_keys)
        if range_err:
            return await event.reply(range_err)
        for key in cleared_keys:
            await clean_batch(key=key)
        if not cleared_items:
            if skipped_active:
                return await event.reply("`Cannot clear the currently executing job.`")
            return await event.reply("`Nothing was cleared.`")
        reply = ""
        shown_cnt = 0
        for item_ln in cleared_items[:25]:
            short_item = (item_ln[:180].rstrip("\n") + "…\n") if len(item_ln) > 180 else item_ln
            if reply and len(btch_clr_msg) + len(reply) + len(short_item) > 3400:
                break
            reply += short_item
            shown_cnt += 1
        if len(cleared_items) > shown_cnt:
            reply += f"\n_(… and +{len(cleared_items) - shown_cnt} more)_"
        if skipped_active:
            reply += "\n_(Skipped active running job.)_"
        msg = await event.reply(btch_clr_msg + reply)
    elif args.casefold() == "all":
        if not force_confirm:
            async with queue_lock:
                eligible = sum(
                    1
                    for k, v in queue.items()
                    if v and not _is_active_protected(queue, k) and (user_is_owner(user) or user == v[1][0])
                )
            if eligible == 0:
                return await reply_message(
                    event,
                    "<b>ℹ️ No clearable pending jobs</b> (active or unowned jobs are protected).",
                    quote=True,
                    parse_mode="html",
                )

            async def _on_clear_all(query, _entry):
                res_html, _, _ = await _execute_clear_all(user)
                await edit_message(query, res_html, buttons=[], force=True, min_interval=0.0, parse_mode="html")

            token = create_confirmation_token("clear_all", user, extract_chat_id(event), on_confirm=_on_clear_all)
            return await reply_message(
                event,
                f"<b>⚠️ Confirm Clear All Queue</b>\nThis will remove <code>{eligible}</code> pending job(s) from the queue.\n\n<i>Tip: Pass <code>/clear all -y</code> to skip confirmation. Expires in 60s.</i>",
                quote=True,
                buttons=build_confirm_keyboard(token, f"🗑 Clear {eligible} Job(s)"),
                parse_mode="html",
            )

        res_html, cleared_cnt, backup_saved = await _execute_clear_all(user)
        if not cleared_cnt:
            return await reply_message(event, res_html, quote=True, parse_mode="html")
        msg = await reply_message(event, res_html, quote=True, parse_mode="html")
        keep_msg = backup_saved
    elif not args.isdigit():
        return await event.reply(
            "`Pass a number/range/all for an item/items on queue to be removed.`"
        )

    await save2db()
    await save2db("batches")
    await asyncio.sleep(7)
    await try_delete(event)
    if msg and not keep_msg:
        await try_delete(msg)
    return


async def edit_batch(event, args, client):
    """
    Command for viewing queued batches;
    args:
        None - view number of queued batches
        queue number (id) of the batch :- check with /queue
            - enables live preview for the batch.
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)
    batch_queue = get_bqueue()
    queue = get_queue()
    try:
        if not batch_queue:
            return await event.reply("`There are no queued batches.`")
        if not args:
            return await event.reply(
                f"There are `{len(batch_queue)}` queued batches."
                "\nTo view, pass the queue number of the batch on the original queue."
            )
        async with queue_lock:
            if not (args.isdigit() and int(args) < len(queue)):
                return await event.reply(f"`{edit_batch.__doc__}`")
            idx = int(args)
            key = list(queue.keys())[idx]
            item = queue.get(key)
        if not item:
            return await event.reply(f"'{args}' - item no longer in queue")
        name, s_msg, vfm = item
        if not (user_is_owner(user) or user == s_msg[0]):
            return await event.reply("`This batch wasn't added to queue by you.`")
        v, f, m, n, au = vfm
        if not (value := batch_queue.get(key)):
            return await event.reply(f"'{idx}' - not a batch queue item")
        result = await batch_preview(event, value[0], key[0], key[1], v, f, reuse=True)
        if result:
            return await event.reply(f"Edited batch:- `{name}` successfully!")
        else:
            return await try_delete(event)
    except Exception as exc:
        await logger(exc)


async def edit_queue(event, args, client):
    """
    Edit configuration of items already in queue:
    arguments:
        -f <filter> (*raw filter) [low priority]
            to disable filter pass *'None'
        -a enable anilist (Higher priority)
        -d "new file name for item in queue"
        -da disable anilist (Lower priority)
        -n outputfile.mkv to force an output filename
        -q <int> (id of queue item to edit)
            can be checked with /queue command
            can also be passed without flags
        -rm <filter> (what_to_remove)
        -tc <filter> (tag_caption_as)
        -tf <filter> (tag_file_as)
        -u (for debugging) change uri
        -v <version> (tag file with version)
            to disable versioning pass 'None'

    *raw filter format:-
    what_to_remove\\ntag_file_as\\ntag_caption_as

    *passing 'off' and 'disable' also serve as a method to disable
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return
    queue = get_queue()
    if not queue:
        return await event.reply("`No items on queue.`")
    try:
        cust_fil = cust_v = str()
        flag, args = get_args(
            ["-a", "store_true"],
            "-d",
            ["-da", "store_true"],
            ["-e", "store_true"],
            "-f",
            "-n",
            "-q",
            "-rm",
            "-tc",
            "-tf",
            "-u",
            "-v",
            to_parse=args,
            get_unknown=True,
        )
        args = flag.q or args
        if not args or not args.isdigit():
            return await event.reply(
                "Queue id must be a digit\n\n" f"**HELP:**\n`{edit_queue.__doc__}`"
            )
        idx = int(args)

        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += str().join(
                f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
            )
        else:
            cust_fil = str_esc(flag.f)
        cust_v = flag.v
        async with queue_lock:
            if idx >= len(queue):
                return await event.reply("`Kindly pass a valid queue number.`")
            key = list(queue.keys())[idx]
            from bot.utils.queue_utils import get_protected_qids, is_any_stage_active

            if key in get_protected_qids(queue) or (idx == 0 and is_any_stage_active()):
                return await event.reply("`Cannot edit an active or in-flight queue item.`")
            file_name, s_msg, v_f_m = list(queue.values())[idx]
            if not (user_is_owner(user) or user == s_msg[0]):
                return await event.reply("`This item wasn't added to queue by you.`")
            v, f, m, n, au = v_f_m
            anilist, uri = au
            if flag.a:
                anilist = True
            elif flag.da:
                anilist = False
            if flag.f and flag.f.casefold() in ("none", "disable", "off"):
                cust_fil = f = None
            if flag.v and flag.v.casefold() in ("none", "disable", "off"):
                cust_v = v = None
            uri = flag.u or uri
            queue.update(
                {
                    key: [
                        flag.d or file_name,
                        s_msg,
                        (cust_v or v, cust_fil or f, m, flag.n or n, (anilist, uri)),
                    ]
                }
            )
            bump_queue_version()
        await save2db()
        await save2db("batches")
        await event.reply("`Edited queued item successfully.`")
    except Exception as e:
        await event.reply(f"An error occurred\n  - {str(e)}")
        await logger(e)


async def promote_queue(event, args, client=None):
    """
    Promote a pending queue item to run next (position 1, right after the active job).
    Arguments:
        <idx> - 1-based pending queue number displayed by /queue (index 0 is active)
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)
    raw_args = str(args or "").strip()
    if not raw_args:
        return await event.reply(f"`{promote_queue.__doc__}`")

    flag, rest = get_args("-f", to_parse=raw_args, get_unknown=True)
    idx_str = (flag.f or rest or "").strip()
    if not idx_str.isdigit():
        return await event.reply("`Queue id must be a valid integer (1 or higher).`")

    target_idx = int(idx_str)
    pos1_changed = False
    promoted_name = None
    insert_at = 1

    async with queue_lock:
        queue = get_queue()
        if not queue:
            return await event.reply("`No items in queue.`")
        keys = list(queue.keys())
        active_id = getattr(einfo, "queue_id", None)
        in_flight_uploads = _get_in_flight_upload_qids()
        if (
            target_idx == 0
            or (0 <= target_idx < len(keys) and (keys[target_idx] == active_id or keys[target_idx] in in_flight_uploads))
        ):
            return await event.reply("`Cannot promote index 0 or the currently executing job.`")
        if target_idx < 1 or target_idx >= len(keys):
            upper = len(keys) - 1
            hint = f"(1..{upper})" if upper >= 1 else "(no pending items)"
            return await event.reply(f"`Kindly pass a valid pending queue number {hint}.`")

        target_key = keys[target_idx]
        protected_last = 0
        for idx_k, k_val in enumerate(keys):
            if k_val == active_id or k_val in in_flight_uploads:
                protected_last = max(protected_last, idx_k)
        dest_pos = protected_last + 1

        if target_idx == dest_pos:
            return await event.reply(f"`'{queue[target_key][0]}' is already next in queue.`")

        old_next_key = keys[dest_pos] if dest_pos < len(keys) else None
        items = list(queue.items())
        moved_item = items.pop(target_idx)
        insert_at = dest_pos - 1 if target_idx < dest_pos else dest_pos
        items.insert(insert_at, moved_item)
        queue.clear()
        queue.update(items)
        bump_queue_version()
        promoted_name = moved_item[1][0]
        pos1_changed = old_next_key != target_key

    if pos1_changed:
        from bot.workers.downloaders.dl_helpers import cancel_prefetch
        cancel_prefetch(force=False, preserve_ready=True)

    await save2db()
    await event.reply(f"`Promoted '{promoted_name}' to position {insert_at} (next up).`")


def _natural_tokens(text: str) -> tuple:
    parts = re.split(r"(\d+)", str(text or ""))
    out = []
    for p in parts:
        if not p:
            continue
        if p.isdigit():
            out.append((0, int(p), ""))
        else:
            out.append((1, 0, p.casefold()))
    return tuple(out)


def _parse_leading_num(raw: Any, default: float) -> float:
    if raw is None:
        return default
    if isinstance(raw, (list, tuple)) and raw:
        raw = raw[0]
    m = re.search(r"(\d+(?:\.\d+)?)", str(raw))
    if not m:
        return default
    try:
        return float(m.group(1))
    except (ValueError, TypeError):
        return default


def _series_sort_key(fname: str) -> tuple:
    """Sort key grouping by series title, season, and numeric episode via anitopy + natural fallback."""
    raw = str(fname or "")
    parsed: dict[str, Any] = {}
    try:
        import anitopy

        res = anitopy.parse(raw)
        if isinstance(res, dict):
            parsed = res
    except Exception:
        parsed = {}

    title = str(parsed.get("anime_title") or raw).strip().casefold()
    season_raw = parsed.get("anime_season")
    ep_raw = parsed.get("episode_number")
    if season_raw is None:
        m_s = re.search(r"\bS(\d{1,2})(?:E\d+|\b)", raw, flags=re.IGNORECASE)
        if m_s:
            season_raw = m_s.group(1)
    if ep_raw is None:
        m_e = re.search(r"\b(?:E|EP|Episode)[\s._-]*(\d+(?:\.\d+)?)\b", raw, flags=re.IGNORECASE)
        if m_e:
            ep_raw = m_e.group(1)

    has_ep = ep_raw is not None
    season_num = _parse_leading_num(season_raw, 1.0 if has_ep else 0.0)
    ep_num = _parse_leading_num(ep_raw, 999999.0)
    return (title, season_num, 0 if has_ep else 1, ep_num, _natural_tokens(raw))


def _sort_key_metric(key, val, meta_map: dict, mode: str, descending: bool):
    """Build total-order sort key ensuring missing size/duration metrics always stay at the tail."""
    if mode == "name":
        return str(val[0] or "").casefold()
    if mode == "series":
        return _series_sort_key(str(val[0] or ""))
    meta = meta_map.get(key) if isinstance(meta_map.get(key), dict) else {}
    raw_val = meta.get("size_bytes") if mode == "size" else meta.get("media_seconds")
    try:
        num = float(raw_val or 0.0)
    except (ValueError, TypeError):
        num = 0.0
    if num <= 0:
        return (1, 0.0, str(val[0] or "").casefold())
    return (0, -num if descending else num, str(val[0] or "").casefold())


async def sort_queue(event, args, client=None):
    """
    Sort pending queue items without disturbing index 0 or the active job.
    Preserves priority lanes (`HIGH` -> `NORMAL` -> `LOW`).
    Usage: `/sortq size|dur|name|series [asc|desc]`
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)

    tokens = [t.strip().lower() for t in str(args or "").split() if t.strip()]
    key_aliases = {
        "size": "size",
        "sz": "size",
        "dur": "dur",
        "duration": "dur",
        "name": "name",
        "alpha": "name",
        "series": "series",
        "anime": "series",
        "ep": "series",
        "episode": "series",
    }
    dir_aliases = {"asc": False, "up": False, "desc": True, "rev": True}

    mode = None
    descending = False
    invalid = False
    for tok in tokens:
        if tok in key_aliases and mode is None:
            mode = key_aliases[tok]
        elif tok in dir_aliases:
            descending = dir_aliases[tok]
        else:
            invalid = True
            break

    if not mode or invalid:
        return await reply_message(
            event,
            "<b>Usage:</b> <code>/sortq size|dur|name|series [asc|desc]</code>\n"
            "<i>Sorts pending items per priority lane while preserving index 0 (active job).</i>",
            quote=True,
            parse_mode="html",
        )

    slot1_changed = False
    old_next_key = None
    top_preview: list[str] = []
    pending_count = 0

    async with queue_lock:
        queue = get_queue()
        items = list(queue.items())
        if len(items) <= 2:
            return await reply_message(
                event,
                "<b>ℹ️ Need at least 2 pending items</b> to sort the queue.",
                quote=True,
                parse_mode="html",
            )

        active_id = getattr(einfo, "queue_id", None)
        in_flight_uploads = _get_in_flight_upload_qids()
        pinned = [items[0]]
        pinned_keys = {items[0][0]}
        for k, v in items[1:]:
            if (active_id is not None and k == active_id) or k in in_flight_uploads:
                if k not in pinned_keys:
                    pinned.append((k, v))
                    pinned_keys.add(k)

        pending = [(k, v) for k, v in items if k not in pinned_keys]
        if len(pending) < 2:
            return await reply_message(
                event,
                "<b>ℹ️ Need at least 2 pending items</b> to sort the queue.",
                quote=True,
                parse_mode="html",
            )
        meta_map = dict(getattr(_bot, "queue_meta", None) or {})
        from bot.utils.queue_utils import get_first_pending_slot

        _, old_next_key = get_first_pending_slot(items, include_slot_zero=True)

        # Sort independently inside each priority tier so HIGH -> NORMAL -> LOW lanes stay intact
        tiers: dict[int, list[tuple[Any, Any]]] = {2: [], 1: [], 0: []}
        for kv in pending:
            p = _get_item_priority(meta_map, kv[0])
            tiers.setdefault(p, []).append(kv)

        sorted_pending: list[tuple[Any, Any]] = []
        for p_tier in sorted(tiers.keys(), reverse=True):
            bucket = tiers[p_tier]
            if not bucket:
                continue
            if mode in ("name", "series"):
                bucket.sort(
                    key=lambda kv: _sort_key_metric(kv[0], kv[1], meta_map, mode, False),
                    reverse=descending,
                )
            else:
                bucket.sort(key=lambda kv: _sort_key_metric(kv[0], kv[1], meta_map, mode, descending))
            sorted_pending.extend(bucket)

        rebuilt = pinned + sorted_pending
        queue.clear()
        queue.update(rebuilt)
        bump_queue_version()
        _, new_next_key = get_first_pending_slot(rebuilt, include_slot_zero=True)
        slot1_changed = old_next_key != new_next_key
        pending_count = len(sorted_pending)
        top_preview = [f"{i}. {kv[1][0]}" for i, kv in enumerate(sorted_pending[:5], start=1)]

    if slot1_changed and old_next_key is not None:
        from bot.workers.downloaders.dl_helpers import cancel_prefetch
        cancel_prefetch(target_qid=old_next_key, preserve_ready=True)

    await save2db()
    order_lbl = "desc" if descending else "asc"
    summary = (
        f"<b>🔀 Sorted <code>{pending_count}</code> pending job(s)</b> "
        f"(<code>{html_escape(mode)} {order_lbl}</code>):\n"
        + expandable_quote("\n".join(top_preview))
    )
    return await reply_message(event, summary, quote=True, parse_mode="html")


async def move_queue(event, args, client=None):
    """
    Move a pending queue item to another pending position (1 or higher).
    Usage: `/move <from_idx> <to_idx>`
    """
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)

    tokens = [t.strip() for t in str(args or "").split() if t.strip()]
    if len(tokens) != 2 or not (tokens[0].isdigit() and tokens[1].isdigit()):
        return await reply_message(
            event,
            "<b>Usage:</b> <code>/move &lt;from_idx&gt; &lt;to_idx&gt;</code>\n"
            "<i>Indices must be pending slots (&gt;= 1). Index 0 is protected.</i>",
            quote=True,
            parse_mode="html",
        )

    src_idx, dst_idx = int(tokens[0]), int(tokens[1])
    slot1_changed = False
    old_next_key = None
    moved_name = ""

    async with queue_lock:
        queue = get_queue()
        if not queue:
            return await reply_message(event, "<b>ℹ️ Queue is empty.</b>", quote=True, parse_mode="html")
        items = list(queue.items())
        active_id = getattr(einfo, "queue_id", None)
        in_flight_uploads = _get_in_flight_upload_qids()
        if (
            src_idx == 0
            or dst_idx == 0
            or (0 <= src_idx < len(items) and (items[src_idx][0] == active_id or items[src_idx][0] in in_flight_uploads))
            or (0 <= dst_idx < len(items) and (items[dst_idx][0] == active_id or items[dst_idx][0] in in_flight_uploads))
        ):
            return await reply_message(
                event,
                "<b>⚠️ Cannot move index 0 or the currently executing job.</b>",
                quote=True,
                parse_mode="html",
            )
        if src_idx < 1 or dst_idx < 1 or src_idx >= len(items) or dst_idx >= len(items):
            upper = len(items) - 1
            return await reply_message(
                event,
                f"<b>⚠️ Indices must be between <code>1</code> and <code>{upper}</code>.</b>",
                quote=True,
                parse_mode="html",
            )
        if src_idx == dst_idx:
            return await reply_message(
                event,
                f"<b>ℹ️ Item <code>#{src_idx}</code> is already at position <code>{dst_idx}</code>.</b>",
                quote=True,
                parse_mode="html",
            )

        from bot.utils.queue_utils import get_first_pending_slot

        _, old_next_key = get_first_pending_slot(items, include_slot_zero=True)
        moved_item = items.pop(src_idx)
        items.insert(dst_idx, moved_item)
        queue.clear()
        queue.update(items)
        bump_queue_version()
        _, new_next_key = get_first_pending_slot(items, include_slot_zero=True)
        slot1_changed = old_next_key != new_next_key
        moved_name = moved_item[1][0]

    if slot1_changed and old_next_key is not None:
        from bot.workers.downloaders.dl_helpers import cancel_prefetch
        cancel_prefetch(target_qid=old_next_key, preserve_ready=True)

    await save2db()
    return await reply_message(
        event,
        f"<b>↕️ Moved job <code>#{src_idx} → #{dst_idx}</code></b>\n"
        f"<code>{html_escape(moved_name)}</code>",
        quote=True,
        parse_mode="html",
    )


async def queue_dry_run_preview(event, args=None, client=None):
    """
    Preview `Original -> Parsed Output [Preset]` filenames across the queue without touching disk.
    Invoked via `/queue -dry`.
    """
    if not user_is_allowed(event.sender_id):
        return await try_delete(event)

    async with queue_lock:
        items = list(get_queue().items())
        meta_snap = dict(getattr(_bot, "queue_meta", None) or {})

    if not items:
        return await reply_message(event, "<b>📋 Queue is empty.</b>", quote=True, parse_mode="html")

    from bot.utils.preset_utils import get_preset

    active_id = getattr(einfo, "queue_id", None)
    in_flight = _get_in_flight_upload_qids()
    lines: list[str] = []
    budget = 0
    for idx, (key, entry) in enumerate(items[:25]):
        orig_name, _, v_f = entry
        v, f, m, n, au = v_f
        meta = meta_snap.get(key) if isinstance(meta_snap.get(key), dict) else {}
        pre = meta.get("preset")
        pre_cmd = None
        if pre:
            p_info = get_preset(pre)
            if isinstance(p_info, dict):
                pre_cmd = p_info.get("command")
        is_batch = isinstance(m, (list, tuple)) and len(m) > 1 and str(m[1]).lower() == "batch."
        if is_batch:
            parsed_name = f"[Batch] {orig_name}"
        else:
            try:
                if pre_cmd:
                    try:
                        parsed_name = await qparse(orig_name, v, f, n, au[0], cmd_override=pre_cmd)
                    except TypeError:
                        parsed_name = await qparse(orig_name, v, f, n, au[0])
                else:
                    parsed_name = await qparse(orig_name, v, f, n, au[0])
            except Exception:
                parsed_name = str(orig_name)
        pre_tag = f" [{pre}]" if pre else ""
        is_uploading = key in in_flight
        is_active = (not is_uploading) and (
            (active_id is not None and key == active_id) or (active_id is None and idx == 0)
        )
        if is_active:
            prefix_tag = "(Active) "
        elif is_uploading:
            prefix_tag = "(Uploading) "
        else:
            prefix_tag = ""
        short_orig = str(orig_name)[:65] + ("…" if len(str(orig_name)) > 65 else "")
        short_out = str(parsed_name)[:65] + ("…" if len(str(parsed_name)) > 65 else "")
        row_txt = f"{idx}. {prefix_tag}{short_orig} → {short_out}{pre_tag}"
        esc_len = len(html_escape(row_txt)) + 1
        if lines and budget + esc_len > 3100:
            break
        lines.append(row_txt)
        budget += esc_len

    rem = len(items) - len(lines)
    if rem > 0:
        lines.append(f"… and +{rem} more")

    header = f"<b>🔍 Queue Dry-Run Rename Preview</b> (<code>{len(items)}</code> item(s))\n"
    body = expandable_quote("\n".join(lines)) if len(lines) > 3 else "\n".join(
        f"• <code>{html_escape(ln)}</code>" for ln in lines
    )
    footer = "\n<i>Use /name, /filter, or /setrename to tweak naming before encoding starts.</i>"
    return await reply_message(event, header + body + footer, quote=True, parse_mode="html")


# ======================================================================
# P14: /qfilter, /qbulk, and 1-Step /qundo (600+ Item Large-Queue Power Tools)
# ======================================================================


async def _execute_bulk_queue_action(
    action: str,
    expr: str,
    *,
    action_arg: Optional[str] = None,
    actor_id: Any = None,
    reviewed_ids: frozenset | None = None,
) -> tuple[bool, str, int]:
    """Execute an atomic bulk queue mutation under `queue_lock` with 1-step 10m undo + single DB write."""
    from bot.utils.queue_query import match_queue_items, save_queue_undo_snapshot
    from bot.workers.auto import transcode
    from bot.workers.downloaders.dl_helpers import cancel_prefetch

    act = str(action or "").strip().lower()
    if act not in ("top", "bottom", "del", "preset", "target", "pri"):
        return False, f"Unknown bulk action <code>{html_escape(act)}</code>.", 0

    resolved_preset: Optional[str] = None
    clear_preset = False
    if act == "preset":
        raw_p = str(action_arg or "").strip()
        if not raw_p:
            return False, "<b>Usage:</b> <code>/qbulk preset &lt;name|none&gt; &lt;expr&gt;</code>", 0
        if raw_p.lower() in ("none", "default", "off", "-"):
            clear_preset = True
        else:
            from bot.utils.preset_utils import get_preset

            p_entry = get_preset(raw_p)
            if not p_entry:
                return False, f"<b>⚠️ Unknown preset:</b> <code>{html_escape(raw_p)}</code>", 0
            resolved_preset = p_entry["name"]

    resolved_target_bytes: Optional[int] = None
    resolved_target_label: Optional[str] = None
    clear_target = False
    if act == "target":
        raw_t = str(action_arg or "").strip()
        if not raw_t:
            return False, "<b>Usage:</b> <code>/qbulk target &lt;spec|none&gt; &lt;expr&gt;</code>", 0
        if raw_t.lower() in ("none", "off", "-"):
            clear_target = True
        else:
            from bot.utils.target_size import parse_target_size_spec

            try:
                resolved_target_bytes, resolved_target_label = parse_target_size_spec(raw_t)
            except ValueError as exc:
                return False, f"<b>⚠️ Invalid target size:</b> <code>{html_escape(str(exc))}</code>", 0

    resolved_pri = 1
    if act == "pri":
        raw_pr = str(action_arg or "").strip().lower()
        if raw_pr not in _PRIORITY_MAP:
            return False, "<b>Usage:</b> <code>/qbulk pri high|normal|low &lt;expr&gt;</code>", 0
        resolved_pri = _PRIORITY_MAP[raw_pr]

    deleted_keys: list[Any] = []
    old_next_key: Any = None
    slot1_changed = False
    affected = 0

    async with queue_lock:
        queue = get_queue()
        if not queue:
            return False, "<b>ℹ️ Queue is empty.</b>", 0
        items = list(queue.items())
        active_id = getattr(einfo, "queue_id", None)
        meta_map = getattr(_bot, "queue_meta", None)
        if not isinstance(meta_map, dict):
            meta_map = {}
            _bot.queue_meta = meta_map

        in_flight_uploads = _get_in_flight_upload_qids()
        if reviewed_ids is not None:
            matches = [
                (idx, key, entry) for idx, (key, entry) in enumerate(items)
                if idx > 0 and key in reviewed_ids and key != active_id and key not in in_flight_uploads
            ]
        else:
            try:
                matches = match_queue_items(
                    items,
                    meta_map,
                    expr,
                    active_id=active_id,
                    in_flight_qids=in_flight_uploads,
                    include_active=False,
                )
            except ValueError as exc:
                return False, f"<b>⚠️ Invalid filter:</b> <code>{html_escape(str(exc))}</code>", 0

        if actor_id is not None and not user_is_owner(actor_id):
            matches = [
                m for m in matches
                if isinstance(m[2], (list, tuple)) and len(m[2]) > 1 and m[2][1][0] == actor_id
            ]

        if not matches:
            return False, f"<b>ℹ️ 0 pending jobs matched</b> <code>{html_escape(expr)}</code>.", 0

        # Save 1-slot 10-minute undo snapshot BEFORE mutating
        label_str = f"/qbulk {act}" + (f" {action_arg}" if action_arg else "") + f" {expr}"
        save_queue_undo_snapshot(queue, meta_map, label_str)

        from bot.utils.queue_utils import get_first_pending_slot

        _, old_next_key = get_first_pending_slot(items, include_slot_zero=True)
        matched_keys = {k for _, k, _ in matches}
        affected = len(matched_keys)

        pinned = [items[0]]
        pinned_keys = {items[0][0]}
        for k, v in items[1:]:
            if (active_id is not None and k == active_id) or k in in_flight_uploads:
                if k not in pinned_keys:
                    pinned.append((k, v))
                    pinned_keys.add(k)
        pending = [(k, v) for k, v in items if k not in pinned_keys]

        def _mark_bulk_explicit_field(m: dict[str, Any], field: str) -> None:
            exp = {str(x).strip().lower() for x in (m.get("explicit_fields") or ()) if x}
            exp.add(field)
            m["explicit_fields"] = sorted(exp)

        if act == "top":
            chosen = [kv for kv in pending if kv[0] in matched_keys]
            rest = [kv for kv in pending if kv[0] not in matched_keys]
            rebuilt = pinned + chosen + rest
            queue.clear()
            queue.update(rebuilt)
        elif act == "bottom":
            chosen = [kv for kv in pending if kv[0] in matched_keys]
            rest = [kv for kv in pending if kv[0] not in matched_keys]
            rebuilt = pinned + rest + chosen
            queue.clear()
            queue.update(rebuilt)
        elif act == "del":
            for k in matched_keys:
                queue.pop(k, None)
                popped_m = meta_map.pop(k, None)
                remove_active_queue_uid(
                    k, popped_m.get("file_unique_id") if isinstance(popped_m, dict) else None
                )
                _bot.job_map_overrides.pop(k, None)
                transcode._job_attempts.pop(k, None)
                if isinstance(k, tuple) and len(k) == 2:
                    _bot.job_map_overrides.pop(f"{k[0]}:{k[1]}", None)
                    _bot.job_map_overrides.pop(str(k), None)
                    transcode._job_attempts.pop(f"{k[0]}:{k[1]}", None)
                    transcode._job_attempts.pop(str(k), None)
                deleted_keys.append(k)
        elif act == "preset":
            for k in matched_keys:
                m = dict(meta_map.get(k) or {})
                if clear_preset:
                    m.pop("preset", None)
                else:
                    m["preset"] = resolved_preset
                _mark_bulk_explicit_field(m, "preset")
                meta_map[k] = m
        elif act == "target":
            for k in matched_keys:
                m = dict(meta_map.get(k) or {})
                if clear_target:
                    m.pop("target_size_bytes", None)
                    m.pop("target_size_label", None)
                else:
                    m["target_size_bytes"] = int(resolved_target_bytes)
                    m["target_size_label"] = str(resolved_target_label)
                _mark_bulk_explicit_field(m, "target")
                meta_map[k] = m
        elif act == "pri":
            for k in matched_keys:
                m = dict(meta_map.get(k) or {})
                if resolved_pri == 1:
                    m.pop("priority", None)
                else:
                    m["priority"] = resolved_pri
                _mark_bulk_explicit_field(m, "pri")
                meta_map[k] = m
            # Re-order pending items stably by priority lane (HIGH -> NORMAL -> LOW)
            re_pending = sorted(
                pending,
                key=lambda kv: -_get_item_priority(meta_map, kv[0]),
            )
            queue.clear()
            queue.update(pinned + re_pending)

        new_items = list(queue.items())
        _, new_next_key = get_first_pending_slot(new_items, include_slot_zero=True)
        slot1_changed = old_next_key != new_next_key
        bump_queue_version()

    # Post-lock cleanup & single persisted DB write
    if deleted_keys:
        for k in deleted_keys:
            cancel_prefetch(target_qid=k)
            try:
                await clean_batch(key=k)
            except Exception:
                pass
        await save2db()
        await save2db("batches")
    else:
        if slot1_changed and old_next_key is not None:
            cancel_prefetch(target_qid=old_next_key, preserve_ready=True)
        await save2db()

    verb_map = {
        "top": f"⬆️ Promoted <code>{affected}</code> job(s) to top of queue",
        "bottom": f"⬇️ Moved <code>{affected}</code> job(s) to bottom of queue",
        "del": f"🗑 Removed <code>{affected}</code> job(s) from queue",
        "preset": (
            f"🎛 Reset preset to Default on <code>{affected}</code> job(s)"
            if clear_preset
            else f"🎛 Set preset <code>{html_escape(resolved_preset)}</code> on <code>{affected}</code> job(s)"
        ),
        "target": (
            f"🎯 Cleared target size on <code>{affected}</code> job(s)"
            if clear_target
            else f"🎯 Set target <code>{html_escape(resolved_target_label)}</code> on <code>{affected}</code> job(s)"
        ),
        "pri": f"🚦 Set priority <code>{html_escape(str(action_arg))}</code> on <code>{affected}</code> job(s)",
    }
    html = (
        f"<b>{verb_map[act]}</b>\n"
        f"• <b>Filter:</b> <code>{html_escape(expr)}</code>\n"
        f"<i>Use <code>/qundo</code> within 10 minutes to revert this change.</i>"
    )
    return True, html, affected


async def qfilter_cmd(event, args, client=None):
    """Filter pending queue items with rich expressions and 1-tap bulk actions (`/qfilter <expr>`)."""
    from bot.utils.history_utils import compute_speed_averages, estimate_job_seconds
    from bot.utils.queue_query import match_queue_items, register_qfilter_token
    from bot.utils.time_utils import _format_stdr

    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)

    expr = str(args or "").strip()
    sub, _, rest = expr.partition(" ")
    if sub in {"save", "views", "delview"}:
        return await _queue_views_command(event, user, sub, rest.strip())

    if not expr:
        usage = (
            "<b>🔎 /qfilter Usage</b>\n"
            "<code>/qfilter &lt;expr&gt;</code>\n\n"
            "<b>Supported Clauses (AND-combined):</b>\n"
            "• <code>keyword</code> — substring match on filename\n"
            "• <code>re:&lt;regex&gt;</code> — regex match\n"
            "• <code>preset:&lt;name|none&gt;</code> — match preset\n"
            "• <code>size&gt;1.5G</code> / <code>size&lt;300M</code> — file size filter\n"
            "• <code>target:&lt;spec|any|none&gt;</code> — target size filter\n"
            "• <code>spoiler:on|off</code> — spoiler flag\n"
            "• <code>pri:high|normal|low</code> — priority lane\n"
            "• <code>range:50-120</code> — queue index range"
        )
        return await reply_message(event, usage, quote=True, parse_mode="html")

    async with queue_lock:
        items = list(get_queue().items())
        meta_snap = copy.deepcopy(dict(getattr(_bot, "queue_meta", None) or {}))

    active_id = getattr(einfo, "queue_id", None)
    in_flight = _get_in_flight_upload_qids()
    try:
        matches = match_queue_items(
            items,
            meta_snap,
            expr,
            active_id=active_id,
            in_flight_qids=in_flight,
            include_active=False,
        )
    except ValueError as exc:
        return await reply_message(
            event,
            f"<b>⚠️ Invalid filter:</b> <code>{html_escape(str(exc))}</code>",
            quote=True,
            parse_mode="html",
        )

    if not matches:
        return await reply_message(
            event,
            f"<b>🔎 Queue Filter</b>\n• <b>Query:</b> <code>{html_escape(expr)}</code>\n• <b>Matches:</b> <code>0</code> pending jobs.",
            quote=True,
            parse_mode="html",
        )

    precomputed = compute_speed_averages()
    total_bytes = 0
    total_eta_s = 0.0
    preview_lines: list[str] = []
    for idx, key, entry in matches:
        m = meta_snap.get(key) if isinstance(meta_snap.get(key), dict) else {}
        total_bytes += int(m.get("size_bytes") or 0)
        est_s, _ = estimate_job_seconds(
            m.get("media_seconds"),
            preset=m.get("preset"),
            codec=m.get("codec"),
            height=m.get("height"),
            _precomputed=precomputed,
        )
        total_eta_s += est_s
        if len(preview_lines) < 15:
            fname = str(entry[0])
            short_fn = fname[:58] + ("…" if len(fname) > 58 else "")
            tags = []
            if m.get("priority") == 2:
                tags.append("🔺HIGH")
            elif m.get("priority") == 0:
                tags.append("🔻LOW")
            if m.get("preset"):
                tags.append(f"[{m['preset']}]")
            if m.get("size_bytes"):
                tags.append(hbs(int(m["size_bytes"])))
            t_str = f" ({' · '.join(tags)})" if tags else ""
            preview_lines.append(f"#{idx}. {short_fn}{t_str}")

    if len(matches) > 15:
        preview_lines.append(f"… and +{len(matches) - 15} more")

    tok = register_qfilter_token(expr, user)
    sz_txt = hbs(total_bytes) if total_bytes > 0 else "N/A"
    eta_txt = _format_stdr(int(round(total_eta_s)))
    html = (
        f"<b>🔎 Queue Filter Results</b> (<code>{len(matches)}</code> match(es))\n"
        f"• <b>Query:</b> <code>{html_escape(expr)}</code>\n"
        f"• <b>Combined Size:</b> <code>{html_escape(sz_txt)}</code> | "
        f"<b>Est. Time:</b> <code>~{html_escape(eta_txt)}</code>\n\n"
        + expandable_quote("\n".join(preview_lines))
    )
    buttons = [
        [
            ui_button(f"⬆️ Promote All ({len(matches)})", data=f"qf_top_{tok}", style="primary"),
            ui_button(f"🗑 Remove All ({len(matches)})", data=f"qf_del_{tok}", style="danger"),
        ]
    ]
    return await reply_message(event, html, buttons=buttons, quote=True, parse_mode="html")


async def qfilter_callback(client, query):
    """Handle `qf_top_<tok>` and `qf_del_<tok>` inline buttons from `/qfilter`."""
    from bot.utils.queue_query import resolve_qfilter_token

    user_id, _, _, data = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)

    raw = str(data or "").strip()
    parts = raw.split("_", 2)
    if len(parts) != 3 or parts[1] not in ("top", "del"):
        return await safe_callback_answer(query, "Unknown qfilter action.", show_alert=True)

    act, tok = parts[1], parts[2]
    info = resolve_qfilter_token(tok)
    if not info:
        await safe_callback_answer(query, "Filter session expired. Re-run /qfilter.", show_alert=True)
        await edit_message(
            query,
            "<b>⏱ Filter action expired.</b> Re-run <code>/qfilter</code>.",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    ok, html, cnt = await _execute_bulk_queue_action(act, info["expr"], actor_id=user_id)
    toast = f"{'Promoted' if act == 'top' else 'Removed'} {cnt} job(s)." if ok else "No changes applied."
    await safe_callback_answer(query, toast, show_alert=not ok)
    await edit_message(query, html, buttons=[], force=True, min_interval=0.0, parse_mode="html")


async def qbulk_cmd(event, args, client=None):
    """Apply atomic bulk mutations to matching pending queue items (`/qbulk top|bottom|del|preset|target|pri ...`)."""
    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)

    raw = str(args or "").strip()
    if not raw:
        usage = (
            "<b>⚡ /qbulk Usage</b>\n"
            "• <code>/qbulk top &lt;expr&gt;</code> — Promote all matches to top\n"
            "• <code>/qbulk bottom &lt;expr&gt;</code> — Push all matches to bottom\n"
            "• <code>/qbulk del &lt;expr&gt;</code> — Delete all matching pending jobs\n"
            "• <code>/qbulk preset &lt;name|none&gt; &lt;expr&gt;</code> — Assign/clear preset\n"
            "• <code>/qbulk target &lt;spec|none&gt; &lt;expr&gt;</code> — Assign/clear target size\n"
            "• <code>/qbulk pri &lt;high|normal|low&gt; &lt;expr&gt;</code> — Assign priority lane\n\n"
            "<i>Never touches active slot #0. Use <code>/qundo</code> within 10m to undo.</i>"
        )
        return await reply_message(event, usage, quote=True, parse_mode="html")

    parts = raw.split(maxsplit=1)
    act = parts[0].strip().lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    action_arg = None
    expr = rest

    if act in ("preset", "target", "pri"):
        sub = rest.split(maxsplit=1)
        if len(sub) < 2:
            return await reply_message(
                event,
                f"<b>Usage:</b> <code>/qbulk {html_escape(act)} &lt;value&gt; &lt;filter_expr&gt;</code>",
                quote=True,
                parse_mode="html",
            )
        action_arg, expr = sub[0].strip(), sub[1].strip()
    elif not expr:
        return await reply_message(
            event,
            f"<b>Usage:</b> <code>/qbulk {html_escape(act)} &lt;filter_expr&gt;</code>",
            quote=True,
            parse_mode="html",
        )

    _, html, _ = await _execute_bulk_queue_action(act, expr, action_arg=action_arg, actor_id=user)
    return await reply_message(event, html, quote=True, parse_mode="html")


async def qundo_cmd(event, args, client=None):
    """Revert the last `/qbulk` (or `/qfilter` bulk) mutation within 10 minutes (`/qundo`)."""
    from bot.utils.queue_query import get_completed_qids_since_snapshot, pop_queue_undo_snapshot
    from bot.workers.downloaders.dl_helpers import cancel_prefetch

    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)
    if not user_is_owner(user):
        return await reply_message(
            event, "<b>🔒 Only the owner can run /qundo.</b>", quote=True, parse_mode="html"
        )

    snap = pop_queue_undo_snapshot(max_age_s=600.0)
    if not snap:
        return await reply_message(
            event,
            "<b>ℹ️ Nothing to undo</b> (no recent bulk queue change within the last 10 minutes).",
            quote=True,
            parse_mode="html",
        )

    old_next_key = None
    restored_count = 0
    async with queue_lock:
        queue = get_queue()
        cur_items = list(queue.items())
        from bot.utils.queue_utils import get_first_pending_slot

        _, old_next_key = get_first_pending_slot(cur_items, include_slot_zero=True)
        active_id = getattr(einfo, "queue_id", None)

        # Preserve current active running slot 0 and any Stage 2 / Stage 3 active job
        in_flight_uploads = _get_in_flight_upload_qids()
        pinned: list[tuple[Any, Any]] = []
        pinned_keys: set[Any] = set()
        if cur_items:
            pinned.append(cur_items[0])
            pinned_keys.add(cur_items[0][0])
            for k, v in cur_items[1:]:
                if (active_id is not None and k == active_id) or k in in_flight_uploads:
                    if k not in pinned_keys:
                        pinned.append((k, v))
                        pinned_keys.add(k)

        snap_items = snap.get("queue_items") or []
        snap_meta = snap.get("queue_meta") or {}
        snap_all_keys = {k for k, _ in snap_items}
        completed_since = get_completed_qids_since_snapshot(snap)
        # Drop the original index 0 from snapshot if we already preserved a live active slot,
        # and never resurrect jobs that completed/skipped after the snapshot was taken.
        snap_pending = [
            (k, v) for idx, (k, v) in enumerate(snap_items)
            if (idx > 0 or not pinned) and k not in pinned_keys and k not in completed_since
        ]
        # Preserve any brand-new pending jobs enqueued AFTER the undo snapshot was captured
        new_since_snap = [
            (k, v) for k, v in cur_items
            if k not in pinned_keys and k not in snap_all_keys
        ]
        new_since_keys = {k for k, _ in new_since_snap}
        rebuilt = pinned + snap_pending + new_since_snap
        queue.clear()
        queue.update(rebuilt)

        cur_meta = getattr(_bot, "queue_meta", None)
        if not isinstance(cur_meta, dict):
            cur_meta = {}
            _bot.queue_meta = cur_meta
        keep_live_meta_keys = pinned_keys | new_since_keys
        preserved_meta = {k: copy.deepcopy(cur_meta[k]) for k in keep_live_meta_keys if k in cur_meta}
        cur_meta.clear()
        for k, m in snap_meta.items():
            if k in queue and k not in keep_live_meta_keys:
                cur_meta[k] = copy.deepcopy(m)
        cur_meta.update(preserved_meta)

        sync_active_queue_uids()
        bump_queue_version()
        restored_count = len(queue)

    if old_next_key is not None:
        cancel_prefetch(target_qid=old_next_key, preserve_ready=True)
    await save2db()

    label = str(snap.get("label") or "bulk operation")
    return await reply_message(
        event,
        f"<b>↩️ Queue Undo Complete</b>\n"
        f"• <b>Reverted:</b> <code>{html_escape(label)}</code>\n"
        f"• <b>Queue Size:</b> <code>{restored_count}</code> item(s)",
        quote=True,
        parse_mode="html",
    )


async def cancel_active_encode_cmd(event, args=None, client=None):
    """Cancel or skip the active Stage 2 FFmpeg job (or Stage 2 download) without aborting Stage 3 uploads.

    Invoked via `/cancel` or `/skip`. To cancel a running Stage 3 upload, use its inline Cancel button.
    """
    import signal as _signal

    from bot.utils.bot_utils import decode, enc_canceller, encode_job as ejob
    from bot.utils.os_utils import s_remove
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.encoders.encode import get_all_active_encoders

    user = event.sender_id
    if not user_is_allowed(user):
        return await try_delete(event)

    active_encs = [
        enc
        for enc in get_all_active_encoders()
        if getattr(enc, "process", None) is not None and enc.process.returncode is None
    ]
    if active_encs:
        cancelled_names: list[str] = []
        for enc in active_encs:
            if getattr(enc, "_is_paused", False):
                try:
                    enc.resume()
                except Exception:
                    pass
            enc_id = getattr(enc, "enc_id", None)
            log_enc_id = getattr(enc, "log_enc_id", None)
            if enc_id:
                enc_canceller()[enc_id] = user
            if log_enc_id:
                enc_canceller()[log_enc_id] = user
            proc = enc.process
            if hasattr(os, "getpgid") and hasattr(os, "killpg"):
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, _signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        proc.kill()
                    except Exception:
                        pass
            else:
                try:
                    proc.kill()
                except Exception:
                    pass
            out_f = getattr(enc, "_output_file", None)
            if out_f:
                s_remove(out_f)
            cancelled_names.append(os.path.basename(str(out_f or getattr(enc, "_input_file", None) or "encode")))

        uw_note = ""
        if upload_pipeline.is_active:
            uw_st = upload_pipeline.get_status()
            uw_nm = uw_st.get("active_name") or "active upload"
            uw_note = (
                f"\n<i>Stage 3 upload (<code>{html_escape(str(uw_nm)[:60])}</code>) "
                f"continues uninterrupted.</i>"
            )
        return await reply_message(
            event,
            f"<b>⏭ Cancelled Stage 2 encode:</b> <code>{html_escape(', '.join(cancelled_names))}</code>{uw_note}",
            quote=True,
            parse_mode="html",
        )

    stage2_id = getattr(ejob, "id", None)
    stage3_active = upload_pipeline.active_context
    stage3_enc_id = stage3_active.enc_id if stage3_active is not None else None
    if stage2_id and stage2_id != stage3_enc_id:
        req_info = decode(stage2_id)
        if req_info and hasattr(req_info[0], "download_error"):
            dl_obj = req_info[0]
            dl_obj.is_cancelled = True
            dl_obj.canceller = user
            return await reply_message(
                event,
                "<b>⏭ Cancelled active Stage 2 download.</b>",
                quote=True,
                parse_mode="html",
            )

    if upload_pipeline.is_active:
        uw_st = upload_pipeline.get_status()
        uw_nm = uw_st.get("active_name") or "encoded file"
        return await reply_message(
            event,
            f"<b>ℹ️ No active Stage 2 encode to cancel.</b>\n"
            f"<i>Stage 3 upload worker is uploading <code>{html_escape(str(uw_nm)[:60])}</code> — "
            f"use its inline ❌ Cancel button to cancel the upload.</i>",
            quote=True,
            parse_mode="html",
        )
    return await reply_message(
        event,
        "<b>ℹ️ No active Stage 2 encode or download to cancel.</b>",
        quote=True,
        parse_mode="html",
    )


# ======================================================================
# P18: Portable UTF-8 JSON Queue & Config Backup (/qexport & /qimport)
# ======================================================================


async def qexport_cmd(event, args, client=None):
    """Export queue, queue_meta, failed_jobs, presets, autorules & settings as versioned UTF-8 JSON (`/qexport`)."""
    import uuid as _uuid
    from datetime import datetime as _dt, timezone as _tz
    from bot.utils.backup_utils import format_backup_export_caption, write_backup_file
    from bot.utils.db_utils import export_portable_backup
    from bot.utils.tg_gate import normalize_parse_mode

    user = event.sender_id
    if not user_is_owner(user):
        return await try_delete(event)

    chat_id = extract_chat_id(event)
    work_dir = os.path.join("temp", f"qexport_{_uuid.uuid4().hex[:8]}")
    try:
        os.makedirs(work_dir, exist_ok=True)
        payload = await export_portable_backup()
        stamp = _dt.now(tz=_tz.utc).strftime("%Y%m%d_%H%M%S")
        out_path = os.path.join(work_dir, f"enc_backup_{stamp}.json")
        write_backup_file(out_path, payload=payload)

        cap_html = format_backup_export_caption(payload)
        cli = client or pyro
        send_kw: dict[str, Any] = {
            "caption": cap_html,
            "parse_mode": normalize_parse_mode("html", is_pyrogram=True),
        }
        try:
            from wzgram.types import ReplyParameters
        except ImportError:
            try:
                from pyrogram.types import ReplyParameters
            except ImportError:
                ReplyParameters = None
        mid = getattr(event, "id", None)
        if ReplyParameters is not None and isinstance(mid, int) and not isinstance(mid, bool) and mid < 2_147_483_647:
            send_kw["reply_parameters"] = ReplyParameters(message_id=mid)

        curr_attempt = 1
        max_retries = 3
        while curr_attempt <= max_retries:
            try:
                async with tg_gate.media_upload_slot():
                    await cli.send_document(chat_id=chat_id, document=out_path, **send_kw)
                break
            except pyro_errors.FloodWait as exc:
                wait_val = float(getattr(exc, "value", 5) or 5)
                await tg_gate.record_flood_wait(wait_val, method="send_document")
                if wait_val > 60.0 or curr_attempt >= max_retries:
                    raise
                await asyncio.sleep(wait_val + 1)
                curr_attempt += 1
    except Exception as exc:
        await logger(exc)
        await reply_message(
            event,
            f"<b>🚨 Queue export failed:</b> <code>{html_escape(str(exc)[:600])}</code>",
            quote=True,
            parse_mode="html",
        )
    finally:
        from bot.utils.os_utils import async_rmtree

        await async_rmtree(work_dir)


_MAX_QIMPORT_BYTES = 25 * 1024 * 1024


async def qimport_cmd(event, args, client=None):
    """Restore queue & config from a replied `/qexport` JSON document or pre-clear snapshot (`/qimport [merge|replace|last|list]`)."""
    from datetime import datetime as _dt, timezone as _tz
    import json as _json
    import uuid as _uuid
    from bot.utils.backup_utils import (
        format_backup_restore_html,
        get_latest_pre_clear_backup,
        list_pre_clear_backups,
        validate_backup_payload,
    )
    from bot.utils.db_utils import import_portable_backup

    user = event.sender_id
    if not user_is_owner(user):
        return await try_delete(event)

    tokens = [t.strip().lower() for t in str(args or "").split() if t.strip()]
    if tokens and tokens[0] in ("list", "backups") and len(tokens) == 1:
        snaps = list_pre_clear_backups()
        if not snaps:
            return await reply_message(
                event,
                "<b>ℹ️ No pre-clear backup snapshots found.</b>",
                quote=True,
                parse_mode="html",
            )
        lines = ["<b>💾 Available Pre-Clear Snapshots (newest first):</b>"]
        for idx, sp in enumerate(snaps, start=1):
            bn = os.path.basename(sp)
            q_cnt_str = "?"
            try:
                with open(sp, "r", encoding="utf-8") as fh:
                    snap_obj = _json.load(fh)
                if isinstance(snap_obj, dict) and isinstance(snap_obj.get("queue"), list):
                    q_cnt_str = str(len(snap_obj["queue"]))
            except Exception:
                pass
            try:
                mt = _dt.fromtimestamp(os.path.getmtime(sp), tz=_tz.utc).strftime("%Y-%m-%d %H:%M UTC")
            except OSError:
                mt = "unknown"
            lines.append(
                f"{idx}. <code>{html_escape(bn)}</code> — <code>{q_cnt_str}</code> job(s) (<i>{mt}</i>)"
            )
        lines.append("\n<i>Restore newest with <code>/qimport last [merge|replace]</code>.</i>")
        return await reply_message(event, "\n".join(lines), quote=True, parse_mode="html")

    if "last" in tokens:
        other_tokens = [t for t in tokens if t != "last"]
        if len(other_tokens) > 1 or (other_tokens and other_tokens[0] not in ("merge", "replace")):
            return await reply_message(
                event,
                "<b>Usage:</b> <code>/qimport last [merge|replace]</code> or <code>/qimport list</code>.",
                quote=True,
                parse_mode="html",
            )
        mode = other_tokens[0] if other_tokens else "merge"
        latest = get_latest_pre_clear_backup()
        if latest is None:
            return await reply_message(
                event,
                "<b>ℹ️ No valid pre-clear backup snapshots found.</b>",
                quote=True,
                parse_mode="html",
            )
        snap_path, parsed = latest
        ok, val_err, _ = validate_backup_payload(parsed)
        if not ok:
            return await reply_message(
                event,
                f"<b>⚠️ Snapshot validation failed:</b> <code>{html_escape(str(val_err))}</code>",
                quote=True,
                parse_mode="html",
            )
        summary = await import_portable_backup(parsed, mode=mode)
        report = format_backup_restore_html(summary) + (
            f"\n• <b>Snapshot:</b> <code>{html_escape(os.path.basename(snap_path))}</code>"
        )
        return await reply_message(event, report, quote=True, parse_mode="html")

    mode = tokens[0] if tokens else "merge"
    if len(tokens) > 1 or mode not in ("merge", "replace"):
        return await reply_message(
            event,
            "<b>Usage:</b> Reply to an exported JSON backup with <code>/qimport merge</code> or <code>/qimport replace</code>, or run <code>/qimport last [merge|replace]</code> / <code>/qimport list</code>.",
            quote=True,
            parse_mode="html",
        )

    if not getattr(event, "is_reply", False):
        return await reply_message(
            event,
            "<b>⚠️ Reply to a <code>/qexport</code> JSON document</b> with <code>/qimport [merge|replace]</code>, or run <code>/qimport last [merge|replace]</code> / <code>/qimport list</code>.",
            quote=True,
            parse_mode="html",
        )

    work_dir = os.path.join("temp", f"qimport_{_uuid.uuid4().hex[:8]}")
    try:
        rep_ev = await event.get_reply_message()
        if rep_ev is None:
            return await reply_message(event, "<b>⚠️ Could not read replied message.</b>", quote=True, parse_mode="html")

        raw_text: Optional[str] = None
        chat_id = extract_chat_id(event)
        cli = client or pyro
        pyro_rep = None
        if chat_id and getattr(rep_ev, "id", None) is not None and hasattr(cli, "get_messages"):
            try:
                pyro_rep = await cli.get_messages(chat_id, int(rep_ev.id))
            except Exception:
                pyro_rep = None

        doc = getattr(pyro_rep, "document", None) if pyro_rep is not None else getattr(rep_ev, "document", None)
        if doc is not None:
            fsize = int(getattr(doc, "file_size", None) or getattr(doc, "size", 0) or 0)
            if fsize > _MAX_QIMPORT_BYTES:
                return await reply_message(
                    event,
                    "<b>⚠️ Backup file exceeds 25 MiB safety limit.</b>",
                    quote=True,
                    parse_mode="html",
                )
            os.makedirs(work_dir, exist_ok=True)
            dl_target = os.path.join(work_dir, "import_backup.json")
            if pyro_rep is not None and hasattr(cli, "download_media"):
                curr_dl_try = 1
                saved_p = None
                while curr_dl_try <= 3:
                    try:
                        async with tg_gate.media_download_slot():
                            saved_p = await cli.download_media(pyro_rep, file_name=dl_target)
                        break
                    except pyro_errors.FloodWait as exc:
                        wait_val = float(getattr(exc, "value", 5) or 5)
                        await tg_gate.record_flood_wait(wait_val, method="download_media")
                        if wait_val > 60.0 or curr_dl_try >= 3:
                            raise
                        await asyncio.sleep(wait_val + 1)
                        curr_dl_try += 1
            elif hasattr(rep_ev, "download_media"):
                saved_p = await rep_ev.download_media(file=dl_target)
            else:
                saved_p = None
            if not saved_p or not os.path.isfile(str(saved_p)):
                return await reply_message(
                    event,
                    "<b>⚠️ Failed to download replied backup document.</b>",
                    quote=True,
                    parse_mode="html",
                )
            with open(str(saved_p), "r", encoding="utf-8") as fh:
                raw_text = fh.read()
        else:
            raw_text = str(getattr(rep_ev, "raw_text", None) or getattr(rep_ev, "text", None) or "").strip()
            if raw_text.startswith("```") and raw_text.endswith("```"):
                inner = raw_text[3:-3].strip()
                if inner.lower().startswith("json"):
                    inner = inner[4:].strip()
                raw_text = inner

        if not raw_text:
            return await reply_message(
                event,
                "<b>⚠️ Replied message contains neither a JSON document nor JSON text.</b>",
                quote=True,
                parse_mode="html",
            )

        try:
            parsed = _json.loads(raw_text)
        except _json.JSONDecodeError as exc:
            return await reply_message(
                event,
                f"<b>⚠️ Invalid UTF-8 JSON:</b> <code>{html_escape(str(exc))}</code>",
                quote=True,
                parse_mode="html",
            )

        ok, val_err, _ = validate_backup_payload(parsed)
        if not ok:
            return await reply_message(
                event,
                f"<b>⚠️ Backup schema validation failed:</b> <code>{html_escape(str(val_err))}</code>",
                quote=True,
                parse_mode="html",
            )

        summary = await import_portable_backup(parsed, mode=mode)
        return await reply_message(
            event,
            format_backup_restore_html(summary),
            quote=True,
            parse_mode="html",
        )
    except Exception as exc:
        await logger(exc)
        return await reply_message(
            event,
            f"<b>🚨 Queue import failed:</b> <code>{html_escape(str(exc)[:600])}</code>",
            quote=True,
            parse_mode="html",
        )
    finally:
        from bot.utils.os_utils import async_rmtree

        await async_rmtree(work_dir)


def _saved_view_matches(expr):
    from bot.utils.queue_query import match_queue_items

    return match_queue_items(
        list(get_queue().items()), _bot.queue_meta, expr,
        active_id=getattr(einfo, "queue_id", None),
        in_flight_qids=_get_in_flight_upload_qids(),
        include_active=False,
    )


async def _queue_views_command(event, user, sub, rest):
    from bot.utils.queue_query import (
        delete_queue_view,
        list_queue_views,
        save_queue_view,
    )

    if not user_is_owner(user):
        return await reply_message(event, "Only the owner can manage saved views.")
    buttons = []
    try:
        if sub == "save":
            name, _, expr = rest.partition(" ")
            save_queue_view(name, expr)
            html = f"Saved <code>{html_escape(name)}</code> ({len(_saved_view_matches(expr))} pending matches)."
        elif sub == "delview":
            html = "View deleted." if delete_queue_view(rest) else "View not found."
        else:
            buttons = [
                [ui_button(f"{name} ({len(_saved_view_matches(expr))})", data=f"qv_open_{name}")]
                for name, expr in list_queue_views().items()
            ]
            html = "<b>Saved queue views</b>" if buttons else "No saved queue views."
    except (ValueError, TypeError, OSError) as exc:
        html = f"Saved view error · {html_escape(str(exc))}"
    return await reply_message(event, html, buttons=buttons, parse_mode="html")


async def saved_queue_view_callback(client, query):
    from bot.utils.queue_query import (
        list_queue_views,
        register_qfilter_token,
        resolve_qfilter_token,
    )

    user, _, _, data = extract_callback_identity(query)
    if not user_is_owner(user):
        return await safe_callback_answer(query, "Only the owner can use saved views.", show_alert=True)
    _, _, tail = data.partition("_")
    action, _, value = tail.partition("_")
    buttons = []
    if action == "open":
        try:
            expr = list_queue_views()[value]
            matches = _saved_view_matches(expr)
        except (KeyError, OSError, ValueError, TypeError):
            return await safe_callback_answer(query, "View unavailable.", show_alert=True)
        token = register_qfilter_token(expr, user, reviewed_ids=[key for _, key, _ in matches])
        rows = "\n".join(html_escape(str(entry[0])[:70]) for _, _, entry in matches[:20])
        html = f"<b>{html_escape(value)}</b> · {len(matches)} matches\n<code>{html_escape(expr)}</code>\n{rows}"
        if matches:
            buttons = [[ui_button(f"Promote {len(matches)}", data=f"qv_top_{token}"),
                        ui_button(f"Remove {len(matches)}", data=f"qv_del_{token}")]]
    elif action in ("top", "del"):
        info = resolve_qfilter_token(value)
        if not info or info["user_id"] != user or "ids" not in info:
            return await safe_callback_answer(query, "View expired. Open it again.", show_alert=True)
        resolve_qfilter_token(value, consume=True)
        _, _, applied = await _execute_bulk_queue_action(
            action, info["expr"], actor_id=user, reviewed_ids=info["ids"],
        )
        html = f"Applied to {applied} · Skipped or gone {len(info['ids']) - applied}"
    else:
        return await safe_callback_answer(query, "Unknown view action.", show_alert=True)
    await safe_callback_answer(query, "Queue view updated.")
    await edit_message(query, html, buttons=buttons, force=True, min_interval=0, parse_mode="html")
