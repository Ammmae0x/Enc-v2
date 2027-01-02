from __future__ import annotations

import asyncio
from contextlib import nullcontext

from bot import batch_lock
from bot.utils.file_io import file_io
from bot.utils.queue_utils import (
    QUEUE_SAVE_ERROR,
    QueueSnapshot,
    report_cancelled_queue_save,
)

from .queue_enqueue_admission import lookup_active_queue_uid
from .queue_enqueue_collection import (
    _enqueue_yt_collection_items,
    _register_yt_collection_token,
)
from .queue_enqueue_parse import _extract_autosub_flag, _extract_yt_collection_flags


async def _pencode_worker(loop, q: asyncio.Queue):
    from . import queue as facade

    try:
        while True:
            msg = await q.get()
            try:
                await facade.pencode(msg)
            except Exception as exc:
                await facade.logger(exc)
            finally:
                q.task_done()
    except facade.asyncio.CancelledError:
        pass
    finally:
        if facade._pencode_workers.get(loop) is facade.asyncio.current_task():
            facade._pencode_workers.pop(loop, None)


PENCODE_PENDING_LIMIT = 32


def enqueue_pencode_message(message) -> bool:
    """Enqueue an incoming Pyro media message for ordered background queuing without blocking HandlerTasks."""
    from . import queue as facade

    loop = facade.asyncio.get_running_loop()
    q = facade._pencode_queues.get(loop)
    if q is None:
        q = facade.asyncio.Queue(maxsize=PENCODE_PENDING_LIMIT)
        facade._pencode_queues[loop] = q
    try:
        q.put_nowait(message)
    except asyncio.QueueFull:
        return False
    worker = facade._pencode_workers.get(loop)
    if worker is None or worker.done():
        facade._pencode_workers[loop] = facade.track_background_task(
            facade._pencode_worker(loop, q),
            name="pencode_fifo_worker",
        )
    return True


def _available_link_qid(queue, chat_id, source_id, command_id):
    """Allocate under queue_lock, preserving the source ID when still available."""
    import secrets

    from bot.config import _bot
    from bot.utils.queue_utils import get_protected_qids

    active = get_protected_qids(queue)
    qid = (chat_id, source_id)
    while qid in queue or qid in active or qid in _bot.batch_queue:
        if qid[1] == source_id and source_id != command_id:
            qid = (chat_id, f"{source_id}_{command_id}")
        else:
            qid = (chat_id, f"{source_id}_{secrets.token_hex(6)}")
    return qid


async def enleech(event, args: str, client, direct=False, *, force_dup: bool = False):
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
    from . import queue as facade

    chat_id = event.chat_id
    user_id = event.sender_id
    if not (facade.user_is_allowed(user_id) or direct):
        return

    async def _fail_reply(msg):
        res = await event.reply(msg)
        return False if direct else res

    _arg_tokens = str(args or "").split()
    yt_requested = "-yt" in _arg_tokens
    has_collection_flags = any(
        tok.lower().split("=", 1)[0] in ("--limit", "-limit", "--start", "-start", "--end", "-end", "--order", "-order")
        for tok in _arg_tokens
    )
    yt_height = None
    yt_limit = yt_start = yt_end = None
    yt_order = "as-listed"
    yt_skip_preview = False
    if not facade._bot.sas and not yt_requested:
        from bot.utils import media_registry

        looks_yt = any(
            tok.lower().startswith(("http://", "https://"))
            and (media_registry.is_known_extractor_url(tok) or media_registry.is_manifest_url(tok))
            for tok in _arg_tokens
        )
        if not looks_yt:
            return await _fail_reply(
                "⚠️ **Direct link and torrent processing is currently disabled on this backend.**\n"
                "Please upload or forward media files directly."
            )
    anilist = True
    cust_fil = cust_v = ""
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    tonemap_flag = None
    autocrop_flag = None
    norm_flag = None
    hardsub_flag = None
    autosub_flag = None
    sa_flag = None
    acrf_flag = None
    spoiler_flag = None
    wm_flag = None
    priority_val = 1
    explicit_ar_fields: set[str] = set()
    mode = "None"
    o_args = None
    queue = facade.get_queue()
    or_event = event
    topic_id = None
    invalid_msg = "`Invalid torrent/direct link`"
    no_uri_msg = (
        "`uhm you need to reply to or send command alongside a uri/direct link`"
    )
    no_dl_spt_msg = "`File to download is…\neither not a video\nor is a batch torrent which is currently not supported.`"
    explicit_q = None
    if args:
        o_args = args
        args, norm_flag, hardsub_flag, studio_err = facade._extract_studio_job_flags(
            args
        )
        if studio_err:
            return await _fail_reply(studio_err)
        args, autosub_flag, autosub_err = _extract_autosub_flag(args)
        if autosub_err:
            return await _fail_reply(autosub_err)
        args, sa_flag, acrf_flag, intel_err = facade._extract_preencode_intel_flags(
            args
        )
        if intel_err:
            return await _fail_reply(intel_err)
        if yt_requested or has_collection_flags:
            args, yt_limit, yt_start, yt_end, yt_order, yt_skip_preview, yt_flag_err = (
                _extract_yt_collection_flags(args)
            )
            if yt_flag_err:
                return await _fail_reply(yt_flag_err)
        flag, args = facade.get_args(
            ["-yt", "store_true"],
            "-q",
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
        explicit_q = getattr(flag, "q", None)
        if yt_requested:
            yt_height = explicit_q or getattr(
                facade._bot, "ytdlp_default_quality", "best"
            )
        if flag.rm or flag.tc or flag.tf:
            cust_fil = flag.rm or "disabled__"
            cust_fil += "".join(f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc])
        else:
            cust_fil = facade.str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        if flag.n:
            from bot.utils import media_naming

            force_name = media_naming.sanitize_explicit_rename(flag.n, default_ext="") or flag.n
        else:
            force_name = None
        preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
        if pre_err:
            return await _fail_reply(pre_err)
        target_size_bytes, target_size_label, t_err = facade._resolve_target_size_flag(
            flag
        )
        if t_err:
            return await _fail_reply(t_err)
        priority_val, pri_err = facade._resolve_priority_flag(flag)
        if pri_err:
            return await _fail_reply(pri_err)
        tonemap_flag, tm_err = facade._resolve_tonemap_flag(flag)
        if tm_err:
            return await _fail_reply(tm_err)
        if getattr(flag, "autocrop", False):
            autocrop_flag = True
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
        explicit_ar_fields = facade._extract_explicit_autorule_fields(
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
                return await facade.addqueue(event, o_args, client)
            if args and yt_requested:
                return await event.reply("Reply with /l -yt [-q best|1080|720] [--limit N] to one media/playlist/profile URL.")
            if args:
                if not args.isdigit():
                    return await event.reply(
                        f"**Yeah No.**\n`Error: expected a number but received '{args}'.`"
                    )
                args = int(args)
                msg = None
                for _none, _id in zip(
                    range(args), facade.itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            "Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await facade.release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    if not (facade.is_url(uri) or facade.is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    file = await facade.get_leech_name(uri)
                    if file.error:
                        await event2.reply(f"`{file.error}`")
                        await facade.asyncio.sleep(10)
                        continue
                    if not facade.is_video_file(file.name):
                        await event2.reply(no_dl_spt_msg)
                        await facade.asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with (
                        report_cancelled_queue_save(lambda: event2.reply(QUEUE_SAVE_ERROR)),
                        facade.queue_lock,
                    ):
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                        if not already_in_queue:
                            if pause_token is None:
                                pause_token = facade.acquire_pause_lease(
                                    facade.dl_pause
                                )
                            _l_qid = _available_link_qid(queue, chat_id, event2.id, or_event.id)
                            _l_entry = [
                                file.name,
                                (user_id, None),
                                (
                                    cust_v or facade.get_v(),
                                    cust_fil or await file_io(facade.get_f),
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
                            ) = facade._apply_enqueue_autorules(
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
                            before = QueueSnapshot()
                            facade._attach_queue_meta(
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
                                auto_sub_mode=autosub_flag,
                                autorule_actions=_ar_actions,
                                source_chat_id=chat_id,
                                explicit_fields=explicit_ar_fields,
                            )
                            l_pos = facade._insert_queue_item_with_priority(
                                queue,
                                _l_qid,
                                _l_entry,
                                _eff_pri,
                                facade._bot.queue_meta,
                            )
                            saved = await before.persist(facade.save2db)
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await facade.asyncio.sleep(5)
                        continue
                    if not saved:
                        return await event2.reply(QUEUE_SAVE_ERROR)

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{l_pos}`\n`Please Wait , Encode will start soon`",
                    )
                    await facade.asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    facade.track_background_task(
                        facade.listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await facade.release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await _fail_reply(no_uri_msg)
        if not (facade.is_url(uri) or facade.is_magnet(uri)):
            return await _fail_reply(invalid_msg)
        if not yt_requested and not facade.is_magnet(uri) and facade.is_url(uri):
            from bot.web.intake import detect_url_intake_mode
            from bot.web.ops import APIError as _IntakeAPIError

            try:
                _detected = await detect_url_intake_mode(uri)
            except _IntakeAPIError as _ssrf_err:
                return await _fail_reply(str(_ssrf_err))
            if _detected.get("yt") or has_collection_flags:
                yt_requested = True
                yt_height = explicit_q or getattr(
                    facade._bot, "ytdlp_default_quality", "best"
                )
        if yt_requested:
            from types import SimpleNamespace

            from bot.utils.ytdlp_utils import (
                dedup_url_key,
                extract_collection,
                looks_like_collection_url,
                normalize_media_url,
                partition_duplicates,
                validate,
            )
            from bot.web.ops import APIError
            try:
                uri, yt_height = await validate(uri, yt_height)
            except (ValueError, APIError) as error:
                return await _fail_reply(str(error))
            want_collection = bool(
                yt_limit is not None
                or yt_start is not None
                or yt_end is not None
                or yt_order != "as-listed"
                or looks_like_collection_url(uri)
            )
            if want_collection:
                try:
                    extracted = await extract_collection(
                        uri,
                        max_items=yt_limit,
                        start=yt_start,
                        end=yt_end,
                        order=yt_order,
                    )
                except (ValueError, RuntimeError, APIError) as error:
                    return await _fail_reply(str(error))
                from bot.utils.history_utils import history_records_for_dedup
                from bot.utils.ytdlp_utils import configured_url_dedup_scope

                hist = getattr(facade._bot, "encode_history", None)
                seen_ids = hist.get("seen_unique_ids") if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict) else {}
                hist_records = history_records_for_dedup()
                async with facade.queue_lock:
                    fresh, skipped = partition_duplicates(
                        extracted["items"],
                        queue,
                        facade._bot.queue_meta,
                        seen_ids,
                        hist_records,
                        scope=configured_url_dedup_scope(),
                    )
                if not fresh:
                    return await facade.reply_message(
                        event,
                        f"<b>No new videos to enqueue.</b>\n"
                        f"Detected: <code>{extracted['total_discovered']}</code> · "
                        f"Skipped duplicates: <code>{len(skipped)}</code>",
                        parse_mode="html",
                    )
                options = {
                    "yt_height": yt_height,
                    "collection_title": extracted.get("title") if extracted["kind"] != "single" else "",
                    "cust_v": cust_v,
                    "cust_fil": cust_fil,
                    "mode": mode,
                    "force_name": force_name if len(fresh) == 1 else None,
                    "anilist": anilist,
                    "preset_name": preset_name,
                    "target_size_bytes": target_size_bytes,
                    "target_size_label": target_size_label,
                    "spoiler_flag": spoiler_flag,
                    "wm_flag": wm_flag,
                    "priority_val": priority_val,
                    "tonemap_flag": tonemap_flag,
                    "autocrop_flag": autocrop_flag,
                    "norm_flag": norm_flag,
                    "hardsub_flag": hardsub_flag,
                    "autosub_flag": autosub_flag,
                    "sa_flag": sa_flag,
                    "acrf_flag": acrf_flag,
                    "explicit_ar_fields": list(explicit_ar_fields),
                }
                trunc_hint = " (item limit reached)" if extracted.get("truncated") else ""
                if len(fresh) == 1 or yt_skip_preview or direct:
                    added_n, dup_n, saved = await _enqueue_yt_collection_items(
                        fresh,
                        chat_id=chat_id,
                        user_id=user_id,
                        base_msg_id=event.id,
                        options=options,
                    )
                    if not saved:
                        return await _fail_reply(QUEUE_SAVE_ERROR)
                    total_skip = len(skipped) + dup_n
                    return await facade.reply_message(
                        event,
                        f"<b>✅ Enqueued {added_n} video(s)</b> from "
                        f"<code>{facade.html_escape(extracted.get('title') or extracted['kind'])}</code>\n"
                        f"• Discovered: <code>{extracted['total_discovered']}</code>{trunc_hint}\n"
                        f"• Quality: <code>{facade.html_escape(str(yt_height))}</code> · "
                        f"Skipped duplicates: <code>{total_skip}</code>",
                        parse_mode="html",
                    )
                try:
                    tok = _register_yt_collection_token(
                        chat_id=chat_id,
                        sender_id=user_id,
                        base_msg_id=event.id,
                        items=fresh,
                        options=options,
                        title=extracted.get("title") or extracted["kind"],
                        kind=extracted["kind"],
                        total_discovered=extracted["total_discovered"],
                        skipped_dups=len(skipped),
                    )
                except ValueError as exc:
                    return await _fail_reply(str(exc))
                sample_lines = "\n".join(
                    f"  {i + 1}. <code>{facade.html_escape(str(it.get('title') or 'Untitled')[:60])}</code>"
                    for i, it in enumerate(fresh[:3])
                )
                btns = [
                    [
                        facade.ui_button(
                            f"Enqueue All ({len(fresh)})",
                            data=f"ytc_all_{tok}",
                            style="primary",
                        )
                    ]
                ]
                if len(fresh) > 10:
                    btns[0].append(
                        facade.ui_button("First 10", data=f"ytc_10_{tok}")
                    )
                btns.append(
                    [facade.ui_button("Cancel", data=f"ytc_no_{tok}", style="danger")]
                )
                safe_title = facade.html_escape(str(extracted.get("title") or "Collection")[:160])
                preview_html = (
                    f"<b>📥 {facade.html_escape(extracted['kind'].title())} Detected</b>\n"
                    f"<b>{safe_title}</b>\n"
                    f"• Discovered: <code>{extracted['total_discovered']}</code>{trunc_hint}\n"
                    f"• Skipped duplicates: <code>{len(skipped)}</code>\n"
                    f"• Ready to queue (lazy): <code>{len(fresh)}</code> · "
                    f"Quality: <code>{facade.html_escape(str(yt_height))}</code>\n"
                    f"{sample_lines}"
                )[:3900]
                return await facade.reply_message(
                    event,
                    preview_html,
                    buttons=btns,
                    parse_mode="html",
                )
            from bot.utils import media_naming

            rss_title = getattr(event, "_rss_entry_title", None)
            prov_name, name_is_provisional = media_naming.derive_provisional_filename(
                uri,
                known_title=str(rss_title).strip() if rss_title else None,
                ext=".mkv",
                prefer_direct_leaf=False,
            )
            file = SimpleNamespace(name=prov_name, error=None)
        else:
            file = await facade.get_leech_name(uri)
            name_is_provisional = False
            rss_title = getattr(event, "_rss_entry_title", None)
            if not getattr(file, "error", None) and rss_title:
                from bot.utils import media_naming

                if media_naming.is_provisional_name(getattr(file, "name", "")):
                    upgraded, prov_flag = media_naming.derive_provisional_filename(
                        uri,
                        known_title=str(rss_title).strip(),
                        ext=".mkv",
                        prefer_direct_leaf=False,
                    )
                    file.name = upgraded
                    name_is_provisional = prov_flag
            elif not getattr(file, "error", None):
                from bot.utils import media_naming

                name_is_provisional = media_naming.is_provisional_name(getattr(file, "name", ""))
        if file.error:
            return await _fail_reply(f"`{file.error}`")
        if not facade.is_video_file(file.name):
            return await _fail_reply(no_dl_spt_msg)
        from bot.utils.history_utils import history_records_for_dedup
        from bot.utils.ytdlp_utils import (
            collect_existing_dedup_keys,
            configured_url_dedup_scope,
            dedup_url_key,
            entry_dedup_keys,
            normalize_media_url,
        )

        already_in_queue = False
        already_duplicate_url = False
        is_http_url = isinstance(uri, str) and uri.lower().startswith(("http://", "https://"))
        yt_norm_url = normalize_media_url(uri) if yt_requested else ""
        url_uid = dedup_url_key(uri) if is_http_url else ""
        seen_ids: dict[str, object] = {}
        hist_records = ()
        if not force_dup and url_uid:
            hist = getattr(facade._bot, "encode_history", None)
            seen_ids = (
                hist.get("seen_unique_ids")
                if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict)
                else {}
            )
            hist_records = history_records_for_dedup()
        async with (
            report_cancelled_queue_save(lambda: event.reply(QUEUE_SAVE_ERROR)),
            facade.queue_lock,
        ):
            if not force_dup and url_uid:
                existing_keys = collect_existing_dedup_keys(
                    queue=queue,
                    queue_meta=facade._bot.queue_meta,
                    history_seen=seen_ids,
                    history_records=hist_records,
                    scope=configured_url_dedup_scope(),
                )
                cand_keys = entry_dedup_keys(
                    {"url": uri, "webpage_url": uri, "file_unique_id": url_uid}
                )
                if cand_keys & existing_keys:
                    already_duplicate_url = True
            existing_names = {
                str(item[0]) for item in queue.values() if isinstance(item, (list, tuple)) and item
            }
            if not already_duplicate_url and not yt_requested and file.name in existing_names:
                already_in_queue = True
            elif not already_duplicate_url and yt_requested and file.name in existing_names:
                from bot.utils import media_naming

                stem_p, ext_p = facade.os.path.splitext(file.name)
                file.name = media_naming.disambiguate_filename(stem_p, ext_p or ".mkv", existing_names)
            if not already_in_queue and not already_duplicate_url:
                _l_qid = _available_link_qid(queue, chat_id, event.id, or_event.id)
                _l_entry = [
                    file.name,
                    (user_id, None),
                    (
                        cust_v or facade.get_v(),
                        cust_fil or await file_io(facade.get_f),
                        ("yt-dlp" if yt_requested else "aria2", mode),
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
                ) = facade._apply_enqueue_autorules(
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
                before = QueueSnapshot()
                facade._attach_queue_meta(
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
                    auto_sub_mode=autosub_flag,
                    autorule_actions=_ar_actions,
                    source_chat_id=chat_id,
                    explicit_fields=explicit_ar_fields,
                    **({"file_unique_id": url_uid} if url_uid else {}),
                    **({"force_dup": True} if force_dup else {}),
                )
                if yt_requested:
                    _qm = facade._bot.queue_meta.setdefault(_l_qid, {})
                    _qm["yt_height"] = yt_height
                    if yt_norm_url:
                        _qm["yt_url"] = yt_norm_url
                if name_is_provisional and not force_name:
                    _qm = facade._bot.queue_meta.setdefault(_l_qid, {})
                    _qm["name_provisional"] = True
                if rss_title:
                    _qm = facade._bot.queue_meta.setdefault(_l_qid, {})
                    _qm.setdefault("yt_title", str(rss_title).strip()[:200])
                l_pos = facade._insert_queue_item_with_priority(
                    queue, _l_qid, _l_entry, _eff_pri, facade._bot.queue_meta
                )
                saved = await before.persist(facade.save2db)
        if already_duplicate_url:
            return await event.reply("**Duplicate URL skipped — already in queue or history.**")
        if already_in_queue:
            return await event.reply("**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**")
        if not saved:
            return await _fail_reply(QUEUE_SAVE_ERROR)
        if len(queue) > 1 or facade.bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{l_pos}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                facade.track_background_task(
                    facade.listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await facade.logger(e)
        facade.release_pause_lease_now(pause_token)
        return await _fail_reply(f"An error Occurred:\n - {e}")
    finally:
        facade.release_pause_lease_now(pause_token)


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
    from . import queue as facade

    chat_id = event.chat_id
    user_id = event.sender_id
    if not (facade.user_is_allowed(user_id) or direct):
        return

    async def _fail_reply(msg):
        res = await event.reply(msg)
        return False if direct else res

    if not facade._bot.sqs:
        return await _fail_reply(
            "⚠️ **Torrent processing (qBittorrent) is currently disabled on this backend.**\n"
            "Please upload or forward media files directly."
        )
    anilist = True
    cust_fil = cust_v = flag = ""
    force_name = None
    preset_name = None
    target_size_bytes = None
    target_size_label = None
    tonemap_flag = None
    autocrop_flag = None
    norm_flag = None
    hardsub_flag = None
    autosub_flag = None
    sa_flag = None
    acrf_flag = None
    spoiler_flag = None
    wm_flag = None
    priority_val = 1
    explicit_ar_fields: set[str] = set()
    queue = facade.get_queue()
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
        args, norm_flag, hardsub_flag, studio_err = facade._extract_studio_job_flags(
            args
        )
        if studio_err:
            return await _fail_reply(studio_err)
        args, autosub_flag, autosub_err = _extract_autosub_flag(args)
        if autosub_err:
            return await _fail_reply(autosub_err)
        args, sa_flag, acrf_flag, intel_err = facade._extract_preencode_intel_flags(
            args
        )
        if intel_err:
            return await _fail_reply(intel_err)
        flag, args = facade.get_args(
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
            cust_fil += "".join(f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc])
        else:
            cust_fil = facade.str_esc(flag.f)
        anilist = flag.da
        cust_v = flag.v
        force_name = flag.n
        preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
        if pre_err:
            return await _fail_reply(pre_err)
        target_size_bytes, target_size_label, t_err = facade._resolve_target_size_flag(
            flag
        )
        if t_err:
            return await _fail_reply(t_err)
        priority_val, pri_err = facade._resolve_priority_flag(flag)
        if pri_err:
            return await _fail_reply(pri_err)
        tonemap_flag, tm_err = facade._resolve_tonemap_flag(flag)
        if tm_err:
            return await _fail_reply(tm_err)
        if getattr(flag, "autocrop", False):
            autocrop_flag = True
        if getattr(flag, "spoiler", False):
            spoiler_flag = True
        if getattr(flag, "wm", False):
            wm_flag = True
        explicit_ar_fields = facade._extract_explicit_autorule_fields(
            flag, norm=norm_flag, hardsub=hardsub_flag
        )
        if flag.s and not flag.s.isdigit():
            return await _fail_reply("`Value for '-s' arg has to be digit.`")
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
                    range(args), facade.itertools.count(start=rep_event.id)
                ):
                    event2 = await client.get_messages(event.chat_id, _id)
                    if not event2 or getattr(event2, "empty", False):
                        await event.reply(
                            "Resend uri links and try replying the first with /l or /leech again"
                        )
                        return await facade.release_pause_lease(pause_token, delay=5)
                    uri = event2.text
                    if not uri:
                        await event.reply(no_uri_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    if not (facade.is_url(uri) or facade.is_magnet(uri)):
                        await event2.reply(invalid_msg)
                        return await facade.release_pause_lease(pause_token, delay=5)
                    file = await facade.get_torrent(uri)
                    if file.error:
                        await event2.reply(file.error)
                        await facade.asyncio.sleep(10)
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
                            await facade.asyncio.sleep(5)
                            continue
                        if not facade.is_video_file(file.file_list[ind]):
                            await event2.reply("'-s': " + no_fl_spt_msg)
                            await facade.asyncio.sleep(5)
                            continue
                        item_mode = f"Select. {flag.s}"
                        file.name = flag.d or (file.file_list[ind].split("/"))[-1]
                    elif file.count > 1:
                        await event2.reply(no_bt_spt_msg)
                        await facade.asyncio.sleep(3)
                        continue
                    elif not facade.is_video_file(file.name):
                        await event2.reply(no_fl_spt_msg)
                        await facade.asyncio.sleep(5)
                        continue
                    already_in_queue = False
                    async with facade.queue_lock:
                        for item in queue.values():
                            if file.name in item:
                                already_in_queue = True
                                break
                    if already_in_queue:
                        await event2.reply(
                            "**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**",
                        )
                        await facade.asyncio.sleep(5)
                        continue
                    batch_entry = None
                    if file.count > 1 and (flag.b and flag.y):
                        batch_entry = await facade.batch_preview(
                            event2,
                            file,
                            chat_id,
                            event2.id,
                            cust_v or facade.get_v(),
                            cust_fil or await file_io(facade.get_f),
                            user=user_id,
                            select_all=flag.y,
                            defer_save=True,
                        )
                        if not batch_entry:
                            await event2.reply(
                                "'-b': `Not added to queue due to unknown error!`"
                            )
                            await facade.asyncio.sleep(5)
                            continue
                    async with (
                        report_cancelled_queue_save(lambda: event2.reply(QUEUE_SAVE_ERROR)),
                        facade.queue_lock,
                        (batch_lock if batch_entry else nullcontext()),
                    ):
                        # A concurrent enqueue may have completed during batch preview.
                        already_in_queue = any(file.name in item for item in queue.values())
                        if not already_in_queue:
                            if pause_token is None:
                                pause_token = facade.acquire_pause_lease(facade.dl_pause)
                            _ql_qid = _available_link_qid(queue, chat_id, event2.id, or_event.id)
                            _ql_entry = [
                                file.name,
                                (user_id, None),
                                (
                                    cust_v or facade.get_v(),
                                    cust_fil or await file_io(facade.get_f),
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
                            ) = facade._apply_enqueue_autorules(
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
                            before = QueueSnapshot(batches=bool(batch_entry))
                            facade._attach_queue_meta(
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
                                auto_sub_mode=autosub_flag,
                                smart_audio=sa_flag,
                                adaptive_crf=acrf_flag,
                                autorule_actions=_ar_actions,
                                source_chat_id=chat_id,
                                explicit_fields=explicit_ar_fields,
                            )
                            ql_pos = facade._insert_queue_item_with_priority(
                                queue, _ql_qid, _ql_entry, _eff_pri, facade._bot.queue_meta
                            )
                            if batch_entry:
                                facade._bot.batch_queue[_ql_qid] = batch_entry
                            save = facade.save2db_queue_and_batches if batch_entry else facade.save2db
                            saved = await before.persist(save)
                    if already_in_queue:
                        await event2.reply("**THIS LINK HAS ALREADY BEEN ADDED TO QUEUE**")
                        await facade.asyncio.sleep(5)
                        continue
                    if not saved:
                        return await event2.reply(QUEUE_SAVE_ERROR)

                    msg = await event2.reply(
                        f"**Link added to queue ⏰, POS:** `{ql_pos}`\n`Please Wait , Encode will start soon`",
                    )
                    await facade.asyncio.sleep(5)
                if len(queue) > 1 and msg:
                    facade.track_background_task(
                        facade.listqueue(msg, None, event.client, False),
                        name="listqueue",
                    )
                return await facade.release_pause_lease(pause_token)
            else:
                uri = rep_event.text
                event = rep_event
        else:
            uri = args

        if not uri:
            return await _fail_reply(no_uri_msg)
        if not (facade.is_url(uri) or facade.is_magnet(uri)):
            return await _fail_reply(invalid_msg)
        file = await facade.get_torrent(uri)
        if file.error:
            return await _fail_reply(f"`{file.error}`")
        if flag and flag.b and file.count > 1:
            file.name = flag.d or file.name
            mode = "Batch."
            force_name = None
        elif flag and flag.s and file.count > 1:
            if (ind := int(flag.s)) > (file.count - 1):
                return await _fail_reply(
                    f"'-s': `{flag.s} is more than last file_id :- {file.count - 1}\n"
                    f"Total files in folder :- {file.count}`"
                )
            if not facade.is_video_file(file.file_list[ind]):
                return await _fail_reply("'-s': " + no_fl_spt_msg)
            mode = f"Select. {flag.s}"
            file.name = flag.d or (file.file_list[ind].split("/"))[-1]
        elif file.count > 1:
            return await _fail_reply(no_bt_spt_msg)
        elif not facade.is_video_file(file.name):
            return await _fail_reply(no_fl_spt_msg)
        already_in_queue = False
        async with facade.queue_lock:
            for item in queue.values():
                if file.name in item:
                    already_in_queue = True
                    break
        if already_in_queue:
            return await event.reply("**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**")
        batch_entry = None
        if file.count > 1 and (flag and flag.b):
            batch_entry = await facade.batch_preview(
                event,
                file,
                chat_id,
                event.id,
                cust_v or facade.get_v(),
                cust_fil or await file_io(facade.get_f),
                user=user_id,
                select_all=flag.y,
                defer_save=True,
            )
            if not batch_entry:
                res = await or_event.delete()
                return False if direct else res
        async with (
            report_cancelled_queue_save(lambda: event.reply(QUEUE_SAVE_ERROR)),
            facade.queue_lock,
            (batch_lock if batch_entry else nullcontext()),
        ):
            # A concurrent enqueue may have completed during batch preview.
            already_in_queue = any(file.name in item for item in queue.values())
            if not already_in_queue:
                _ql_qid = _available_link_qid(queue, chat_id, event.id, or_event.id)
                _ql_entry = [
                    file.name,
                    (user_id, None),
                    (
                        cust_v or facade.get_v(),
                        cust_fil or await file_io(facade.get_f),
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
                ) = facade._apply_enqueue_autorules(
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
                before = QueueSnapshot(batches=bool(batch_entry))
                facade._attach_queue_meta(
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
                    auto_sub_mode=autosub_flag,
                    smart_audio=sa_flag,
                    adaptive_crf=acrf_flag,
                    autorule_actions=_ar_actions,
                    source_chat_id=chat_id,
                    explicit_fields=explicit_ar_fields,
                )
                ql_pos = facade._insert_queue_item_with_priority(
                    queue, _ql_qid, _ql_entry, _eff_pri, facade._bot.queue_meta
                )
                if batch_entry:
                    facade._bot.batch_queue[_ql_qid] = batch_entry
                save = facade.save2db_queue_and_batches if batch_entry else facade.save2db
                saved = await before.persist(save)
        if already_in_queue:
            return await _fail_reply("**THIS TORRENT HAS ALREADY BEEN ADDED TO QUEUE**")
        if not saved:
            return await _fail_reply(QUEUE_SAVE_ERROR)
        if len(queue) > 1 or facade.bot_is_paused():
            msg = await event.reply(
                f"**Torrent added To Queue ⏰, POS:** `{ql_pos}`\n`Please Wait , Encode will start soon`"
            )
            if len(queue) > 1:
                facade.track_background_task(
                    facade.listqueue(msg, None, event.client, False),
                    name="listqueue",
                )
    except Exception as e:
        await facade.logger(e)
        facade.release_pause_lease_now(pause_token)
        return await _fail_reply(f"An error Occurred.\n - {e}")
    finally:
        facade.release_pause_lease_now(pause_token)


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
    from . import queue as facade

    user = event.sender_id
    if not (facade.user_is_owner(user) or user == facade.get_previewer()):
        return await facade.try_delete(event)
    preview_list = facade.get_preview(list=True)
    preview_queue = facade.get_preview()
    if not preview_list:
        return await event.reply("`Nothing to Select.`")
    try:
        flag, args = facade.get_args(
            "-e", "-d", "--all", to_parse=args, get_unknown=True
        )
        if not (flag.d or flag.e or flag.all):
            return await event.reply(f"`{facade.enselect.__doc__}`")
        err = ""
        msg = ""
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
            await facade.asyncio.sleep(10)
            await reply.delete()
            return await facade.try_delete(event)
        if flag.e:
            if facade.valid_range(flag.e):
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
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{facade.sdict.get(v)}'"
                    msg += "\n\n"
            msg += "\n"
        if flag.d:
            if facade.valid_range(flag.d):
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
                    msg += f"{i} - `{preview_list[i].split('/')[-1]}`\n    **Changed from:** '{facade.sdict.get(v)}'"
                    msg += "\n\n"
        if err:
            msg += "\n**Errors:**\n"
            msg += err

        replies = []
        for msg_ in await facade.split_text(msg):
            reply = await event.reply(msg_)
            replies.append(reply)
        await facade.asyncio.sleep(10)
        for reply in replies:
            await facade.try_delete(reply)
        await facade.try_delete(event)
    except Exception as exc:
        await facade.logger(exc)


async def pencode(
    message, args=None, sender_id=None, flag=None, *, force_dup: bool = False,
    track_map: list[str] | None = None,
):
    from . import queue as facade

    try:
        if not (message.from_user or sender_id):
            await facade.msg_sleep_delete(message, f"`{facade.enquip4()}`", time=20)
            return False
        chat_id = facade.extract_chat_id(message)
        if not chat_id:
            return False
        sender_id = sender_id or message.from_user.id
        if sender_id != chat_id and not facade.get_var("groupenc"):
            await facade.msg_sleep_delete(
                message,
                "**Pm me with files to encode instead\nOR\nSend** `/groupenc on` **to turn on group encoding!**\n__This message will self destruct in 10 seconds__",
            )
            return False
        if not (facade.user_is_allowed(chat_id) or facade.user_is_allowed(sender_id)):
            await message.delete()
            return False
        if message.document:
            if message.document.mime_type not in facade.video_mimetype:
                return False
        xxx = None
        if facade.get_queue() or facade.bot_is_paused():
            xxx = await facade.tg_gate.send_status_message(
                chat_id, message, "`Adding To Queue`", max_wait=2.0
            )
        raw_name = facade.get_filename(message)
        name = raw_name
        file_uid = facade._extract_media_unique_id(message)
        is_duplicate = False
        dup_card_html = None
        dup_card_html = None
        dup_buttons = None
        queue_pos = -1
        priority_val = 1
        qid = (chat_id, message.id)
        anilist = True
        cust_fil = cust_v = ""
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
        autosub_flag = None
        sa_flag = None
        acrf_flag = None
        uri = None
        if args:
            if not flag:
                args, norm_flag, hardsub_flag, studio_err = (
                    facade._extract_studio_job_flags(args)
                )
                if studio_err:
                    if xxx:
                        await facade.edit_message(
                            xxx, studio_err, force=True, min_interval=0.0
                        )
                    else:
                        await facade.reply_message(message, studio_err, quote=True)
                    return False
                args, autosub_flag, autosub_err = _extract_autosub_flag(args)
                if autosub_err:
                    if xxx:
                        await facade.edit_message(
                            xxx, autosub_err, force=True, min_interval=0.0
                        )
                    else:
                        await facade.reply_message(message, autosub_err, quote=True)
                    return False
                args, sa_flag, acrf_flag, intel_err = (
                    facade._extract_preencode_intel_flags(args)
                )
                if intel_err:
                    if xxx:
                        await facade.edit_message(
                            xxx, intel_err, force=True, min_interval=0.0
                        )
                    else:
                        await facade.reply_message(message, intel_err, quote=True)
                    return False
                flag, args = facade.get_args(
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
                    flag._norm_flag = norm_flag
                    flag._hardsub_flag = hardsub_flag
                    flag._autosub_flag = autosub_flag
                    flag._sa_flag = sa_flag
                    flag._acrf_flag = acrf_flag
                except Exception:
                    pass
            else:
                norm_flag = getattr(flag, "_norm_flag", None)
                hardsub_flag = getattr(flag, "_hardsub_flag", None)
                autosub_flag = getattr(flag, "_autosub_flag", None)
                sa_flag = getattr(flag, "_sa_flag", None)
                acrf_flag = getattr(flag, "_acrf_flag", None)
            if flag.rm or flag.tc or flag.tf:
                cust_fil = flag.rm or "disabled__"
                cust_fil += "".join(
                    f"\n{x}" if x else "\nauto" for x in [flag.tf, flag.tc]
                )
            else:
                cust_fil = facade.str_esc(flag.f)
            anilist = flag.da
            cust_v = flag.v
            force_name = flag.n
            preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
            if pre_err:
                if xxx:
                    await facade.edit_message(
                        xxx, pre_err, force=True, min_interval=0.0
                    )
                else:
                    await facade.reply_message(message, pre_err, quote=True)
                return False
            target_size_bytes, target_size_label, t_err = (
                facade._resolve_target_size_flag(flag)
            )
            if t_err:
                if xxx:
                    await facade.edit_message(xxx, t_err, force=True, min_interval=0.0)
                else:
                    await facade.reply_message(message, t_err, quote=True)
                return False
            priority_val, pri_err = facade._resolve_priority_flag(flag)
            if pri_err:
                if xxx:
                    await facade.edit_message(
                        xxx, pri_err, force=True, min_interval=0.0
                    )
                else:
                    await facade.reply_message(message, pri_err, quote=True)
                return False
            tonemap_flag, tm_err = facade._resolve_tonemap_flag(flag)
            if tm_err:
                if xxx:
                    await facade.edit_message(xxx, tm_err, force=True, min_interval=0.0)
                else:
                    await facade.reply_message(message, tm_err, quote=True)
                return False
            if getattr(flag, "autocrop", False):
                autocrop_flag = True
            if getattr(flag, "spoiler", False):
                spoiler_flag = True
            if getattr(flag, "wm", False):
                wm_flag = True

        async with (
            report_cancelled_queue_save(lambda: facade.reply_message(message, QUEUE_SAVE_ERROR, quote=True)),
            facade.queue_lock,
        ):
            queue = facade.get_queue()
            meta_map = getattr(facade._bot, "queue_meta", None)
            if not isinstance(meta_map, dict):
                meta_map = {}
                facade._bot.queue_meta = meta_map

            if facade._bot.quarantine and not force_dup:
                from bot.utils.quarantine_utils import key as quarantine_key

                token = quarantine_key(qid)
                if facade._bot.quarantine.get(token, {}).get("held"):
                    is_duplicate = True
                    dup_card_html = f"Job quarantined. Owner can use <code>/failed replay {token}</code>."

            # Keep O(1) active file_unique_id index in sync if queue was restored externally
            if file_uid and not facade._active_queue_uids and queue:
                facade.sync_active_queue_uids()

            existing_names = {
                str(item[0])
                for item in queue.values()
                if isinstance(item, (list, tuple)) and item
            }

            scope = (
                facade._bot.queue_dedup_scope
                if getattr(facade._bot, "queue_dedup_enabled", False)
                else "both"
            )
            if (
                (scope == "history_only" or track_map)
                and qid in queue
                and not force_dup
                and not is_duplicate
            ):
                is_duplicate = True
                tok = facade._register_dup_force_token(
                    chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                )
                dup_card_html = "This message is already queued."
                dup_buttons = [
                    [
                        facade.ui_button(
                            "Force Enqueue", data=f"dupf_{tok}", style="primary"
                        )
                    ]
                ]
            if not force_dup and not is_duplicate:
                if file_uid:
                    existing_qid = (
                        lookup_active_queue_uid(file_uid, queue, meta_map, facade._active_queue_uids)
                        if scope != "history_only"
                        else None
                    )
                    if existing_qid is not None:
                        q_keys = list(queue.keys())
                        dup_pos = q_keys.index(existing_qid)
                        is_duplicate = True
                        tok = facade._register_dup_force_token(
                            chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                        )
                        dup_card_html = (
                            f"<b>♻️ Already Queued</b>\n"
                            f"<code>{facade.html_escape(raw_name)}</code>\n"
                            f"• Already in queue at position <b>#{dup_pos}</b>."
                        )
                        dup_buttons = [
                            [
                                facade.ui_button(
                                    "➕ Force Enqueue",
                                    data=f"dupf_{tok}",
                                    style="primary",
                                )
                            ]
                        ]
                    else:
                        from bot.utils.history_utils import lookup_seen_unique_id

                        hist_hit = (
                            lookup_seen_unique_id(file_uid)
                            if scope != "queue_only"
                            else None
                        )
                        if hist_hit:
                            is_duplicate = True
                            age_str = facade._format_age_short(hist_hit.get("ts", 0.0))
                            prev_nm = str(hist_hit.get("name") or raw_name)
                            tok = facade._register_dup_force_token(
                                chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                            )
                            dup_card_html = (
                                f"<b>♻️ Already Encoded</b>\n"
                                f"<code>{facade.html_escape(raw_name)}</code>\n"
                                f"• Previously encoded <b>{facade.html_escape(age_str)}</b> as "
                                f"<code>{facade.html_escape(prev_nm[:80])}</code>."
                            )
                            dup_buttons = [
                                [
                                    facade.ui_button(
                                        "➕ Force Enqueue",
                                        data=f"dupf_{tok}",
                                        style="primary",
                                    )
                                ]
                            ]
                else:
                    # Legacy fallback when message has no file_unique_id
                    if scope != "history_only" and name in existing_names:
                        is_duplicate = True

            if (
                not force_dup
                and not is_duplicate
                and getattr(facade._bot, "queue_dedup_enabled", False)
            ):
                from bot.utils.history_utils import history_records_for_dedup
                from bot.utils.queue_intel import duplicate

                media = getattr(message, "video", None) or getattr(
                    message, "document", None
                )
                if duplicate(
                    name,
                    getattr(media, "duration", 0),
                    getattr(media, "file_size", 0),
                    queue,
                    meta_map,
                    () if scope == "queue_only" else history_records_for_dedup(),
                    facade._bot,
                ):
                    is_duplicate = True
                    tok = facade._register_dup_force_token(
                        chat_id, message.id, args, sender_id, flag=flag, track_map=track_map
                    )
                    dup_card_html = f"Possible duplicate by title, duration and size: {facade.html_escape(name)}"
                    dup_buttons = [
                        [
                            facade.ui_button(
                                "Force Enqueue", data=f"dupf_{tok}", style="primary"
                            )
                        ]
                    ]

            if not is_duplicate:
                # Auto-disambiguate colliding generic filenames (e.g. `video.mp4`) for distinct files or forced duplicates
                if (
                    file_uid or force_dup or scope == "history_only"
                ) and name in existing_names:
                    name = facade._disambiguate_filename(name, file_uid, existing_names)
                # Handle re-enqueueing the same (chat_id, msg_id) cleanly under force_dup
                is_forced_dup = bool(force_dup)
                if force_dup and qid in queue:
                    qid = (chat_id, f"{message.id}_{facade.secrets.token_hex(2)}")
                    is_forced_dup = True

                entry_val = [
                    name,
                    (sender_id, None),
                    (
                        cust_v or facade.get_v(),
                        cust_fil or await file_io(facade.get_f),
                        ("tg", "None"),
                        force_name,
                        (anilist, uri),
                    ),
                ]
                m_obj = getattr(message, "video", None) or getattr(
                    message, "document", None
                )
                dur_val = getattr(m_obj, "duration", 0) if m_obj is not None else 0
                sz_val = getattr(m_obj, "file_size", 0) if m_obj is not None else 0
                raw_h = getattr(m_obj, "height", 0) if m_obj is not None else 0
                h_val = (
                    int(raw_h)
                    if isinstance(raw_h, int)
                    and not isinstance(raw_h, bool)
                    and raw_h > 0
                    else 0
                )
                explicit_ar_fields = facade._extract_explicit_autorule_fields(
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
                ) = facade._apply_enqueue_autorules(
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
                before = QueueSnapshot()
                facade._attach_queue_meta(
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
                    auto_sub_mode=autosub_flag,
                    smart_audio=sa_flag,
                    adaptive_crf=acrf_flag,
                    autorule_actions=_ar_actions,
                    source_chat_id=chat_id,
                    forward_from_chat_id=fwd_chat_id,
                    explicit_fields=explicit_ar_fields,
                    force_dup=is_forced_dup,
                )
                if track_map:
                    facade._bot.queue_meta.setdefault(qid, {})["map_args"] = list(track_map)

                from bot.workers.auto.transcode import telegram_media_dc

                dc_id = telegram_media_dc(message)
                if dc_id is not None:
                    facade._bot.queue_meta.setdefault(qid, {})["dc_id"] = dc_id
                queue_pos = facade._insert_queue_item_with_priority(
                    queue, qid, entry_val, priority_val, facade._bot.queue_meta
                )
                saved = await before.persist(facade.save2db)
                if saved and file_uid and file_uid not in facade._active_queue_uids:
                    facade._active_queue_uids[file_uid] = qid

        if not is_duplicate and not saved:
            await facade.reply_message(message, QUEUE_SAVE_ERROR, quote=True)
            return False

        if is_duplicate:
            if dup_card_html:
                if xxx:
                    await facade.edit_message(
                        xxx,
                        dup_card_html,
                        buttons=dup_buttons,
                        force=True,
                        min_interval=0.0,
                        parse_mode="html",
                    )
                else:
                    await facade.reply_message(
                        message,
                        dup_card_html,
                        buttons=dup_buttons,
                        quote=True,
                        parse_mode="html",
                    )
            elif xxx:
                try:
                    await facade.tg_gate.execute(
                        xxx.edit,
                        "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**",
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
            else:
                try:
                    await facade.tg_gate.execute(
                        message.reply,
                        "**THIS FILE HAS ALREADY BEEN ADDED TO QUEUE**",
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
            await facade.add_multi(message, args, sender_id, flag)
            return False

        if queue_pos > 0 or facade.bot_is_paused():
            pri_suffix = (
                " (🔺 HIGH)"
                if priority_val == 2
                else (" (🔻 LOW)" if priority_val == 0 else "")
            )
            text = f"**Added To Queue ⏰, POS:** `{queue_pos}`{pri_suffix} \n`Please Wait , Encode will start soon`"
            if xxx:
                try:
                    await facade.tg_gate.execute(
                        xxx.edit,
                        text,
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
            elif facade.tg_gate.get_flood_wait_remaining() == 0:
                try:
                    await facade.tg_gate.execute(
                        message.reply,
                        text,
                        max_retries=1,
                        max_wait=2.0,
                        raise_on_flood=False,
                    )
                except Exception:
                    pass
        await facade.add_multi(message, args, sender_id, flag)
        return True
    except Exception as exc:
        await facade.logger(exc)
        return False


async def dup_force_callback(client, query):
    """Handle `dupf_<tok>` Force Enqueue button from duplicate-detection cards."""
    from . import queue as facade

    user_id, _, _, data = facade.extract_callback_identity(query)
    if not facade.user_is_allowed(user_id):
        return await facade.safe_callback_answer(
            query, "You're not allowed to do this!", show_alert=True
        )
    tok = str(data or "")[len("dupf_") :].strip()
    existing = facade._DUP_FORCE_TOKENS.get(tok)
    if existing:
        tok_sender = existing.get("sender_id")
        if not facade.user_is_owner(user_id) and (tok_sender is None or int(tok_sender) != int(user_id)):
            return await facade.safe_callback_answer(
                query, "Only the owner or submitter can force-enqueue this file!", show_alert=True
            )
    entry = facade._DUP_FORCE_TOKENS.pop(tok, None)
    if (
        not entry
        or (facade.time.time() - float(entry.get("ts", 0.0))) > facade._DUP_FORCE_TTL
    ):
        await facade.safe_callback_answer(
            query, "Force-enqueue token expired.", show_alert=True
        )
        await facade.edit_message(
            query,
            "<b>⏱ Force-enqueue button expired.</b> Re-send the file or use <code>/add</code>.",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
        return

    await facade.safe_callback_answer(query, "Enqueuing duplicate…")
    try:
        cli = client or facade.pyro
        media = await cli.get_messages(entry["chat_id"], entry["msg_id"])
        if media is None or getattr(media, "empty", False) is True:
            await facade.edit_message(
                query,
                "<b>⚠️ Original media message could not be fetched.</b>",
                buttons=[],
                force=True,
                min_interval=0.0,
                parse_mode="html",
            )
            return
        ok = await facade.pencode(
            media,
            entry.get("args"),
            entry.get("sender_id") or user_id,
            flag=entry.get("flag"),
            force_dup=True,
            **({"track_map": entry["track_map"]} if entry.get("track_map") else {}),
        )
        status_txt = (
            "<b>✅ Force-enqueued into queue.</b>"
            if ok
            else "<b>⚠️ Could not enqueue file.</b>"
        )
        await facade.edit_message(
            query,
            status_txt,
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )
    except Exception as exc:
        await facade.logger(exc)
        await facade.edit_message(
            query,
            f"<b>🚨 Force enqueue failed:</b> <code>{facade.html_escape(str(exc))}</code>",
            buttons=[],
            force=True,
            min_interval=0.0,
            parse_mode="html",
        )


async def add_multi(message, args, sender_id, flag):
    from . import queue as facade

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
            await facade.asyncio.sleep(3)
            await facade.pencode(media, args, sender_id, flag)

        facade.track_background_task(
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
    from . import queue as facade

    user_id = event.sender_id
    if not facade.user_is_allowed(user_id):
        return
    if not event.is_reply:
        return await event.reply("Command needs to be a replied message.")
    try:
        event_2 = await event.get_reply_message()
        if event_2.file:
            media = await client.get_messages(event.chat_id, event_2.id)
            if media.empty:
                return await event.reply("Try again!")
            await facade.pencode(media, args, user_id)
            return
        if event_2.text and args and "-yt" in str(args).split() and facade.is_url(event_2.text.strip()):
            yt_args = f"{args.strip()} {event_2.text.strip()}"
            facade.track_background_task(
                facade.enleech(event_2, yt_args, client, True), name="addqueue_enleech_yt"
            )
            return
        if not facade.user_is_owner(user_id):
            return
        command, args = (
            event_2.text.split(maxsplit=1)
            if (event_2.text and len(event_2.text.split()) > 1)
            else (event_2.text, None)
        )
        if not (
            command and facade.check_cmds(command, "/l", "/ql", "/qbleech", "/leech")
        ):
            return await event.reply(facade.addqueue.__doc__)
        if facade.check_cmds(command, "/l", "/leech"):
            facade.track_background_task(
                facade.enleech(event_2, args, client, True), name="addqueue_enleech"
            )
        elif facade.check_cmds(command, "/ql", "/qbleech"):
            facade.track_background_task(
                facade.enleech2(event_2, args, client, True), name="addqueue_enleech2"
            )
    except Exception as exc:
        await facade.logger(exc)
    finally:
        await facade.try_delete(event)


async def ladder_cmd(event, args, client):
    """Queue a single-download multi-resolution ladder job (`/ladder 1080p,720p,480p [-pre <preset>] [url]`)."""
    import posixpath
    from urllib.parse import unquote, urlsplit

    from bot.utils.os_utils import sanitize_filename
    from bot.workers.auto.transcode_ladder import parse_ladder_heights

    from . import queue as facade

    user_id = event.sender_id
    chat_id = event.chat_id
    if not facade.user_is_allowed(user_id):
        return await facade.try_delete(event)

    raw_args = str(args or "").strip()
    if not raw_args:
        return await facade.reply_message(
            event,
            "<b>🪜 Multi-Resolution Ladder</b>\n"
            "Reply to a video or pass a direct URL:\n"
            "<code>/ladder 1080p,720p,480p</code>\n"
            "<code>/ladder 720,480 -pre hevc720_railway https://example.com/ep01.mkv</code>",
            quote=True,
            parse_mode="html",
        )

    flag, rest = facade.get_args("-pre", to_parse=raw_args, get_unknown=True)
    preset_name, pre_err = await file_io(facade._resolve_preset_flag_name, flag)
    if pre_err:
        return await facade.reply_message(event, pre_err, quote=True)

    rest_tokens = [t for t in str(rest or "").split() if t.strip()]
    url_token = None
    height_tokens: list[str] = []
    for tok in rest_tokens:
        if url_token is None and facade.is_url(tok):
            url_token = tok
        else:
            height_tokens.append(tok)

    try:
        rungs = parse_ladder_heights(" ".join(height_tokens))
    except ValueError as exc:
        return await facade.reply_message(event, f"`{exc}`", quote=True)

    url_uid = ""
    file_uid = ""
    if url_token:
        from bot.utils.ytdlp_utils import dedup_url_key
        from bot.web.intake import resolve_and_validate_public_http_url

        try:
            clean_url = await resolve_and_validate_public_http_url(url_token, fail_closed_on_dns_error=True)
        except Exception as exc:
            return await facade.reply_message(event, f"`{exc}`", quote=True)
        leaf = posixpath.basename(unquote(urlsplit(clean_url).path or "")).strip()
        file_name = sanitize_filename(leaf, default="") or f"ladder_{facade.secrets.token_hex(3)}.mkv"
        if "." not in file_name:
            file_name = f"{file_name}.mkv"
        qid = (chat_id, event.id)
        entry = [
            file_name,
            (user_id, None),
            (
                facade.get_v(),
                await file_io(facade.get_f),
                ("aria2", "None"),
                None,
                (True, clean_url),
            ),
        ]
        size_bytes = 0
        url_uid = dedup_url_key(clean_url)
    else:
        if not event.is_reply:
            return await facade.reply_message(
                event,
                "`Reply to a video message or include a direct HTTP/HTTPS URL.`",
                quote=True,
            )
        rep = await event.get_reply_message()
        if not rep or not getattr(rep, "file", None):
            return await facade.reply_message(
                event,
                "`Replied message must contain a video or document file.`",
                quote=True,
            )
        media = await client.get_messages(chat_id, rep.id)
        if not media or getattr(media, "empty", False):
            return await facade.reply_message(event, "`Could not load replied media.`", quote=True)
        file_name = facade.get_filename(media) or f"ladder_{rep.id}.mkv"
        qid = (chat_id, media.id)
        entry = [
            file_name,
            (user_id, None),
            (
                facade.get_v(),
                await file_io(facade.get_f),
                ("tg", "None"),
                None,
                (True, None),
            ),
        ]
        m_obj = getattr(media, "video", None) or getattr(media, "document", None)
        size_bytes = int(getattr(m_obj, "file_size", 0) or 0)
        file_uid = str(getattr(m_obj, "file_unique_id", "") or "")

    from bot.utils.queue_utils import QueueSnapshot, report_cancelled_queue_save

    async def _admit_ladder_locked():
        queue = facade.get_queue()
        if url_token and url_uid:
            from bot.utils.history_utils import history_records_for_dedup
            hist = getattr(facade._bot, "encode_history", None)
            seen_ids = (
                hist.get("seen_unique_ids")
                if isinstance(hist, dict) and isinstance(hist.get("seen_unique_ids"), dict)
                else {}
            )
            from bot.utils.ytdlp_utils import (
                collect_existing_dedup_keys,
                configured_url_dedup_scope,
                entry_dedup_keys,
            )

            existing_keys = collect_existing_dedup_keys(
                queue=queue,
                queue_meta=facade._bot.queue_meta,
                history_seen=seen_ids,
                history_records=history_records_for_dedup(),
                scope=configured_url_dedup_scope(),
            )
            cand_keys = entry_dedup_keys(
                {"url": clean_url, "webpage_url": clean_url, "file_unique_id": url_uid}
            )
            if cand_keys & existing_keys:
                return "`Duplicate URL: this media is already queued or encoded.`"
        elif not url_token:
            if qid in queue:
                return "`This message is already queued.`"
            if file_uid:
                from bot.utils.history_utils import lookup_seen_unique_id
                from bot.workers.handlers.queue_enqueue_admission import lookup_active_queue_uid

                existing_qid = lookup_active_queue_uid(
                    file_uid, queue, facade._bot.queue_meta, facade._active_queue_uids
                )
                if existing_qid is not None:
                    return "`Duplicate media: already in queue.`"
                if (
                    getattr(facade._bot, "queue_dedup_scope", "both") != "queue_only"
                    and lookup_seen_unique_id(file_uid)
                ):
                    return "`Duplicate media: already encoded.`"
        if qid in queue:
            return "`This job is already queued.`"

        before = QueueSnapshot()
        facade._insert_queue_item_with_priority(queue, qid, entry, 1, facade._bot.queue_meta)
        meta = dict(facade._bot.queue_meta.get(qid) or {})
        meta["ladder"] = list(rungs)
        meta["source_chat_id"] = chat_id
        if size_bytes > 0:
            meta["size_bytes"] = size_bytes
        uid_val = url_uid or file_uid
        if uid_val:
            meta["file_unique_id"] = uid_val
        if preset_name:
            meta["preset"] = preset_name
            meta["explicit_fields"] = sorted(set(meta.get("explicit_fields") or ()) | {"preset"})
        facade._bot.queue_meta[qid] = meta
        facade.bump_queue_version()

        try:
            saved = await before.persist(facade.save2db)
        except Exception as exc:
            if getattr(exc, "outcome", None) == "unknown":
                return "`Ladder job persistence outcome is uncertain; check queue reconciliation before retrying.`"
            return f"`Failed to persist ladder job: {exc}`"
        if not saved:
            return "`Failed to persist ladder job. Queue unchanged.`"
        if uid_val:
            facade._active_queue_uids[uid_val] = qid

        return None

    async with (
        report_cancelled_queue_save(
            lambda: facade.reply_message(
                event, "`Failed to persist ladder job. Queue unchanged.`", quote=True
            )
        ),
        facade.queue_lock,
    ):
        error = await _admit_ladder_locked()
    if error:
        return await facade.reply_message(event, error, quote=True)

    rungs_lbl = ", ".join(f"{h}p" for h in rungs)
    pre_lbl = f" · preset <code>{facade.html_escape(preset_name)}</code>" if preset_name else ""
    return await facade.reply_message(
        event,
        f"<b>🪜 Ladder job queued</b>\n"
        f"• <b>File:</b> <code>{facade.html_escape(file_name)}</code>\n"
        f"• <b>Rungs:</b> <code>{rungs_lbl}</code>{pre_lbl}",
        quote=True,
        parse_mode="html",
    )
