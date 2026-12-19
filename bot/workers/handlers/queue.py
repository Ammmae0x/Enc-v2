import copy
import hashlib
import os
import re
import secrets
import time
import weakref
from collections import OrderedDict
from typing import Any, Optional

from bot import asyncio, dl_pause, errors, itertools, pyro, pyro_errors, queue_lock
from bot.config import _bot
from bot.fun.quips import enquip4
from bot.utils.ani_utils import qparse
from bot.utils.batch_utils import batch_preview, clean_batch
from bot.utils.bot_utils import (
    acquire_pause_lease,
    bot_is_paused,
    check_cmds,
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
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.callback_protocol import (
    build_confirm_keyboard,
    create_confirmation_token,
    extract_callback_identity,
    safe_callback_answer,
)
from bot.utils.db_utils import save2db, save2db_queue_and_batches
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
from bot.utils.queue_utils import (
    bump_queue_version,
    get_queue_msg,
    q_dup_check,
    queue_status,
)
from bot.utils.tg_gate import tg_gate
from bot.utils.ui_utils import expandable_quote, html_escape, ui_button
from bot.workers.downloaders.dl_helpers import get_leech_name, get_torrent

from .queue_backup import qexport_cmd, qimport_cmd
from .queue_bulk import (
    _execute_bulk_queue_action,
    _natural_tokens,
    _parse_leading_num,
    _series_sort_key,
    _sort_key_metric,
    move_queue,
    qbulk_cmd,
    qundo_cmd,
    sort_queue,
)
from .queue_enqueue import (
    _apply_enqueue_autorules,
    _attach_queue_meta,
    _disambiguate_filename,
    _extract_explicit_autorule_fields,
    _extract_media_unique_id,
    _extract_preencode_intel_flags,
    _extract_studio_job_flags,
    _format_age_short,
    _get_in_flight_upload_qids,
    _get_item_priority,
    _insert_queue_item_with_priority,
    _pencode_worker,
    _register_dup_force_token,
    _resolve_preset_flag_name,
    _resolve_priority_flag,
    _resolve_target_size_flag,
    _resolve_tonemap_flag,
    add_multi,
    addqueue,
    dup_force_callback,
    enleech,
    enleech2,
    enqueue_pencode_message,
    enselect,
    ladder_cmd,
    pencode,
    remove_active_queue_uid,
    sync_active_queue_uids,
)
from .queue_views import (
    _queue_views_command,
    _saved_view_matches,
    listqueue,
    listqueuep,
    qfilter_callback,
    qfilter_cmd,
    saved_queue_view_callback,
)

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


_NORM_INLINE_VALUES = frozenset({"auto", "on", "off", "true", "false", "yes", "no", "aac", "opus", "libopus", "stereo", "force"})
_ACRF_INLINE_VALUES = frozenset({"on", "off", "true", "false", "1", "0", "nudge", "skip", "nudge_or_skip", "auto", "both"})


str_esc = string_escape
_pencode_queues = weakref.WeakKeyDictionary()
_pencode_workers = weakref.WeakKeyDictionary()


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

    async def _execute_clear_all(actor_id: int) -> tuple[str, int]:
        cleared_lines: list[str] = []
        cleared_keys = []
        pre_clear_backup_path: str | None = None
        pre_clear_q_snap: dict[Any, Any] | None = None
        pre_clear_qm_snap: dict[Any, Any] | None = None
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
                from bot.utils.backup_utils import (
                    build_backup_payload,
                    save_pre_clear_backup,
                )

                _snap_payload = build_backup_payload(
                    queue=pre_clear_q_snap,
                    queue_meta=pre_clear_qm_snap,
                )
                pre_clear_backup_path, _ = save_pre_clear_backup(payload=_snap_payload)
            except Exception as _bk_exc:
                await logger(_bk_exc)
        def _snapshot_queue_state_locked():
            from bot.workers.auto import transcode as _tc

            return (
                copy.deepcopy(queue),
                copy.deepcopy(getattr(_bot, "queue_meta", None) or {}),
                copy.deepcopy(getattr(_bot, "batch_queue", None) or {}),
                copy.deepcopy(getattr(_bot, "job_map_overrides", None) or {}),
                copy.deepcopy(_tc._job_attempts),
            )

        def _restore_queue_state_locked(snap):
            from bot.workers.auto import transcode as _tc

            q_s, qm_s, b_s, jmo_s, ja_s = snap
            queue.clear()
            queue.update(q_s)
            _bot.queue_meta.clear()
            _bot.queue_meta.update(qm_s)
            _bot.batch_queue.clear()
            _bot.batch_queue.update(b_s)
            _bot.job_map_overrides.clear()
            _bot.job_map_overrides.update(jmo_s)
            _tc._job_attempts.clear()
            _tc._job_attempts.update(ja_s)
            sync_active_queue_uids()
            bump_queue_version()

        persist_failed = False
        async with queue_lock:
            snap_all = _snapshot_queue_state_locked()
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
            if cleared_keys:
                try:
                    ok = await save2db_queue_and_batches()
                except asyncio.CancelledError:
                    _restore_queue_state_locked(snap_all)
                    raise
                except Exception as _sv_exc:
                    _restore_queue_state_locked(snap_all)
                    await logger(_sv_exc)
                    persist_failed = True
                else:
                    if ok is False:
                        _restore_queue_state_locked(snap_all)
                        persist_failed = True
        if persist_failed:
            return "<b>⚠️ Failed to persist queue clear.</b> Queue was rolled back unchanged.", 0, False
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
    def _snap_clear_state():
        from bot.workers.auto import transcode as _tc

        return (
            copy.deepcopy(queue),
            copy.deepcopy(getattr(_bot, "queue_meta", None) or {}),
            copy.deepcopy(getattr(_bot, "batch_queue", None) or {}),
            copy.deepcopy(getattr(_bot, "job_map_overrides", None) or {}),
            copy.deepcopy(_tc._job_attempts),
        )

    def _restore_clear_state(snap):
        from bot.workers.auto import transcode as _tc

        q_s, qm_s, b_s, jmo_s, ja_s = snap
        queue.clear()
        queue.update(q_s)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(qm_s)
        _bot.batch_queue.clear()
        _bot.batch_queue.update(b_s)
        _bot.job_map_overrides.clear()
        _bot.job_map_overrides.update(jmo_s)
        _tc._job_attempts.clear()
        _tc._job_attempts.update(ja_s)
        sync_active_queue_uids()
        bump_queue_version()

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
                    snap_one = _snap_clear_state()
                    queue.pop(key, None)
                    _cleanup_cleared_job_state([key])
                    await clean_batch(key=key)
                    try:
                        saved = await save2db_queue_and_batches()
                    except asyncio.CancelledError:
                        _restore_clear_state(snap_one)
                        raise
                    except Exception as _sv_exc:
                        _restore_clear_state(snap_one)
                        await logger(_sv_exc)
                        err_msg = "`Failed to persist queue removal. Queue unchanged.`"
                    else:
                        if saved is False:
                            _restore_clear_state(snap_one)
                            err_msg = "`Failed to persist queue removal. Queue unchanged.`"
        if err_msg:
            return await event.reply(err_msg)
        return await event.reply(f"`{q_values[0]}` has been removed from queue")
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
                snap_rng = _snap_clear_state()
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
                    cleared_items.append(f"{i}. `{val[0]}`\n")
                    queue.pop(key, None)
                    cleared_keys.append(key)
                _cleanup_cleared_job_state(cleared_keys)
                for key in cleared_keys:
                    await clean_batch(key=key)
                if cleared_keys:
                    try:
                        saved = await save2db_queue_and_batches()
                    except asyncio.CancelledError:
                        _restore_clear_state(snap_rng)
                        raise
                    except Exception as _sv_exc:
                        _restore_clear_state(snap_rng)
                        await logger(_sv_exc)
                        range_err = "`Failed to persist queue removal. Queue unchanged.`"
                    else:
                        if saved is False:
                            _restore_clear_state(snap_rng)
                            range_err = "`Failed to persist queue removal. Queue unchanged.`"
        if range_err:
            return await event.reply(range_err)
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
        cust_fil = cust_v = ""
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
            cust_fil += "".join(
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
        await save2db_queue_and_batches()
        await event.reply("`Edited queued item successfully.`")
    except Exception as e:
        await event.reply(f"An error occurred\n  - {e!s}")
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


async def cancel_active_encode_cmd(event, args=None, client=None):
    """Cancel or skip the active Stage 2 FFmpeg job (or Stage 2 download) without aborting Stage 3 uploads.

    Invoked via `/cancel` or `/skip`. To cancel a running Stage 3 upload, use its inline Cancel button.
    """
    import signal as _signal

    from bot.utils.bot_utils import decode, enc_canceller
    from bot.utils.bot_utils import encode_job as ejob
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




_MAX_QIMPORT_BYTES = 25 * 1024 * 1024


# Public API and compatibility hooks resolved by the extracted modules.
__all__ = [
    "Any",
    "Optional",
    "OrderedDict",
    "_apply_enqueue_autorules",
    "_attach_queue_meta",
    "_disambiguate_filename",
    "_execute_bulk_queue_action",
    "_extract_explicit_autorule_fields",
    "_extract_media_unique_id",
    "_extract_preencode_intel_flags",
    "_extract_studio_job_flags",
    "_format_age_short",
    "_get_in_flight_upload_qids",
    "_get_item_priority",
    "_insert_queue_item_with_priority",
    "_natural_tokens",
    "_parse_leading_num",
    "_pencode_worker",
    "_queue_views_command",
    "_register_dup_force_token",
    "_resolve_preset_flag_name",
    "_resolve_priority_flag",
    "_resolve_target_size_flag",
    "_resolve_tonemap_flag",
    "_saved_view_matches",
    "_series_sort_key",
    "_sort_key_metric",
    "acquire_pause_lease",
    "add_multi",
    "addqueue",
    "asyncio",
    "batch_preview",
    "bot_is_paused",
    "build_confirm_keyboard",
    "bump_queue_version",
    "cancel_active_encode_cmd",
    "check_cmds",
    "clean_batch",
    "clearqueue",
    "copy",
    "create_confirmation_token",
    "dl_pause",
    "dup_force_callback",
    "edit_batch",
    "edit_message",
    "edit_queue",
    "einfo",
    "enleech",
    "enleech2",
    "enqueue_pencode_message",
    "enquip4",
    "enselect",
    "errors",
    "expandable_quote",
    "extract_callback_identity",
    "extract_chat_id",
    "get_args",
    "get_bqueue",
    "get_f",
    "get_filename",
    "get_leech_name",
    "get_preview",
    "get_previewer",
    "get_queue",
    "get_queue_msg",
    "get_torrent",
    "get_v",
    "get_var",
    "hashlib",
    "hbs",
    "html_escape",
    "is_magnet",
    "is_url",
    "is_video_file",
    "itertools",
    "ladder_cmd",
    "listqueue",
    "listqueuep",
    "logger",
    "move_queue",
    "msg_sleep_delete",
    "os",
    "pencode",
    "promote_queue",
    "pyro",
    "pyro_errors",
    "q_dup_check",
    "qbulk_cmd",
    "qexport_cmd",
    "qfilter_callback",
    "qfilter_cmd",
    "qimport_cmd",
    "qparse",
    "queue_dry_run_preview",
    "queue_lock",
    "queue_status",
    "qundo_cmd",
    "re",
    "release_pause_lease",
    "release_pause_lease_now",
    "remove_active_queue_uid",
    "reply_message",
    "safe_callback_answer",
    "save2db",
    "saved_queue_view_callback",
    "sdict",
    "secrets",
    "sort_queue",
    "split_text",
    "str_esc",
    "string_escape",
    "sync_active_queue_uids",
    "tg_gate",
    "time",
    "track_background_task",
    "try_delete",
    "ui_button",
    "user_is_allowed",
    "user_is_owner",
    "valid_range",
    "video_mimetype",
    "weakref",
]
