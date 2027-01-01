from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from bot.utils.file_io import file_io

QUIET_MILESTONE_INTERVAL = 25


def evaluate_larger_output_policy(
    in_bytes: int,
    out_bytes: int,
    *,
    policy: str = "warn",
    dl_path: str | None = None,
    out_path: str | None = None,
    max_upload_bytes: int = 2000 * 1024 * 1024,
    min_savings_pct: float = 0,
) -> dict[str, Any]:
    """Evaluate G2 negative-savings guard when encoded `out_bytes >= in_bytes > 0`."""
    from . import transcode as facade

    in_b = int(in_bytes or 0)
    out_b = int(out_bytes or 0)
    savings = (in_b - out_b) * 100 / in_b if in_b > 0 else 0
    if in_b <= 0 or out_b <= 0 or (out_b < in_b and savings >= min_savings_pct):
        return {
            "triggered": False,
            "action": "none",
            "delta_pct": 0.0,
            "note": None,
            "use_original": False,
        }

    from bot.workers.handlers.settings import normalize_larger_output_policy

    delta_pct = ((out_b - in_b) / float(in_b)) * 100.0
    pol = {
        "keep_encoded": "off", "warn_only": "warn",
        "prefer_smaller_remux": "prefer_smaller_remux",
    }.get(policy)
    if pol is None:
        pol = normalize_larger_output_policy(policy)
    facade.LOGS.warning(
        f"[size_guard] Savings threshold reached (in={facade.hbs(in_b)}, out={facade.hbs(out_b)}, delta={delta_pct:+.1f}%, policy={pol})"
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
        if (
            dl_path
            and facade.file_exists(dl_path)
            and in_b <= int(max_upload_bytes or 0)
        ):
            return {
                "triggered": True,
                "action": "upload_original",
                "delta_pct": delta_pct,
                "note": f"♻️ Kept original (encoded file was +{delta_pct:.1f}% larger)",
                "use_original": True,
            }
        facade.LOGS.warning(
            "[size_guard] Cannot upload_original (source missing or exceeds limit); falling back to warn."
        )
        pol = "warn"
    return {
        "triggered": True,
        "action": pol,
        "delta_pct": delta_pct,
        "note": (
            f"⚠️ Output larger than source (+{delta_pct:.1f}%)" if delta_pct >= 0
            else f"⚠️ Saved {savings:.1f}% (minimum {min_savings_pct:g}%)"
        ),
        "use_original": False,
    }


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
    preset_name: str | None,
    nani: str,
    smart_remuxed: bool,
    decisions=None,
    return_out_profile: bool = False,
    template_override: str | None = None,
    host: str = "",
) -> tuple[Any, ...]:
    """Build upload caption via `/capfmt` template when configured, else legacy `custcap()`."""
    from . import transcode as facade
    from bot.utils.ui_utils import nsfw_delivery_caption

    category = (decisions or {}).get("category")
    selected_template = getattr(facade._bot, "caption_template", "") if template_override is None else template_override
    cap_tmpl = str(selected_template or "").strip()
    if not cap_tmpl:
        out_dir = facade.os.path.dirname(str(out or ""))
        cap_folder = (out_dir.rstrip("/\\") + "/") if out_dir else "encode/"
        pcap = await facade.custcap(
            name,
            fname,
            anilist=ani,
            ver=v,
            encoder=facade.conf.ENCODER,
            folder=cap_folder,
            _filter=f,
            direct=n,
            p_file=param_file,
            **parse_extra,
        )
        pcap = nsfw_delivery_caption(pcap, category)
        if return_out_profile:
            return pcap, None, "", None
        return pcap, None, ""

    from bot.utils.bot_utils import crc32 as _calc_crc32
    from bot.utils.caption_template import (
        build_caption_context,
        render_caption_template,
        template_uses_html,
    )
    from bot.utils.media_profile import probe_media_profile

    out_prof = None
    if out and await file_io(facade.file_exists, out):
        try:
            out_prof = await facade.asyncio.wait_for(
                probe_media_profile(out, timeout=20.0), timeout=25.0
            )
        except Exception:
            out_prof = None

    low_tmpl = cap_tmpl.lower()
    crc_val = ""
    if "crc32" in low_tmpl and out and await file_io(facade.file_exists, out):
        try:
            crc_val = str(await _calc_crc32(out) or "")
        except Exception:
            crc_val = ""

    mi_link = ""
    if "mediainfo_link" in low_tmpl and out and await file_io(facade.file_exists, out):
        try:
            mi_link = str(await facade.info(out) or "")
        except Exception:
            mi_link = ""

    cap_chapters = None
    if "chapters" in low_tmpl:
        output_chapters = (out_prof or {}).get("chapters")
        if isinstance(output_chapters, list) and (
            output_chapters or out_prof.get("streams") or out_prof.get("duration")
        ):
            # A successful output probe is authoritative, even when it found
            # no chapters. Don't let a redundant probe hide its results.
            cap_chapters = sorted(output_chapters, key=lambda chapter: chapter["start"])
        elif out and await file_io(facade.file_exists, out):
            try:
                from bot.utils.frame_selection import extract_video_chapters

                cap_chapters = await extract_video_chapters(out)
            except Exception:
                cap_chapters = None

    cap_ctx = build_caption_context(
        decisions=decisions, remuxed=smart_remuxed,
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
        target_vcodec=facade._extract_target_codec(nani, remuxed=smart_remuxed),
        chapters=cap_chapters,
        host=host,
    )
    facade._bot.last_caption_context = dict(cap_ctx)
    rendered = nsfw_delivery_caption(
        render_caption_template(cap_tmpl, cap_ctx), category,
        parse_mode="html" if template_uses_html(cap_tmpl) else "disabled",
    )
    if return_out_profile:
        return rendered, cap_ctx, cap_tmpl, out_prof
    return rendered, cap_ctx, cap_tmpl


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
    from . import transcode as facade

    fb = facade.conf.FBANNER if fbanner is None else fbanner
    fc = facade.conf.FCHANNEL if fchannel is None else fchannel
    fs = facade.conf.FSTICKER if fsticker is None else fsticker
    f_codec = facade.conf.FCODEC if fcodec is None else fcodec
    if not fc:
        return
    try:
        pic_id, f_msg = await facade.f_post(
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
            await facade.tg_gate.execute(
                facade.pyro.send_photo,
                chat_id=fc,
                photo=pic_id,
                caption=f_msg,
                priority=facade.tg_gate.PRIORITY_NORMAL,
                max_retries=2,
            )
    except Exception as exc:
        await facade.logger(exc)
    ds_list = list(ds) if isinstance(ds, (list, tuple)) else ([ds] if ds else [])
    for ds_item in ds_list:
        if ds_item and hasattr(ds_item, "copy"):
            try:
                await facade.tg_gate.execute(
                    ds_item.copy,
                    chat_id=fc,
                    priority=facade.tg_gate.PRIORITY_NORMAL,
                    max_retries=2,
                )
            except Exception as exc:
                await facade.logger(exc)
    if not fs:
        return
    rem_jobs = int(remaining_jobs) if remaining_jobs is not None else facade.ejob.jobs()
    if rem_jobs > 1:
        return
    if not fb:
        try:
            queue = facade.get_queue()
            if not queue:
                return
            bqueue = facade.get_bqueue()
            active_qid = (
                queue_id
                if (queue_id is not None and queue_id in queue)
                else list(queue.keys())[0]
            )
            cur_nm = current_name if current_name is not None else facade.einfo._current
            if bqueue.get(active_qid):
                name, _none, v_f = queue[active_qid]
                blist = await facade.get_batch_list(cur_nm, 1, v_f[0], v_f[1], parse=False, queue_id=active_qid)
                if blist:
                    _pname = await facade.qparse_t(cur_nm, v_f[0], v_f[1])
                    _pname2 = await facade.qparse_t(blist[0], v_f[0], v_f[1])
                    if _pname == _pname2:
                        return

            else:
                remaining = [val for k, val in queue.items() if k != active_qid]
                if remaining:
                    name, _none, v_f = queue[active_qid]
                    name2, _none, v_f2 = remaining[0]
                    _pname = await facade.qparse_t(name, v_f[0], v_f[1])
                    _pname2 = await facade.qparse_t(name2, v_f2[0], v_f2[1])
                    if _pname == _pname2:
                        return
        except Exception as _exc:
            await facade.logger(_exc)
            return
    try:
        await facade.tg_gate.execute(
            facade.pyro.send_sticker,
            fc,
            sticker=fs,
            priority=facade.tg_gate.PRIORITY_NORMAL,
            max_retries=2,
        )
    except Exception as _exc:
        await facade.logger(_exc)


def _is_quiet_mode() -> bool:
    from . import transcode as facade

    return bool(
        getattr(facade._bot, "quiet_mode", getattr(facade.conf, "QUIET_MODE", False))
    )


def _ensure_quiet_stats() -> dict[str, Any]:
    from . import transcode as facade

    st = getattr(facade._bot, "quiet_stats", None)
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
        facade._bot.quiet_stats = st
    st.setdefault("last_milestone_total", 0)
    return st


def _ensure_run_session() -> dict[str, Any]:
    from . import transcode as facade

    rs = getattr(facade._bot, "run_session", None)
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
        facade._bot.run_session = rs
    return rs


def _reset_run_session() -> None:
    from . import transcode as facade

    rs = facade._ensure_run_session()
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
    queue_id=None,
    batch=False,
) -> None:
    from . import transcode as facade

    rs = facade._ensure_run_session()
    now_ts = facade.time.time()
    if rs.get("started_ts") is None:
        rs["started_ts"] = now_ts
    in_b = max(0, int(input_bytes or 0))
    out_b = max(0, int(output_bytes or 0))
    if queue_id is not None:
        from bot.utils.batch_digest import record

        record(queue_id, batch=batch, ok=ok, name=name, input_bytes=in_b, output_bytes=out_b)
    if ok:
        rs["completed_count"] = int(rs.get("completed_count") or 0) + 1
        rs["total_in_bytes"] = int(rs.get("total_in_bytes") or 0) + in_b
        rs["total_out_bytes"] = int(rs.get("total_out_bytes") or 0) + out_b
        if in_b > 0:
            cur_largest = rs.get("largest_file")
            if not isinstance(cur_largest, dict) or in_b > int(
                cur_largest.get("bytes") or 0
            ):
                rs["largest_file"] = {"name": str(name or "output")[:90], "bytes": in_b}
    else:
        rs["failed_count"] = int(rs.get("failed_count") or 0) + 1
    if auto_healed:
        rs["auto_healed_count"] = int(rs.get("auto_healed_count") or 0) + 1

    if not facade._is_quiet_mode():
        return
    st = facade._ensure_quiet_stats()
    if st.get("started_at") is None:
        st["started_at"] = now_ts
    if ok:
        st["ok"] = int(st.get("ok") or 0) + 1
        st["saved_bytes"] = int(st.get("saved_bytes") or 0) + max(
            0, int(saved_bytes or 0)
        )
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
    from . import transcode as facade

    if (
        not facade._is_quiet_mode()
        or not getattr(facade._bot, "quiet_dashboard", True)
        or not chat_id
    ):
        return
    st = facade._ensure_quiet_stats()
    if st.get("started_at") is None:
        st["started_at"] = facade.time.time()
    now_mono = facade.time.monotonic()
    dash_msg = st.get("dashboard_msg")
    if (
        dash_msg is not None
        and not force
        and (now_mono - float(st.get("last_dash_edit") or 0.0)) < 60.0
    ):
        return

    from bot.utils.queue_utils import estimate_queue_totals

    q_map = facade.get_queue()
    q_tot = estimate_queue_totals(q_map)
    q_pref = "~" if q_tot["approx"] else ""
    text = (
        f"<b>🤫 Quiet Mode Live Dashboard</b>\n\n"
        f"<b>• Active Job:</b> <code>{facade.html_escape(active_name)}</code> (<i>{facade.html_escape(stage)}</i>)\n"
        f"<b>• Remaining Queue:</b> <code>{len(q_map)}</code> | "
        f"<b>ETA:</b> <code>{q_pref}{facade.html_escape(q_tot['eta_str'])}</code> (~<code>{facade.html_escape(q_tot['finish_clock'])}</code>)\n"
        f"<b>• Session Progress:</b> <code>✅ {st.get('ok', 0)}</code> | "
        f"<code>❌ {st.get('failed', 0)}</code> | "
        f"<b>Saved:</b> <code>{facade.html_escape(facade.hbs(st.get('saved_bytes', 0)))}</code>"
    )
    try:
        if dash_msg is None:
            sent = await facade.tg_gate.execute(
                facade.tele.send_message,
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
                        await facade.tg_gate.execute(
                            sent.pin, notify=False, max_retries=1, raise_on_flood=False
                        )
                except Exception:
                    pass
        else:
            res = await facade.edit_message(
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
    largest_file: dict[str, Any] | None = None,
    auto_healed: int = 0,
    storm_events: int = 0,
) -> tuple[str, list[list[Any]]]:
    from . import transcode as facade

    elapsed_str = facade.tf(max(0.0, facade.time.time() - started_ts))
    lines = [
        f"<b>{facade.html_escape(title)}</b>",
        "",
        f"• <b>Completed:</b> <code>{ok_cnt}</code> | <b>Failed:</b> <code>{fail_cnt}</code>",
        f"• <b>Elapsed Time:</b> <code>{facade.html_escape(elapsed_str)}</code>",
    ]
    if total_in_b > 0:
        from bot.utils.history_utils import format_storage_change_html

        lines.append(
            f"• <b>Volume:</b> <code>{facade.html_escape(facade.hbs(total_in_b) or '0 B')} → "
            f"{facade.html_escape(facade.hbs(total_out_b) or '0 B')}</code>"
        )
        lines.append(format_storage_change_html(total_in_b, total_out_b, savings_label="Space Saved"))
    else:
        lines.append(
            f"• <b>Net Space Saved:</b> <code>{facade.html_escape(facade.hbs(saved_b) or '0 B')}</code>"
        )
    if isinstance(largest_file, dict) and int(largest_file.get("bytes") or 0) > 0:
        lines.append(
            f"• <b>📦 Largest File:</b> <code>{facade.html_escape(str(largest_file.get('name') or 'file')[:48])}</code> "
            f"(<code>{facade.html_escape(facade.hbs(int(largest_file['bytes'])) or '0 B')}</code>)"
        )
    if auto_healed > 0 or storm_events > 0:
        lines.append(
            f"• <b>🛡️ Auto-Healed (OOM):</b> <code>{auto_healed}</code> | "
            f"<b>⛈ FloodWait Storms:</b> <code>{storm_events}</code>"
        )

    btns: list[list[Any]] = []
    row1 = [facade.ui_button("📊 Chart", data="hst_chart_all", style="primary")]
    if fail_cnt > 0:
        row1.append(
            facade.ui_button("🔁 Retry Failed", data="fail_all", style="success")
        )
    row1.append(facade.ui_button("🧹 Clean Disk", data="dsk_tmp", style="default"))
    btns.append(row1)
    if fail_cnt > 0:
        btns.append(
            [facade.ui_button("📜 View Failed Jobs", data="fail_list", style="default")]
        )
    return "\n".join(lines), btns


async def _send_final_recap(chat_id, text, buttons, session) -> bool:
    """Serialize final recap delivery and require a Telegram message receipt."""
    from . import transcode as facade
    from bot.utils.msg_utils import convert_buttons_to_telethon

    if session.get("recap_sending"):
        return False
    session["recap_sending"] = True
    try:
        receipt = await facade.tg_gate.execute(
            facade.tele.send_message,
            chat_id,
            text,
            buttons=convert_buttons_to_telethon(buttons) if buttons else None,
            parse_mode="html",
            max_retries=1,
            max_wait=3.0,
            raise_on_flood=False,
        )
        return bool(receipt)
    except Exception:
        return False
    finally:
        session.pop("recap_sending", None)


async def _maybe_send_quiet_digest(chat_id: Any) -> None:
    """Send a single Quiet Mode session summary digest once the queue drains empty."""
    from . import transcode as facade

    if not facade._is_quiet_mode() or not chat_id:
        return
    if facade.get_queue():
        return
    st = facade._ensure_quiet_stats()
    rs = facade._ensure_run_session()
    ok_cnt = max(int(st.get("ok") or 0), int(rs.get("completed_count") or 0))
    fail_cnt = max(int(st.get("failed") or 0), int(rs.get("failed_count") or 0))
    if ok_cnt == 0 and fail_cnt == 0:
        return

    started_ts = float(
        st.get("started_at") or rs.get("started_ts") or facade.time.time()
    )
    in_b = int(rs.get("total_in_bytes") or 0)
    out_b = int(rs.get("total_out_bytes") or 0)
    saved_b = int(st.get("saved_bytes") or max(0, in_b - out_b))
    digest_html, btns = facade._build_mission_recap_card(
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
    if not await _send_final_recap(chat_id, digest_html, btns, rs):
        return
    dash_msg = st.get("dashboard_msg")
    st["ok"] = 0
    st["failed"] = 0
    st["saved_bytes"] = 0
    st["started_at"] = None
    st["dashboard_msg"] = None
    st["last_dash_edit"] = 0.0
    st["last_milestone_total"] = 0
    facade._reset_run_session()

    if dash_msg is not None and hasattr(dash_msg, "unpin"):
        try:
            await facade.tg_gate.execute(dash_msg.unpin, max_retries=1, raise_on_flood=False)
        except Exception:
            pass


async def _maybe_send_run_recap(chat_id: Any, *, min_jobs: int = 3) -> bool:
    """Send one Mission Complete recap card after `>= 3` jobs when queue & Stage 3 drain idle (#11)."""
    from . import transcode as facade

    if not chat_id or facade._is_quiet_mode():
        return False
    if facade.get_queue():
        return False
    rs = facade._ensure_run_session()
    ok_cnt = int(rs.get("completed_count") or 0)
    fail_cnt = int(rs.get("failed_count") or 0)
    if (ok_cnt + fail_cnt) < max(1, int(min_jobs)):
        return False

    started_ts = float(rs.get("started_ts") or facade.time.time())
    in_b = int(rs.get("total_in_bytes") or 0)
    out_b = int(rs.get("total_out_bytes") or 0)
    recap_html, btns = facade._build_mission_recap_card(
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
    if not await _send_final_recap(chat_id, recap_html, btns, rs):
        return False
    facade._reset_run_session()
    return True


async def _maybe_send_quiet_milestone_digest(
    chat_id: Any,
    *,
    interval: int = QUIET_MILESTONE_INTERVAL,
) -> bool:
    """Send an incremental Quiet Mode milestone digest every N completed jobs while queue is still non-empty."""
    from . import transcode as facade

    if not facade._is_quiet_mode() or not chat_id:
        return False
    q_map = facade.get_queue()
    if not q_map:
        return False
    step = max(1, int(interval or QUIET_MILESTONE_INTERVAL))
    st = facade._ensure_quiet_stats()
    ok_cnt = int(st.get("ok") or 0)
    fail_cnt = int(st.get("failed") or 0)
    total_done = ok_cnt + fail_cnt
    last_m = int(st.get("last_milestone_total") or 0)
    if st.get("milestone_sending") or total_done < (last_m + step):
        return False

    milestone = (total_done // step) * step
    elapsed_str = facade.tf(
        max(0.0, facade.time.time() - float(st.get("started_at") or facade.time.time()))
    )
    saved_str = facade.hbs(int(st.get("saved_bytes") or 0))
    from bot.utils.queue_utils import estimate_queue_totals

    q_tot = estimate_queue_totals(q_map)
    q_pref = "~" if q_tot["approx"] else ""
    milestone_html = (
        f"<b>🎯 Quiet Mode Milestone — <code>{milestone}</code> Jobs Processed</b>\n\n"
        f"• <b>Session:</b> <code>✅ {ok_cnt}</code> | <code>❌ {fail_cnt}</code> | "
        f"<b>Saved:</b> <code>{facade.html_escape(saved_str)}</code>\n"
        f"• <b>Elapsed:</b> <code>{facade.html_escape(elapsed_str)}</code>\n"
        f"• <b>Remaining Queue:</b> <code>{len(q_map)}</code> | "
        f"<b>ETA:</b> <code>{q_pref}{facade.html_escape(q_tot['eta_str'])}</code> "
        f"(~<code>{facade.html_escape(q_tot['finish_clock'])}</code>)"
    )
    st["milestone_sending"] = True
    try:
        sent = await facade.tg_gate.execute(
            facade.tele.send_message,
            chat_id,
            milestone_html,
            parse_mode="html",
            max_retries=1,
            max_wait=3.0,
            raise_on_flood=False,
        )
        if not sent:
            return False
        st["last_milestone_total"] = milestone
        return True
    except Exception:
        return False
    finally:
        st.pop("milestone_sending", None)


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


async def resolve_anilist_video_cover_for_job(
    name: str,
    title: str | None = None,
    *,
    category: str | None = None,
    enabled: bool | None = None,
) -> str | None:
    """Resolve an AniList HD poster cover strictly when enabled AND category == 'anime'."""
    from . import transcode as facade

    want = (
        bool(enabled)
        if enabled is not None
        else bool(getattr(facade._bot, "anilist_video_cover", False))
    )
    if not want or str(category or "").strip().lower() != "anime":
        return None
    try:
        from bot.utils.ani_utils import fetch_anilist_hd_poster

        return await fetch_anilist_hd_poster(
            str(title or name or "").strip(),
            category=category,
        )
    except Exception:
        return None


async def try_smaller_remux(source, output, limit, source_duration):
    """Replace an untouched encode only with a complete, smaller stream copy."""
    import os

    from bot.utils.file_io import temporary_directory
    from bot.utils.media_profile import probe_media_profile
    from bot.utils.media_sampling import run

    if not source or not output or source_duration <= 0 or limit <= 0:
        return None
    src, dst = Path(source).absolute(), Path(output).absolute()
    if src == dst or dst.suffix.lower() not in {".mp4", ".mkv", ".webm", ".mov"}:
        return None
    try:
        async with temporary_directory(dir=dst.parent, prefix=".size-guard-") as scratch:
            candidate = Path(scratch) / dst.name
            await run(
                "-loglevel", "error", "-protocol_whitelist", "file", "-i", str(src),
                "-map", "0", "-c", "copy", "-fs", str(limit), "-y", str(candidate), timeout=120,
            )
            size = (await file_io(candidate.stat)).st_size
            if not 0 < size < limit:
                return None
            profile = await probe_media_profile(str(candidate))
            duration = float(profile.get("duration") or 0)
            if not profile.get("vcodec") or duration <= 0 or abs(duration - source_duration) > min(0.5, source_duration * 0.01):
                return None
            await file_io(os.replace, candidate, dst)
            return size
    except (OSError, RuntimeError, TimeoutError, ValueError):
        return None


async def _output_template_name(ctx, path, input_bytes, output_bytes):
    from bot.utils.caption_template import build_caption_context, render_filename_template
    from bot.utils.media_profile import probe_media_profile
    from bot.utils.queue_scheduler import job_host

    template = ctx.policies.get("filename_template")
    if not template or not output_bytes:
        return path.name
    profile = await probe_media_profile(str(path))
    values = build_caption_context(
        filename=ctx.name, output_filename=path.name, title=ctx.title, season=ctx.sn, episode=ctx.epi,
        src_profile=ctx._src_meta, out_profile=profile, input_bytes=input_bytes,
        output_bytes=output_bytes, preset=ctx._job_preset_name, decisions=ctx.decisions,
        host=job_host(ctx.job_val, ctx._qmeta_job or {}),
    )
    return render_filename_template(template, values, path.name)


@asynccontextmanager
async def ladder_delivery_path(ctx, rung_out, input_bytes):
    """Expose a templated basename while the ladder retains ownership of the artifact."""
    import os

    from bot.utils.file_io import temporary_directory

    if not ctx.policies.get("filename_template"):
        yield rung_out
        return
    path = Path(rung_out)
    async with temporary_directory(dir=path.parent, prefix=".ladder-name-") as scratch:
        try:
            size = (await file_io(path.stat)).st_size
            filename = await _output_template_name(ctx, path, input_bytes, size)
            alias = Path(scratch) / filename
            await file_io(os.link, path, alias)
        except (OSError, RuntimeError, TimeoutError, ValueError):
            alias = path
        yield str(alias)


async def apply_output_filename_template(ctx, input_bytes, output_bytes):
    """Publish a portable basename after final sizing, retaining the source for reuse."""
    import os

    from bot.utils.journal_utils import record_checkpoint
    from bot.workers.uploaders.receipts import has_receipt_state
    from . import transcode as facade

    if not ctx.policies.get("filename_template") or not ctx.out or not output_bytes:
        return
    if ctx.resume.delivered or has_receipt_state(ctx._qmeta_job):
        return
    old = Path(ctx.out)
    try:
        filename = await _output_template_name(ctx, old, input_bytes, output_bytes)
        if filename == old.name:
            return
        def publish():
            destination = Path("encode") / filename
            # Do not overwrite an output retained by another job.
            os.link(old, destination)
            try:
                stage = ctx.resume.stage if ctx.resume.stage in ctx.post_encode_stages else (
                    "MUXED" if ctx.mux_args is not None else "ENCODED"
                )
                record_checkpoint(
                    ctx.queue_id, stage, pass_index=ctx._pass_idx, dl_path=ctx.dl,
                    out_path=str(destination), template_hash=ctx._tpl_hash,
                    batch_select=facade.einfo.select, source_name=ctx.name,
                )
            except BaseException:
                destination.unlink(missing_ok=True)
                raise
            ctx.out, ctx.file_name = str(destination), filename
            ctx.kept_original_path = False
            if not ctx.dl or old.absolute() != Path(ctx.dl).absolute():
                old.unlink(missing_ok=True)

        # Commit the new path and retire the old one before handling cancellation.
        await file_io(publish)
    except (OSError, RuntimeError, TimeoutError, ValueError):
        # A template or basename collision must never suppress a valid encode.
        return
