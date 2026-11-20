import os
import shutil
import time
from typing import Any

import psutil

from bot import Button, asyncio, botStartTime, dt, pyro, tele, version_file
from bot.config import _bot, conf
from bot.fun.emojis import enmoji
from bot.utils.bot_utils import add_temp_user, get_readable_file_size, rm_temp_user, sync_to_async
from bot.utils.bot_utils import time_formatter as tf
from bot.utils.callback_protocol import extract_callback_identity, register_nav_panel_owner
from bot.utils.db_utils import save2db2
from bot.utils.msg_utils import (
    edit_message,
    extract_chat_id,
    extract_message_id,
    pm_is_allowed,
    reply_message,
    temp_is_allowed,
    user_is_allowed,
    user_is_owner,
)
from bot.utils.os_utils import file_exists
from bot.utils.tg_gate import _has_real_attr, tg_gate
from bot.utils.ui_utils import expandable_quote, html_escape, render_progress_bar, ui_button


async def up(event, args, client):
    """ping bot!"""
    if not user_is_allowed(event.sender_id):
        return await event.delete()
    ist = dt.now()
    msg = await reply_message(event, "🏓 <i>Pinging…</i>", parse_mode="html")
    st = dt.now()
    ims = (st - ist).total_seconds() * 1000.0
    msg1 = "<b>🏓 Pong!</b> <code>{:.1f} ms</code>"
    st = dt.now()
    await edit_message(msg, msg1.format(ims), force=True, min_interval=0.0, parse_mode="html")
    ed = dt.now()
    ms = (ed - st).total_seconds() * 1000.0
    await edit_message(
        msg,
        f"<b>1.</b> {msg1.format(ims)}\n<b>2.</b> {msg1.format(ms)}",
        force=True,
        min_interval=0.0,
        parse_mode="html",
    )


async def status(event, args, client):
    """Gets status of bot and server where bot is hosted.
    Requires no arguments."""
    if not user_is_allowed(event.sender_id):
        return await event.delete()
    branch = _bot.repo_branch or "?"
    last_commit = "UNAVAILABLE"
    if os.path.exists(".git"):
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "log",
                "-1",
                "--date=short",
                "--pretty=format:%cd || %cr",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode == 0:
                last_commit = stdout.decode(errors="replace").strip() or last_commit
        except Exception:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass

    if file_exists(version_file):
        with open(version_file, "r") as file:
            vercheck = file.read().strip()
    else:
        vercheck = "Unknown"
    currentTime = tf(time.time() - botStartTime)
    ostime = tf(time.time() - psutil.boot_time())
    swap = psutil.swap_memory()
    total_b, used_b, free_b = shutil.disk_usage(".")
    disk_pct = ((used_b / total_b) * 100.0) if total_b > 0 else psutil.disk_usage("/").percent
    total = get_readable_file_size(total_b)
    used = get_readable_file_size(used_b)
    free = get_readable_file_size(free_b)
    sent = get_readable_file_size(psutil.net_io_counters().bytes_sent)
    recv = get_readable_file_size(psutil.net_io_counters().bytes_recv)
    cpuUsage = await sync_to_async(psutil.cpu_percent, interval=0.5)
    p_cores = psutil.cpu_count(logical=False)
    t_cores = psutil.cpu_count(logical=True)
    memory = psutil.virtual_memory()

    cpu_bar = render_progress_bar(cpuUsage, width=8)
    ram_bar = render_progress_bar(memory.percent, width=8)
    disk_bar = render_progress_bar(disk_pct, width=8)

    ext_details = "\n".join(
        [
            f"Version: {vercheck} ({branch}) | Commit: {last_commit}",
            f"Docker: {'Yes' if _bot.docker_deployed else 'No'} | System Uptime: {ostime}",
            f"Cores: {p_cores} physical / {t_cores} logical",
            f"RAM: {get_readable_file_size(memory.used)} / {get_readable_file_size(memory.total)} ({get_readable_file_size(memory.available)} free)",
            f"Swap: {get_readable_file_size(swap.total)} ({swap.percent}% used)",
            f"Disk: {used} used / {total} total ({free} free)",
            f"Net I/O: ↑ {sent} | ↓ {recv}",
        ]
    )

    queue_line = ""
    try:
        q_map = getattr(_bot, "queue", None)
        if q_map:
            from bot.utils.queue_utils import estimate_queue_totals

            q_tot = estimate_queue_totals(q_map)
            q_pref = "~" if q_tot["approx"] else ""
            queue_line = (
                f"\n<b>🎬 Queue:</b> <code>{len(q_map)} job(s)</code> | "
                f"<b>⏳ Total ETA:</b> <code>{q_pref}{html_escape(q_tot['eta_str'])}</code> "
                f"(~<code>{html_escape(q_tot['finish_clock'])}</code>)"
            )
    except Exception:
        queue_line = ""

    text_html = (
        f"<b>🖥 Bot &amp; Server Status</b>\n\n"
        f"<pre><code>"
        f"CPU  {cpu_bar} {cpuUsage:.1f}%\n"
        f"RAM  {ram_bar} {memory.percent:.1f}%\n"
        f"DISK {disk_bar} {disk_pct:.1f}%"
        f"</code></pre>\n"
        f"<b>⏱ Bot Uptime:</b> <code>{html_escape(currentTime)}</code>\n"
        f"<b>💾 Free Disk:</b> <code>{html_escape(free)}</code> | "
        f"<b>🧠 Free RAM:</b> <code>{html_escape(get_readable_file_size(memory.available))}</code>"
        f"{queue_line}\n"
        f"{expandable_quote(ext_details)}"
    )
    await reply_message(event, text_html, quote=True, parse_mode="html", disable_preview=True)


async def health_cmd(event, args, client):
    """Live container health, cgroup RAM/vCPU, AIMD metrics, throughput & queue dashboard (`/health`)."""
    if not user_is_allowed(event.sender_id):
        return await event.delete()
    from bot.utils.telemetry import render_health_card

    text_html, buttons = render_health_card()
    await reply_message(
        event,
        text_html,
        buttons=buttons,
        quote=True,
        parse_mode="html",
        disable_preview=True,
    )


async def health_callback(client, query):
    """Handle `hlth_*` live `/health` Refresh button."""
    from bot.utils.callback_protocol import safe_callback_answer
    from bot.utils.telemetry import render_health_card

    user_id, _, _, _ = extract_callback_identity(query)
    if not user_is_allowed(user_id):
        return await safe_callback_answer(query, "You're not allowed to do this!", show_alert=True)
    text_html, buttons = render_health_card()
    await safe_callback_answer(query, "Health refreshed.")
    await edit_message(
        query,
        text_html,
        buttons=buttons,
        force=True,
        min_interval=0.0,
        parse_mode="html",
        disable_preview=True,
    )


def _start_buttons() -> list[list[Any]]:
    return [
        [ui_button("📚 Help & Commands", data="ihelp", style="primary")],
        [
            ui_button("Source (Original)", url="https://github.com/1Danish-00/compressorqueue"),
            ui_button("Developer (Original)", url="https://t.me/danish_00"),
        ],
        [ui_button("Fork Maintainer", url="https://t.me/Col_serra")],
    ]


def _build_start_text(user_id: Any, sender_name: str, owner_id: Any, owner_name: str) -> str:
    currentTime = tf(time.time() - botStartTime)
    greet = f"<b>👋 Hi {html_escape(sender_name)}</b>"
    alive = f"I've been alive for <code>{html_escape(currentTime)}</code> and I'm ready to encode videos!"
    if temp_is_allowed(user_id):
        return f"{greet}\n{alive}\n<i>(Temporary access active)</i>"
    if not user_is_allowed(user_id):
        owner_link = f'<a href="tg://user?id={owner_id}">{html_escape(owner_name)}</a>'
        return (
            f"{greet}\n"
            f"You're not allowed access to this bot.\n"
            f"Ask {owner_link} (nicely) to grant you access."
        )
    return f"{greet}\n{alive}"


async def start(event, args, client):
    """A function for the start command, accepts no arguments yet!"""
    sender_first = getattr(getattr(event, "sender", None), "first_name", None) or "there"
    user = event.sender_id
    if not user_is_owner(user) and event.is_private:
        if not pm_is_allowed(in_pm=True):
            return await event.delete()

    owner_id = conf.OWNER.split()[0]
    owner_name = "Owner"
    if not user_is_allowed(user) and not temp_is_allowed(user):
        try:
            priv = await event.client.get_entity(int(owner_id))
            owner_name = getattr(priv, "first_name", None) or "Owner"
        except Exception:
            owner_name = "Owner"

    msg = _build_start_text(user, sender_first, owner_id, owner_name)
    sent = await reply_message(
        event,
        msg,
        quote=True,
        buttons=_start_buttons(),
        parse_mode="html",
        disable_preview=True,
    )
    if sent is not None:
        register_nav_panel_owner(extract_chat_id(sent), extract_message_id(sent), user)


async def help(event, args, client):
    return await start(event, args, client)


async def ihelp(event):
    sender, _, _, _ = extract_callback_identity(event)
    buttons = []
    if user_is_allowed(sender):
        buttons.append([ui_button("📋 Commands", data="icommands", style="primary")])
    buttons.append([ui_button("🔙 Back", data="beck")])
    text_html = (
        "<b>⛩️ Video Encoder Bot</b>\n\n"
        "• Encodes videos with your custom <code>ffmpeg</code> or <code>HandBrakeCLI</code> settings.\n"
        "• Supports multi-pass templates, hardware-to-software fallback, smart highlight reels &amp; interactive track picking.\n\n"
        "Forward a video or send <code>/leech &lt;url&gt;</code> to queue a job."
        + (
            "\n\nClick <b>Commands</b> below to browse the command reference."
            if user_is_allowed(sender)
            else ""
        )
    )
    await edit_message(
        event,
        text_html,
        buttons=buttons,
        force=True,
        min_interval=0.0,
        parse_mode="html",
        disable_preview=True,
    )


async def beck(event):
    sender, _, _, _ = extract_callback_identity(event)
    if sender is None:
        sender = getattr(getattr(event, "query", None), "user_id", None) or getattr(
            event, "sender_id", None
        )
    from_user = getattr(event, "from_user", None) if _has_real_attr(event, "from_user") else None
    sender_attr = getattr(event, "sender", None) if _has_real_attr(event, "sender") else None
    sender_obj = from_user or sender_attr
    if sender_obj is None and hasattr(event, "get_sender"):
        try:
            sender_obj = await event.get_sender()
        except Exception:
            sender_obj = None
    raw_name = getattr(sender_obj, "first_name", None) if sender_obj is not None else None
    if not isinstance(raw_name, str) or not raw_name:
        raw_name = None
    sender_name = raw_name or str(sender or "User")

    owner_id = int(conf.OWNER.split()[0])
    owner_name = "Owner"
    if not user_is_allowed(sender) and not temp_is_allowed(sender):
        client = getattr(event, "client", None) or getattr(event, "_client", None) or tele
        try:
            priv = await tg_gate.get_cached_user(pyro, owner_id)
            if priv and getattr(priv, "first_name", None):
                owner_name = priv.first_name
            elif hasattr(client, "get_entity"):
                priv = await client.get_entity(owner_id)
                owner_name = getattr(priv, "first_name", "Owner")
        except Exception:
            owner_name = "Owner"

    msg = _build_start_text(sender, sender_name, owner_id, owner_name)
    await edit_message(
        event,
        msg,
        buttons=_start_buttons(),
        force=True,
        min_interval=0.0,
        parse_mode="html",
        disable_preview=True,
    )


async def temp_unauth(event, args, client):
    """
    Un-authorise a user or chat
    Requires either reply to message or user_id as args
    """
    sender = event.sender_id
    error = "Failed!,\nCan't remove from temporarily allowed users"
    if not user_is_owner(sender):
        return await event.reply("Not Happening.")
    if event.is_reply:
        rep_event = await event.get_reply_message()
        new_id = rep_event.sender_id
    else:
        if args is not None:
            args = args.strip()
            if args.lstrip("-").isdigit():
                new_id = int(args)
            else:
                return await event.reply(
                    f"What do you mean by  `{args}` ?\nneed help? send /unpermit"
                )
        else:
            return await event.reply(
                "Either reply to a message sent by the user you want to remove from temporarily allowed users or send /unpermit (user-id)\nExample:\n  /unpermit 123456"
            )
    if new_id == sender:
        return await event.reply("Why, oh why did you try to unpermit yourself?")
    if user_is_owner(new_id):
        return await event.reply(f"{error} because user is already a privileged user")
    if not user_is_allowed(new_id):
        return await event.reply(
            f"{error} because user is not in the temporary allowed user list"
        )
    try:
        new_user = await event.client.get_entity(new_id)
        new_user = new_user.first_name
    except Exception:
        new_user = new_id
    rm_temp_user(str(new_id))
    await save2db2()
    return await event.reply(
        f"Removed `{new_user}` from temporarily allowed users {enmoji()}"
    )


async def temp_auth(event, args, client):
    """
    Authorizes a chat or user,
    Requires either a reply to message or user_id as argument
    """
    sender = event.sender_id
    error = "Failed!,\nCan't add to temporarily allowed users"
    if not user_is_owner(sender):
        return await event.reply("Nope, not happening.")
    if event.is_reply:
        rep_event = await event.get_reply_message()
        new_id = rep_event.sender_id
    else:
        if args is not None:
            args = args.strip()
            if args.lstrip("-").isdigit():
                new_id = args
            else:
                return await event.reply(
                    f"What do you mean by  `{args}` ?\nneed help? send /permit"
                )
        else:
            return await event.reply(
                "Either reply to a message sent by the user you want to add to temporarily allowed users or send /permit (user-id)\nExample:\n  /permit 123456"
            )
    new_id = int(new_id)
    if new_id == sender:
        return await event.reply("Why, oh why did you try to permit yourself?")
    if user_is_owner(new_id):
        return await event.reply(f"{error} because user is already a privileged user")
    if user_is_allowed(new_id):
        return await event.reply(f"{error} because user is already added")
    try:
        new_user = await event.client.get_entity(new_id)
        new_user = new_user.first_name
    except Exception:
        new_user = new_id
    add_temp_user(str(new_id))
    await save2db2()
    return await event.reply(
        f"Added `{new_user}` to temporarily allowed users {enmoji()}"
    )


def build_icommands_view(tab: str = "queue", suffix: str = "") -> tuple[str, list[list[Any]]]:
    """Render categorized interactive command reference page and 2D tab buttons."""
    s = html_escape(suffix or "")
    norm_tab = (tab or "queue").strip().lower()
    if norm_tab not in ("queue", "media", "config", "admin", "all"):
        norm_tab = "queue"

    footer = (
        "\n\n<i>All above commands accept <code>-h</code> / <code>--help</code>. "
        "Prefixes <code>/</code> and <code>!</code> work on list/download/queue/top.</i>"
    )

    sections = {
        "queue": (
            "<b>🎬 Queue &amp; Encode Commands</b>\n\n"
            f"• <code>/add{s}</code> (<code>/releech{s}</code>) — Re-add replied video/command (supports <code>-pre</code>, <code>-target</code>, <code>-pri</code>, <code>-tonemap</code>, <code>-autocrop</code>, <code>-norm</code>, <code>-hardsub</code>, <code>-spoiler</code>, <code>-wm</code>)\n"
            f"• <code>/leech{s}</code> (<code>/l{s}</code>) — Queue direct HTTP or torrent URL\n"
            f"• <code>/qbleech{s}</code> (<code>/ql{s}</code>) — Queue magnet/torrent via qBittorrent\n"
            f"• <code>/select{s}</code> (<code>/s{s}</code>) — Pick files from active batch preview\n"
            f"• <code>/list{s}</code> — List files inside a torrent/magnet\n"
            f"• <code>/queue{s}</code> — View, edit (<code>-e</code>), promote (<code>-f</code>), parse (<code>-p</code>), or dry-run (<code>-dry</code>)\n"
            f"• <code>/top{s}</code> — Promote queued job index to run next\n"
            f"• <code>/sortq{s}</code> / <code>/move{s}</code> — Sort (<code>size|dur|name|series</code>) or move pending slots\n"
            f"• <code>/qfilter{s}</code> / <code>/qbulk{s}</code> / <code>/qundo{s}</code> — Query, bulk-mutate, and 1-step undo large queues\n"
            f"• <code>/qexport{s}</code> / <code>/qimport{s}</code> — Portable UTF-8 JSON backup &amp; restore (<code>merge|replace</code>)\n"
            f"• <code>/batch{s}</code> (<code>/gb{s}</code>) — View or live-preview queued batches\n"
            f"• <code>/pause{s}</code> (<code>/lock{s}</code>) — Pause/unpause bot encoding &amp; timer\n"
            f"• <code>/cancel{s}</code> (<code>/skip{s}</code>) — Cancel active Stage 2 encode/download (keeps Stage 3 upload safe)\n"
            f"• <code>/failed{s}</code> — Persistent dead-letter queue (Retry Transient / Clear Permanent)\n"
            f"• <code>/clear{s}</code> — Remove job index/range or <code>all</code> (auto pre-clear backup; confirms unless <code>-y</code>)\n"
            f"• <code>/clean{s}</code> (<code>/cancelall{s}</code>) — Stop active encodes &amp; wipe workspace (confirms unless <code>-y</code>)"
        ),
        "media": (
            "<b>✂️ Media Utility &amp; File Commands</b>\n\n"
            f"• <code>/sample{s}</code> (<code>/highlights{s}</code>, <code>/hl{s}</code>) — Multi-clip highlight montage\n"
            f"• <code>/sheet{s}</code> — Contact sheet thumbnail grid (<code>4x4</code>, <code>-doc</code>, <code>-auto</code>)\n"
            f"• <code>/crftest{s}</code> — Multi-point CRF sample benchmark &amp; size projector\n"
            f"• <code>/norm{s}</code> — EBU R128 2-pass linear audio normalization (fast video copy)\n"
            f"• <code>/hardsub{s}</code> — Burn embedded (<code>[idx|lang]</code>) or external <code>.srt/.ass</code> subtitles with MKV fonts\n"
            f"• <code>/compare{s}</code> — 3×4s SSIM/PSNR/VMAF + 2×2 zoomed 1:1 crop visual comparison\n"
            f"• <code>/trim{s}</code> — Cut time range or <code>-ch</code> chapter (<code>-enc</code> optional)\n"
            f"• <code>/split{s}</code> — Split video by <code>-m</code> minutes or <code>-ch</code> chapters\n"
            f"• <code>/tracks{s}</code> — Interactive stream picker, remux, or declarative <code>/tracks rule</code> auto-selector\n"
            f"• <code>/diff{s}</code> — Show Before → After technical diff of the latest (or Nth recent) encode\n"
            f"• <code>/history{s}</code> (<code>/estats{s}</code>) — Completed encode ledger, <code>stats [7d|30d|all]</code> &amp; charts\n"
            f"• <code>/download{s}</code> (<code>/dl{s}</code>) — Download file or link to workspace\n"
            f"• <code>/upload{s}</code> (<code>/ul{s}</code>) — Upload local file/folder or URL\n"
            f"• <code>/rename{s}</code> (<code>/rn{s}</code>) — Download, parse/rename &amp; upload\n"
            f"• <code>/mux{s}</code> — Remux/encode replied video with custom flags\n"
            f"• <code>/mediainfo{s}</code> (<code>/m{s}</code>) — Generate Telegraph MediaInfo report\n"
            f"• <code>/forward{s}</code> (<code>/fforward{s}</code>) — Forward replied message to <code>FCHANNEL</code>"
        ),
        "config": (
            "<b>⚙️ Presets, Filters &amp; Automation Commands</b>\n\n"
            f"• <code>/settings{s}</code> — Interactive v2 Control Panel (Pipeline, Media, Uploads, Guards, Perf) + <code>export</code>/<code>import</code>\n"
            f"• <code>/preset{s}</code> — Interactive named encoding preset switcher (<code>--check</code>, <code>-pre &lt;name&gt;</code>)\n"
            f"• <code>/autorule{s}</code> — Declarative auto-router (<code>list|add|del|test</code>: chat/re/size/height/dur → actions)\n"
            f"• <code>/capfmt{s}</code> — Rich non-eval caption template engine (<code>show|set|reset|test</code>)\n"
            f"• <code>/cleanname{s}</code> — Toggle smart filename cleaner (<code>on|off</code>: strips spam domains/old codec tags)\n"
            f"• <code>/testcmd{s}</code> — Dry-run validate an FFmpeg command against a 0.5s synthetic clip\n"
            f"• <code>/spoiler{s}</code> — Toggle Spoiler Privacy Mode across videos, galleries, sheets &amp; samples (or <code>-spoiler</code>)\n"
            f"• <code>/wm{s}</code> — Configure optional text/PNG watermark overlay (<code>text|set|pos|opacity|on|off</code>, or <code>-wm</code>)\n"
            f"• <code>/get{s}</code> / <code>/set{s}</code> / <code>/reset{s}</code> — View, set (<code>--check</code>), or reset active <code>ffmpeg</code> params (<code>-2</code>..<code>-4</code>)\n"
            f"• <code>/mget{s}</code> / <code>/mset{s}</code> — View, set, or reset (<code>reset</code>) default post-encode mux args\n"
            f"• <code>/setrename{s}</code> — Set/check/delete custom rename template\n"
            f"• <code>/name{s}</code> / <code>/vname{s}</code> / <code>/delname{s}</code> — Manage anime name replacement rules\n"
            f"• <code>/filter{s}</code> / <code>/vfilter{s}</code> / <code>/delfilter{s}</code> — Manage filename &amp; tag filters\n"
            f"• <code>/parse{s}</code> — Toggle <code>anilist</code>, <code>caption</code>, <code>smart_remux</code>, <code>hw_fallback</code>, <code>bloat_guard</code>\n"
            f"• <code>/showthumb{s}</code> — Display saved thumbnails (send photo to save)"
        ),
        "admin": (
            "<b>📡 RSS, Anime &amp; Admin Commands</b>\n\n"
            f"• <code>/rss{s}</code> — Subscribe (<code>-s</code>), list (<code>-l</code>), edit (<code>-e</code>), fetch (<code>-g</code>), delete (<code>-d</code>)\n"
            f"• <code>/anime{s}</code> — Fetch anime metadata from AniList (<code>-m</code> for MAL ID)\n"
            f"• <code>/airing{s}</code> — Get anime episode airing schedule\n"
            f"• <code>/start{s}</code> / <code>/help{s}</code> — Start screen &amp; interactive help menu\n"
            f"• <code>/ping{s}</code> — Check bot latency &amp; responsiveness\n"
            f"• <code>/status{s}</code> — Server CPU, RAM, disk, uptime &amp; queue total ETA\n"
            f"• <code>/health{s}</code> — Live container cgroup RAM/vCPU, AIMD, Upload Worker &amp; queue health card\n"
            f"• <code>/disk{s}</code> — Workspace disk usage &amp; safe temp/idle cleanup\n"
            f"• <code>/quiet{s}</code> — Toggle Quiet Mode, 60s pinned dashboard &amp; 25-job milestone digests\n"
            f"• <code>/window{s}</code> — Schedule daily Cairo-time encode window (<code>HH:MM-HH:MM</code> / <code>off</code>)\n"
            f"• <code>/digest{s}</code> — Schedule daily Cairo 24h digest (<code>HH:MM</code> / <code>now</code> / <code>off</code>)\n"
            f"• <code>/v{s}</code> — Toggle <code>v2</code>/<code>v3</code>/<code>v4</code> release tag on filenames\n"
            f"• <code>/groupenc{s}</code> — Toggle auto-encoding &amp; thumbnails inside groups\n"
            f"• <code>/permit{s}</code> / <code>/unpermit{s}</code> — Grant/revoke temporary user access\n"
            f"• <code>/logs{s}</code> — Fetch <code>Logs.txt</code>, live ring (<code>-err</code>), or filter (<code>-t</code>, <code>-e</code>, <code>-g</code>, <code>-s</code>)\n"
            f"• <code>/restart{s}</code> / <code>/update{s}</code> / <code>/nuke{s}</code> — Restart, git-update, or force-stop bot"
        ),
    }

    if norm_tab == "all":
        body = (
            "<b>📋 All Commands (Categorized)</b>\n\n"
            f"<b>🎬 Queue &amp; Encode:</b>\n<code>add{s}</code> (<code>releech</code>), <code>leech{s}</code> (<code>l</code>), <code>qbleech{s}</code> (<code>ql</code>), <code>select{s}</code> (<code>s</code>), <code>list{s}</code>, <code>queue{s}</code> (<code>-dry</code>), <code>top{s}</code>, <code>sortq{s}</code>, <code>move{s}</code>, <code>qfilter{s}</code>, <code>qbulk{s}</code>, <code>qundo{s}</code>, <code>qexport{s}</code>, <code>qimport{s}</code>, <code>batch{s}</code> (<code>gb</code>), <code>pause{s}</code> (<code>lock</code>), <code>cancel{s}</code> (<code>skip</code>), <code>failed{s}</code>, <code>clear{s}</code>, <code>clean{s}</code> (<code>cancelall</code>)\n\n"
            f"<b>✂️ Media Tools:</b>\n<code>sample{s}</code> (<code>highlights</code>, <code>hl</code>), <code>sheet{s}</code>, <code>crftest{s}</code>, <code>norm{s}</code>, <code>hardsub{s}</code>, <code>compare{s}</code>, <code>trim{s}</code>, <code>split{s}</code>, <code>tracks{s}</code>, <code>diff{s}</code>, <code>history{s}</code> (<code>estats</code>), <code>download{s}</code> (<code>dl</code>), <code>upload{s}</code> (<code>ul</code>), <code>rename{s}</code> (<code>rn</code>), <code>mux{s}</code>, <code>mediainfo{s}</code> (<code>m</code>), <code>forward{s}</code> (<code>fforward</code>)\n\n"
            f"<b>⚙️ Presets &amp; Automation:</b>\n<code>settings{s}</code>, <code>preset{s}</code>, <code>autorule{s}</code>, <code>capfmt{s}</code>, <code>cleanname{s}</code>, <code>testcmd{s}</code>, <code>spoiler{s}</code>, <code>wm{s}</code>, <code>get{s}</code>, <code>set{s}</code>, <code>reset{s}</code>, <code>mget{s}</code>, <code>mset{s}</code> (<code>reset</code>), <code>setrename{s}</code>, <code>name{s}</code>, <code>vname{s}</code>, <code>delname{s}</code>, <code>filter{s}</code>, <code>vfilter{s}</code>, <code>delfilter{s}</code>, <code>parse{s}</code>, <code>showthumb{s}</code>\n\n"
            f"<b>📡 RSS &amp; Admin:</b>\n<code>rss{s}</code>, <code>anime{s}</code>, <code>airing{s}</code>, <code>start{s}</code>, <code>help{s}</code>, <code>ping{s}</code>, <code>status{s}</code>, <code>health{s}</code>, <code>disk{s}</code>, <code>quiet{s}</code>, <code>window{s}</code>, <code>digest{s}</code>, <code>v{s}</code>, <code>groupenc{s}</code>, <code>permit{s}</code>, <code>unpermit{s}</code>, <code>logs{s}</code>, <code>restart{s}</code>, <code>update{s}</code>, <code>nuke{s}</code>"
        )
    else:
        body = sections[norm_tab]

    def _lbl(key: str, text: str) -> str:
        return f"• {text}" if norm_tab == key else text

    def _style(key: str) -> str | None:
        return "primary" if norm_tab == key else None

    buttons = [
        [
            ui_button(_lbl("queue", "🎬 Queue & Encode"), data="icmd_queue", style=_style("queue")),
            ui_button(_lbl("media", "✂️ Media Tools"), data="icmd_media", style=_style("media")),
        ],
        [
            ui_button(_lbl("config", "⚙️ Presets & Filters"), data="icmd_config", style=_style("config")),
            ui_button(_lbl("admin", "📡 RSS & Admin"), data="icmd_admin", style=_style("admin")),
        ],
        [
            ui_button(_lbl("all", "📋 All"), data="icmd_all", style=_style("all")),
            ui_button("🔙 Back", data="ihelp"),
        ],
    ]
    return body + footer, buttons


async def icommands(event, tab: str = "queue"):
    sender, _, _, _ = extract_callback_identity(event)
    if not user_is_allowed(sender):
        return
    s = conf.CMD_SUFFIX or str()
    text, buttons = build_icommands_view(tab=tab, suffix=s)
    await edit_message(
        event,
        text,
        buttons=buttons,
        force=True,
        min_interval=0.0,
        parse_mode="html",
        disable_preview=True,
    )
