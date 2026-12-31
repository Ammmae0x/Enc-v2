from bot.utils.file_io import file_io
import os
import shutil
import time
from typing import Any

import psutil

from bot import asyncio, botStartTime, config_lock, dt, pyro, tele, version_file
from bot.config import _bot, conf
from bot.fun.emojis import enmoji
from bot.utils.bot_commands import specs_for_category
from bot.utils.bot_utils import (
    get_readable_file_size,
    sync_to_async,
)
from bot.utils.bot_utils import time_formatter as tf
from bot.utils.callback_protocol import (
    extract_callback_identity,
    register_nav_panel_owner,
)
from bot.utils.db_utils import save2db2
from bot.utils.deployment_revision import runtime_revision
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
from bot.utils.ui_utils import (
    expandable_quote,
    html_escape,
    render_progress_bar,
    ui_button,
)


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


async def drain_cmd(event, args, client):
    from bot.utils.drain_state import drain_message, drain_status, set_drain

    if not user_is_owner(event.sender_id):
        return await event.delete()
    action = str(args or "").strip().lower()
    if action in ("on", "off"):
        from bot.utils.operations_audit import actor_scope

        with actor_scope(event.sender_id, "owner"):
            state = set_drain(action == "on", owner=event.sender_id)
    elif action in ("", "status"):
        state = drain_status()
    else:
        return await reply_message(event, "Usage /drain on|off|status")
    return await reply_message(event, drain_message(state))


async def status(event, args, client):
    """Gets status of bot and server where bot is hosted.
    Requires no arguments."""
    if not user_is_allowed(event.sender_id):
        return await event.delete()
    from bot.utils.disk_governor import headroom
    from bot.utils.drain_state import drain_message, drain_status

    disk_headroom = await file_io(headroom)
    revision = await file_io(runtime_revision, _bot.repo_branch)
    branch = revision.branch or "?"
    last_commit = "UNAVAILABLE"
    if revision.source != "railway" and await file_io(os.path.exists, ".git"):
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "log",
                "-1",
                "--date=short",
                "--pretty=format:%cd || %cr",
                *([revision.sha] if revision.sha else []),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode == 0:
                last_commit = stdout.decode(errors="replace").strip() or last_commit
        except BaseException as exc:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.communicate()
                except Exception:
                    await proc.wait()
            if not isinstance(exc, Exception):
                raise

    if await file_io(file_exists, version_file):
        from pathlib import Path
        vercheck = (await file_io(Path(version_file).read_text)).strip()
    else:
        vercheck = "Unknown"
    currentTime = tf(time.time() - botStartTime)
    ostime = tf(time.time() - psutil.boot_time())
    swap = psutil.swap_memory()
    total_b, used_b, free_b = await file_io(shutil.disk_usage, ".")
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
    mem_used_b = memory.used
    mem_total_b = memory.total
    mem_free_b = memory.available
    mem_pct = memory.percent
    cpu_label = f"{p_cores} physical / {t_cores} logical"
    try:
        from bot.utils.telemetry import collect_health_snapshot

        snap = collect_health_snapshot()
        if isinstance(snap, dict):
            s_mem = snap.get("memory") or {}
            if s_mem.get("limit_bytes"):
                mem_total_b = int(s_mem["limit_bytes"])
                mem_used_b = int(s_mem.get("used_bytes") or 0)
                mem_free_b = int(s_mem.get("free_bytes") or max(0, mem_total_b - mem_used_b))
                mem_pct = float(s_mem.get("pct") or (mem_used_b * 100.0 / mem_total_b if mem_total_b else 0.0))
            s_cpu = snap.get("cpu") or {}
            if s_cpu.get("vcpu_limit"):
                cpu_label = f"{s_cpu['vcpu_limit']:.2f} vCPU (cgroup) | host {p_cores}p/{t_cores}l"
    except Exception:
        pass

    cpu_bar = render_progress_bar(cpuUsage, width=8)
    ram_bar = render_progress_bar(mem_pct, width=8)
    disk_bar = render_progress_bar(disk_pct, width=8)

    commit_label = revision.label or last_commit
    if revision.source == "git" and last_commit != "UNAVAILABLE":
        commit_label += f" | {last_commit}"
    ext_details = "\n".join(
        [
            f"Version: {vercheck} ({branch}) | Commit: {commit_label}",
            f"Docker: {'Yes' if _bot.docker_deployed else 'No'} | System Uptime: {ostime}",
            f"Cores: {cpu_label}",
            f"RAM: {get_readable_file_size(mem_used_b)} / {get_readable_file_size(mem_total_b)} ({get_readable_file_size(mem_free_b)} free)",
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
        f"RAM  {ram_bar} {mem_pct:.1f}%\n"
        f"DISK {disk_bar} {disk_pct:.1f}%"
        f"</code></pre>\n"
        f"<b>⏱ Bot Uptime:</b> <code>{html_escape(currentTime)}</code>\n"
        f"<b>💾 Free Disk:</b> <code>{html_escape(free)}</code> | "
        f"<b>🧠 Free RAM:</b> <code>{html_escape(get_readable_file_size(mem_free_b))}</code>"
        f"\n<b>Media disk:</b> {get_readable_file_size(disk_headroom['free_bytes'])} free"
        f" · {disk_headroom['minimum_mb']} MiB minimum"
        f"\n<b>Drain:</b> {html_escape(drain_message(drain_status()))}"
        f"{queue_line}\n"
        f"{expandable_quote(ext_details)}"
    )
    await reply_message(event, text_html, quote=True, parse_mode="html", disable_preview=True)


async def health_cmd(event, args, client):
    """Live container health, cgroup RAM/vCPU, AIMD metrics, throughput & queue dashboard (`/health`)."""
    if not user_is_allowed(event.sender_id):
        return await event.delete()
    from bot.utils.telemetry import render_health_card, render_queue_runway

    raw_arg = str(args or "").strip().lower()
    if raw_arg == "runway":
        return await reply_message(event, render_queue_runway(), quote=True, parse_mode="html")
    if raw_arg in ("-mem", "mem"):
        from bot.utils.memory_forensics import render_health_mem_card

        text_html, buttons = await sync_to_async(render_health_mem_card)
        return await reply_message(
            event,
            text_html,
            buttons=buttons,
            quote=True,
            parse_mode="html",
            disable_preview=True,
        )
    text_html, buttons = await sync_to_async(render_health_card)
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
    text_html, buttons = await sync_to_async(render_health_card)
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


async def _change_permission(uid, grant):
    async with config_lock:
        users = list(_bot.temp_users)
        if (uid in users) == grant:
            return True
        if grant:
            users.append(uid)
        else:
            users.remove(uid)
        try:
            if await save2db2(users=users) is False:
                return False
        except Exception:
            return False
        _bot.temp_users[:] = users
        return True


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
    if not await _change_permission(str(new_id), False):
        return await event.reply("Failed to persist permissions.")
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
    if not await _change_permission(str(new_id), True):
        return await event.reply("Failed to persist permissions.")
    return await event.reply(
        f"Added `{new_user}` to temporarily allowed users {enmoji()}"
    )


_ICOMMANDS_TAB_HEADERS: dict[str, tuple[str, str]] = {
    "queue": ("🎬 Queue &amp; Encode Commands", "🎬 Queue &amp; Encode"),
    "media": ("✂️ Media Utility &amp; File Commands", "✂️ Media Tools"),
    "config": ("⚙️ Presets, Filters &amp; Automation Commands", "⚙️ Presets &amp; Automation"),
    "admin": ("📡 RSS, Anime &amp; Admin Commands", "📡 RSS &amp; Admin"),
}


def _render_icommands_section(category: str, suffix_escaped: str) -> str:
    header, _ = _ICOMMANDS_TAB_HEADERS[category]
    lines = [f"<b>{header}</b>", ""]
    for spec in specs_for_category(category):
        alias_part = ""
        if spec.aliases:
            alias_tags = ", ".join(
                f"<code>/{html_escape(alias)}{suffix_escaped}</code>"
                for alias in spec.aliases
            )
            alias_part = f" ({alias_tags})"
        desc_html = (
            spec.detail_html
            if spec.detail_html is not None
            else html_escape(spec.description)
        )
        lines.append(
            f"• <code>/{html_escape(spec.command)}{suffix_escaped}</code>{alias_part} — {desc_html}"
        )
    return "\n".join(lines)


def _render_icommands_all(suffix_escaped: str) -> str:
    blocks = ["<b>📋 All Commands (Categorized)</b>"]
    for category in ("queue", "media", "config", "admin"):
        _, short_label = _ICOMMANDS_TAB_HEADERS[category]
        entries: list[str] = []
        for spec in specs_for_category(category):
            item = f"<code>{html_escape(spec.command)}{suffix_escaped}</code>"
            notes: list[str] = [f"<code>{html_escape(a)}</code>" for a in spec.aliases]
            if spec.all_note:
                notes.append(f"<code>{html_escape(spec.all_note)}</code>")
            if notes:
                item += f" ({', '.join(notes)})"
            entries.append(item)
        blocks.append(f"<b>{short_label}:</b>\n{', '.join(entries)}")
    return "\n\n".join(blocks)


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

    if norm_tab == "all":
        body = _render_icommands_all(s)
    else:
        body = _render_icommands_section(norm_tab, s)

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
    s = conf.CMD_SUFFIX or ""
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
