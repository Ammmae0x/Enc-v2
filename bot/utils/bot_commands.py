"""Single source of truth for Telegram bot commands (`set_bot_commands`, `/commands`, README)."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

_log = logging.getLogger(__name__)
TELEGRAM_MAX_BOT_COMMANDS = 100
BOT_COMMAND_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_CMD_SUFFIX_CHARS_RE = re.compile(r"^[a-z0-9_]+$")
BOT_DESCRIPTION_MAX_LEN = 256


@dataclass(frozen=True)
class CommandSpec:
    """Metadata for one canonical user-facing bot command."""

    command: str
    description: str
    category: str  # "queue" | "media" | "config" | "admin"
    aliases: tuple[str, ...] = ()
    detail_html: str | None = None
    all_note: str | None = None


COMMAND_SPECS: tuple[CommandSpec, ...] = (
    # ---- Core / Quick Start (shown first in Telegram's / menu; grouped in Admin tab) ----
    CommandSpec(
        "start",
        "Start bot and open interactive help menu",
        "admin",
        detail_html="Start screen &amp; interactive help menu",
    ),
    CommandSpec(
        "help",
        "Show help and command reference",
        "admin",
        detail_html="Open interactive help &amp; command reference",
    ),
    CommandSpec(
        "ping",
        "Check bot latency and responsiveness",
        "admin",
        detail_html="Check bot latency &amp; responsiveness",
    ),
    CommandSpec(
        "status",
        "Show server CPU, RAM, disk, uptime, and queue ETA",
        "admin",
        detail_html="Server CPU, RAM, disk, uptime &amp; queue total ETA",
    ),
    CommandSpec(
        "health",
        "Show live container cgroup, AIMD, and pipeline health",
        "admin",
        detail_html="Live container cgroup RAM/vCPU, AIMD, Upload Worker &amp; queue health card",
    ),
    # ---- Queue & Encode ----
    CommandSpec(
        "queue",
        "View, edit, promote, or dry-run the encode queue",
        "queue",
        detail_html="View, edit (<code>-e</code>), promote (<code>-f</code>), parse (<code>-p</code>), or dry-run (<code>-dry</code>)",
        all_note="-dry",
    ),
    CommandSpec(
        "add",
        "Re-add replied media or leech command to queue",
        "queue",
        aliases=("releech",),
        detail_html=(
            "Re-add replied video/command (<code>-pre</code>, <code>-target</code>, <code>-pri</code>, "
            "<code>-tonemap</code>, <code>-autocrop</code>, <code>-norm</code>, <code>-hardsub</code>, "
            "<code>-spoiler</code>, <code>-wm</code>)"
        ),
    ),
    CommandSpec(
        "ladder",
        "Queue multi-resolution ladder encode from one download",
        "queue",
        detail_html="Single-download multi-resolution ladder (e.g. <code>/ladder 1080p,720p,480p</code>)",
    ),
    CommandSpec(
        "leech",
        "Queue direct HTTP or torrent URL via Aria2",
        "queue",
        aliases=("l",),
        detail_html="Queue direct HTTP or torrent URL via Aria2",
    ),
    CommandSpec(
        "qbleech",
        "Queue magnet or torrent via qBittorrent",
        "queue",
        aliases=("ql",),
        detail_html="Queue magnet/torrent via qBittorrent",
    ),
    CommandSpec(
        "select",
        "Select files from an active batch preview",
        "queue",
        aliases=("s",),
        detail_html="Pick files from active batch preview",
    ),
    CommandSpec(
        "list",
        "List files and indices inside a magnet or torrent",
        "queue",
        detail_html="List files inside a torrent/magnet",
    ),
    CommandSpec(
        "top",
        "Promote queued job index to run next",
        "queue",
        detail_html="Promote queued job index to run next",
    ),
    CommandSpec(
        "sortq",
        "Sort pending queue by size, duration, name, or series",
        "queue",
        detail_html="Sort pending slots (<code>size|dur|name|series</code>)",
    ),
    CommandSpec(
        "move",
        "Move a pending queue item to another slot",
        "queue",
        detail_html="Move pending item from slot A to slot B",
    ),
    CommandSpec("qplan", "Estimate queue runtime and storage savings", "queue"),
    CommandSpec("qinfo", "Estimate a queue job’s size, encode time and headroom", "queue"),
    CommandSpec(
        "qfilter",
        "Filter large queues with one-tap bulk actions",
        "queue",
        detail_html="Query large queues with 1-tap bulk actions",
    ),
    CommandSpec(
        "qbulk",
        "Run atomic bulk queue edits with 10m undo",
        "queue",
        detail_html="Atomic bulk queue mutation (<code>top|bottom|del|preset|target|pri</code>)",
    ),
    CommandSpec(
        "qundo",
        "Revert the last bulk queue edit within 10 minutes",
        "queue",
        detail_html="1-step undo of last bulk queue edit (10m window)",
    ),
    CommandSpec(
        "qexport",
        "Export UTF-8 JSON backup of queue and config",
        "queue",
        detail_html="Export portable UTF-8 JSON queue &amp; config backup",
    ),
    CommandSpec(
        "qimport",
        "Restore JSON queue backup (merge or replace)",
        "queue",
        detail_html="Restore replied JSON backup (<code>merge|replace</code>)",
    ),
    CommandSpec(
        "batch",
        "View or live-preview queued batches",
        "queue",
        aliases=("gb",),
        detail_html="View or live-preview queued batches",
    ),
    CommandSpec(
        "pause",
        "Pause or unpause encoding globally",
        "queue",
        aliases=("lock",),
        detail_html="Pause/unpause bot encoding &amp; timer",
    ),
    CommandSpec(
        "pauseafter",
        "Pause queue automatically after the current job finishes",
        "queue",
        detail_html="Arm/disarm auto-pause after active job finishes (<code>on|off|status</code>)",
    ),
    CommandSpec(
        "drain",
        "Finish active work and pause new jobs for deployment",
        "queue",
        detail_html="Toggle graceful drain (<code>on|off|status</code>)",
    ),
    CommandSpec(
        "cancel",
        "Cancel active encode or download safely",
        "queue",
        aliases=("skip",),
        detail_html="Cancel active Stage 2 encode/download (keeps Stage 3 upload safe)",
    ),
    CommandSpec(
        "failed",
        "Inspect, retry, or clear failed encode jobs",
        "queue",
        detail_html="Dead-letter queue (Retry Transient / Clear Permanent)",
    ),
    CommandSpec(
        "clear",
        "Remove queue index, range, or all with backup",
        "queue",
        detail_html="Remove index/range or <code>all</code> (auto backup; confirms unless <code>-y</code>)",
    ),
    CommandSpec(
        "clean",
        "Stop active encodes and wipe workspace files",
        "queue",
        aliases=("cancelall",),
        detail_html="Stop active encodes &amp; wipe workspace (confirms unless <code>-y</code>)",
    ),
    # ---- Media Studio & File Operations ----
    CommandSpec(
        "sample",
        "Generate multi-clip highlight sample montage",
        "media",
        aliases=("highlights", "hl"),
        detail_html="Multi-clip highlight montage",
    ),
    CommandSpec("preview", "Send a silent animated highlight from a replied video", "media"),
    CommandSpec(
        "sheet",
        "Generate tiled thumbnail contact sheet",
        "media",
        detail_html="Contact sheet thumbnail grid (<code>4x4</code>, <code>-doc</code>, <code>-auto</code>)",
    ),
    CommandSpec(
        "crftest",
        "Benchmark CRF values with projected output sizes",
        "media",
        detail_html="Multi-point CRF sample benchmark &amp; size projector",
    ),
    CommandSpec(
        "norm",
        "Normalize audio with EBU R128 2-pass loudnorm",
        "media",
        detail_html="EBU R128 2-pass linear audio normalization (fast video copy)",
    ),
    CommandSpec(
        "hardsub",
        "Burn embedded or external SRT/ASS subtitles",
        "media",
        detail_html="Burn embedded (<code>[idx|lang]</code>) or external <code>.srt/.ass</code> subtitles with MKV fonts",
    ),
    CommandSpec(
        "compare",
        "Run SSIM/PSNR/VMAF and 2x2 zoomed visual compare",
        "media",
        detail_html="3×4s SSIM/PSNR/VMAF + 2×2 zoomed 1:1 crop visual comparison",
    ),
    CommandSpec(
        "trim",
        "Cut a time range or chapter from a video",
        "media",
        detail_html="Cut time range or <code>-ch</code> chapter (<code>-enc</code> optional)",
    ),
    CommandSpec(
        "split",
        "Split video by minutes or chapters",
        "media",
        detail_html="Split video by <code>-m</code> minutes or <code>-ch</code> chapters",
    ),
    CommandSpec(
        "tracks",
        "Inspect or toggle streams and auto-track rules",
        "media",
        detail_html="Interactive stream picker, remux, or <code>/tracks rule</code> auto-selector",
    ),
    CommandSpec(
        "diff",
        "Show before and after technical diff of an encode",
        "media",
        detail_html="Show Before → After technical diff of latest (or Nth recent) encode",
    ),
    CommandSpec("abtest", "Compare 2–4 presets on a short clip", "media"),
    CommandSpec(
        "probe",
        "Inspect media streams, HDR, chapters, and preset advice",
        "media",
        detail_html="Smart pre-encode media inspector (streams, HDR, OP/ED chapters, preset &amp; CRF)",
    ),
    CommandSpec(
        "history",
        "View completed encode ledger, stats, and charts",
        "media",
        aliases=("estats", "stats"),
        detail_html="Completed encode ledger, <code>stats [7d|30d|all]</code> &amp; charts",
    ),
    CommandSpec(
        "download",
        "Download replied file or link to workspace",
        "media",
        aliases=("dl",),
        detail_html="Download file or link to workspace",
    ),
    CommandSpec(
        "upload",
        "Upload local file, folder, or URL to Telegram",
        "media",
        aliases=("ul",),
        detail_html="Upload local file/folder or URL",
    ),
    CommandSpec(
        "rename",
        "Download, parse or rename, and re-upload video",
        "media",
        aliases=("rn",),
        detail_html="Download, parse/rename &amp; upload",
    ),
    CommandSpec(
        "mux",
        "Remux or encode replied video with custom flags",
        "media",
        detail_html="Remux/encode replied video with custom flags",
    ),
    CommandSpec(
        "mediainfo",
        "Generate Telegraph MediaInfo report",
        "media",
        aliases=("m",),
        detail_html="Generate Telegraph MediaInfo report",
    ),
    CommandSpec(
        "forward",
        "Forward replied message to forward channel",
        "media",
        aliases=("fforward",),
        detail_html="Forward replied message to <code>FCHANNEL</code>",
    ),
    # ---- Presets, Automation, Naming & Filters ----
    CommandSpec("web", "Sign in to the dashboard or revoke sessions", "config"),
    CommandSpec("dashboard", "Open the Enc-v2 Telegram Mini App dashboard", "config"),
    CommandSpec("profile", "Save, switch, import or export workflow profiles", "config"),
    CommandSpec("qedit", "Edit pending jobs with inline controls", "queue"),
    CommandSpec("wrapped", "Generate weekly or monthly Wrapped visual report card", "config"),
    CommandSpec("backup", "Export or review a configuration backup", "config"),
    CommandSpec(
        "settings",
        "Open interactive live settings panel and JSON sync",
        "config",
        detail_html="Interactive v2 Control Panel (Pipeline, Media, Uploads, Guards, Perf) + <code>export</code>/<code>import</code>",
    ),
    CommandSpec(
        "preset",
        "Switch, save, or delete named encoding presets",
        "config",
        detail_html="Named encoding preset switcher (<code>--check</code>, <code>-pre &lt;name&gt;</code>)",
    ),
    CommandSpec(
        "autorule",
        "Manage declarative auto-routing rules for media",
        "config",
        aliases=("webhook",),
        detail_html="Declarative auto-router (<code>list|add|del|test</code>: chat/re/size/height/dur → actions)",
    ),
    CommandSpec(
        "capfmt",
        "Configure rich non-eval caption templates",
        "config",
        detail_html="Rich non-eval caption template engine (<code>show|set|reset|test</code>)",
    ),
    CommandSpec(
        "cleanname",
        "Toggle smart spam and codec filename cleaner",
        "config",
        detail_html="Toggle smart filename cleaner (<code>on|off</code>: strips spam/old codec tags)",
    ),
    CommandSpec(
        "testcmd",
        "Dry-run validate FFmpeg command on synthetic clip",
        "config",
        detail_html="Dry-run validate FFmpeg command against a 0.5s synthetic clip",
    ),
    CommandSpec(
        "spoiler",
        "Toggle Spoiler Privacy Mode across uploads",
        "config",
        detail_html="Toggle Spoiler Privacy Mode across videos, galleries, sheets &amp; samples",
    ),
    CommandSpec(
        "wm",
        "Configure optional text or PNG watermark overlay",
        "config",
        detail_html="Optional text/PNG watermark overlay (<code>text|set|pos|opacity|on|off</code>)",
    ),
    CommandSpec(
        "get",
        "Show active FFmpeg encoding command",
        "config",
        detail_html="View active <code>ffmpeg</code> params (<code>-2</code>..<code>-4</code>)",
    ),
    CommandSpec(
        "set",
        "Set custom FFmpeg encoding command",
        "config",
        detail_html="Set custom <code>ffmpeg</code> params (<code>--check</code>, <code>-2</code>..<code>-4</code>)",
    ),
    CommandSpec(
        "reset",
        "Reset active FFmpeg command to default",
        "config",
        detail_html="Reset active <code>ffmpeg</code> command to default",
    ),
    CommandSpec(
        "mget",
        "View active post-encode mux arguments",
        "config",
        detail_html="View active post-encode mux args",
    ),
    CommandSpec(
        "mset",
        "Set or reset post-encode mux arguments",
        "config",
        detail_html="Set or reset (<code>reset</code>) default post-encode mux args",
        all_note="reset",
    ),
    CommandSpec(
        "setrename",
        "Configure custom filename rename template",
        "config",
        detail_html="Set/check/delete custom rename template",
    ),
    CommandSpec(
        "name",
        "Add anime title replacement rule",
        "config",
        detail_html="Add anime name replacement rule",
    ),
    CommandSpec(
        "vname",
        "View anime title replacement rules",
        "config",
        detail_html="View anime name replacement rules",
    ),
    CommandSpec(
        "delname",
        "Delete an anime title replacement rule",
        "config",
        detail_html="Delete anime name replacement rule",
    ),
    CommandSpec(
        "filter",
        "Set global filename remove and tag filters",
        "config",
        detail_html="Set global filename &amp; tag filters",
    ),
    CommandSpec(
        "vfilter",
        "View active global filename filters",
        "config",
        detail_html="View active global filename filters",
    ),
    CommandSpec(
        "delfilter",
        "Delete global filename filters",
        "config",
        detail_html="Delete global filename filters",
    ),
    CommandSpec(
        "parse",
        "Toggle AniList, caption, smart remux, and guards",
        "config",
        detail_html="Toggle <code>anilist</code>, <code>caption</code>, <code>smart_remux</code>, <code>hw_fallback</code>, <code>bloat_guard</code>",
    ),
    CommandSpec(
        "showthumb",
        "Display saved thumbnails",
        "config",
        detail_html="Display saved thumbnails (send photo to save)",
    ),
    CommandSpec(
        "delthumb",
        "Delete saved custom thumbnail",
        "config",
        detail_html="Delete custom thumbnail and persist deletion",
    ),
    # ---- RSS, Anime & System Admin ----
    CommandSpec(
        "rss",
        "Subscribe, list, edit, fetch, or delete RSS feeds",
        "admin",
        detail_html="Subscribe (<code>-s</code>), list (<code>-l</code>), edit (<code>-e</code>), fetch (<code>-g</code>), delete (<code>-d</code>)",
    ),
    CommandSpec(
        "anime",
        "Fetch anime metadata from AniList",
        "admin",
        detail_html="Fetch anime metadata from AniList (<code>-m</code> for MAL ID)",
    ),
    CommandSpec(
        "airing",
        "Get anime episode airing schedule",
        "admin",
        detail_html="Get anime episode airing schedule",
    ),
    CommandSpec(
        "disk",
        "View workspace disk usage and run safe cleanup",
        "admin",
        detail_html="Workspace disk usage &amp; safe temp/idle cleanup",
    ),
    CommandSpec(
        "quiet",
        "Toggle Quiet Mode and 60s pinned live dashboard",
        "admin",
        detail_html="Toggle Quiet Mode, 60s pinned dashboard &amp; 25-job milestone digests",
    ),
    CommandSpec(
        "window",
        "Schedule daily active encode window",
        "admin",
        detail_html="Schedule daily Cairo-time encode window (<code>HH:MM-HH:MM</code> / <code>off</code>)",
    ),
    CommandSpec(
        "digest",
        "Schedule or send 24h encode summary digest",
        "admin",
        detail_html="Schedule daily Cairo 24h digest (<code>HH:MM</code> / <code>now</code> / <code>off</code>)",
    ),
    CommandSpec(
        "v",
        "Toggle v2, v3, or v4 release tag on filenames",
        "admin",
        detail_html="Toggle <code>v2</code>/<code>v3</code>/<code>v4</code> release tag on filenames",
    ),
    CommandSpec(
        "groupenc",
        "Toggle auto-encoding and thumbnails in groups",
        "admin",
        detail_html="Toggle auto-encoding &amp; thumbnails inside groups",
    ),
    CommandSpec(
        "permit",
        "Grant temporary user or chat access",
        "admin",
        detail_html="Grant temporary user/chat access",
    ),
    CommandSpec(
        "unpermit",
        "Revoke temporary user or chat access",
        "admin",
        detail_html="Revoke temporary user/chat access",
    ),
    CommandSpec(
        "logs",
        "Fetch Logs.txt, live error ring, or filtered logs",
        "admin",
        detail_html="Fetch <code>Logs.txt</code>, live ring (<code>-err</code>), or filter (<code>-t</code>, <code>-e</code>, <code>-g</code>, <code>-s</code>)",
    ),
    CommandSpec(
        "restart",
        "Clean workers and restart bot safely",
        "admin",
        detail_html="Clean workers &amp; restart bot safely",
    ),
    CommandSpec(
        "update",
        "Update status or prepare Railway deployment",
        "admin",
        detail_html="Railway status / prepare / cancel; local Git update &amp; restart",
    ),
    CommandSpec(
        "nuke",
        "Force-stop bot, torrents, and temp directories",
        "admin",
        detail_html="Force-stop bot, torrents &amp; temp dirs (confirms unless <code>-y</code>)",
    ),
)

BOT_COMMANDS: list[tuple[str, str]] = [
    (spec.command, spec.description) for spec in COMMAND_SPECS
]

BOT_COMMAND_ALIASES: dict[str, tuple[str, ...]] = {
    spec.command: spec.aliases for spec in COMMAND_SPECS if spec.aliases
}


def validate_bot_commands(
    commands: Sequence[tuple[str, str]] = BOT_COMMANDS,
) -> list[tuple[str, str]]:
    """Validate `(command, description)` pairs against Telegram Bot API rules."""
    validated: list[tuple[str, str]] = []
    seen: set[str] = set()
    for cmd, desc in commands:
        if not isinstance(cmd, str) or not BOT_COMMAND_RE.fullmatch(cmd):
            raise ValueError(f"Invalid Telegram bot command name: {cmd!r}")
        if not isinstance(desc, str) or not (1 <= len(desc) <= BOT_DESCRIPTION_MAX_LEN):
            raise ValueError(
                f"Invalid description length for /{cmd}: {len(desc) if isinstance(desc, str) else type(desc)}"
            )
        if cmd in seen:
            raise ValueError(f"Duplicate Telegram bot command: {cmd!r}")
        seen.add(cmd)
        validated.append((cmd, desc))
    if len(validated) > TELEGRAM_MAX_BOT_COMMANDS:
        raise ValueError(
            f"Telegram allows at most {TELEGRAM_MAX_BOT_COMMANDS} bot commands, got {len(validated)}"
        )
    return validated


def build_bot_commands(
    commands: Sequence[tuple[str, str]] | None = None,
    *,
    suffix: str = "",
) -> list[tuple[str, str]]:
    """Return validated `(command, description)` pairs, applying `suffix` when valid."""
    raw = BOT_COMMANDS if commands is None else commands
    clean_suffix = (suffix or "").strip()
    suffix_chars_ok = bool(clean_suffix and _CMD_SUFFIX_CHARS_RE.fullmatch(clean_suffix))
    if clean_suffix and not suffix_chars_ok:
        _log.warning(
            "[BotCommands] Ignoring invalid CMD_SUFFIX %r (must match [a-z0-9_]+); registering unsuffixed commands.",
            clean_suffix,
        )
    pairs: list[tuple[str, str]] = []
    skipped_overlong: list[str] = []
    for cmd, desc in raw:
        if not clean_suffix or not suffix_chars_ok:
            pairs.append((cmd, desc))
            continue
        effective = f"{cmd}{clean_suffix}"
        if not BOT_COMMAND_RE.fullmatch(effective):
            skipped_overlong.append(effective)
            continue
        pairs.append((effective, desc))
    if skipped_overlong:
        _log.warning(
            "[BotCommands] Skipped %d suffixed command(s) exceeding Telegram's 32-char limit: %s",
            len(skipped_overlong),
            ", ".join(skipped_overlong[:5]),
        )
    return validate_bot_commands(pairs)


def specs_for_category(category: str) -> list[CommandSpec]:
    """Return ordered `CommandSpec` entries belonging to one `/commands` category."""
    return [spec for spec in COMMAND_SPECS if spec.category == category]
