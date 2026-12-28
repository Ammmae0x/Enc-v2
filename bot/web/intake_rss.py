"""Implementation for intake rss."""

from __future__ import annotations

from . import intake as facade


def _parse_filter_expr(raw: facade.Any) -> list[list[str]]:
    if raw is None:
        return []
    if not isinstance(raw, str):
        raise facade.APIError("Filter expression must be a string", 400)
    text = raw.strip()
    if not text or text.casefold() in ("off", "disable"):
        return []
    groups: list[list[str]] = []
    for chunk in text.split("|"):
        alts = [part.strip() for part in chunk.split(" or ") if part.strip()]
        if alts:
            groups.append(alts)
    return groups


def _format_filter_expr(groups: facade.Any) -> str:
    if not isinstance(groups, list) or not groups:
        return ""
    parts = []
    for grp in groups:
        if isinstance(grp, list) and grp:
            parts.append(" or ".join(str(x) for x in grp))
    return " | ".join(parts)


def _extract_command_preset(cmd: str) -> str | None:
    try:
        tokens = facade.shlex.split(cmd or "")
    except ValueError:
        tokens = (cmd or "").split()
    for idx, tok in enumerate(tokens):
        if tok == "-pre" and idx + 1 < len(tokens):
            return tokens[idx + 1].strip() or None
        if tok.startswith("-pre="):
            return tok.split("=", 1)[1].strip() or None
    return None


def _serialize_rss_feed(title: str, data: dict[str, facade.Any]) -> dict[str, facade.Any]:
    cmd = str(data.get("command") or "/l")
    # Legacy subscriptions may store a scalar chat or chat:topic route.
    # The sender accepts both scalar and list forms; project them as a list.
    raw_chat = data.get("chat") or [None]
    chats = list(raw_chat) if isinstance(raw_chat, (list, tuple)) else [raw_chat]
    return {
        "title": title,
        "link": str(data.get("link") or ""),
        "last_feed": str(data.get("last_feed") or ""),
        "last_title": str(data.get("last_title") or ""),
        "command": cmd,
        "preset": facade._extract_command_preset(cmd),
        "direct": bool(data.get("direct", True)),
        "paused": bool(data.get("paused", False)),
        "inf": facade._format_filter_expr(data.get("inf")),
        "exf": facade._format_filter_expr(data.get("exf")),
        "chat": chats,
    }


def _rss_check_running() -> bool:
    return facade.rss_utils.rss_poll_running() or bool(facade._rss_check_task is not None and not facade._rss_check_task.done())


async def rss_snapshot() -> dict[str, facade.Any]:
    async with facade.rss_dict_lock:
        items = [
            facade._serialize_rss_feed(title, dict(data or {}))
            for title, data in (facade._bot.rss_dict or {}).items()
        ]
    rss_chat = str(getattr(facade.conf, "RSS_CHAT", "") or "").strip()
    return {
        "total": len(items),
        "running": facade._rss_check_running(),
        "rss_chat_configured": bool(rss_chat and rss_chat != "0"),
        "presets": list(await facade.asyncio.to_thread(facade.preset_utils.load_presets)),
        "items": items,
    }


async def rss_action(action: str, data: dict[str, facade.Any]) -> dict[str, facade.Any]:

    if action == "add":
        raw_title = data.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise facade.APIError("Feed title is required", 400)
        title = raw_title.strip()
        if len(title) > 80 or any(ord(ch) < 32 for ch in title):
            raise facade.APIError("Feed title must be 1-80 printable characters", 400)

        clean_url = await facade.resolve_and_validate_public_http_url(
            data.get("url") or data.get("link"), fail_closed_on_dns_error=True
        )

        raw_cmd = data.get("command")
        if raw_cmd is None or (isinstance(raw_cmd, str) and not raw_cmd.strip()):
            cmd = "/l"
        elif isinstance(raw_cmd, str):
            cmd = raw_cmd.strip()
            head = cmd.split(maxsplit=1)[0].lower()
            if head not in facade._ALLOWED_RSS_COMMANDS:
                raise facade.APIError(
                    "Command must start with /l, /leech, /ql, or /qbleech", 400
                )
        else:
            raise facade.APIError("Command must be a string", 400)

        raw_preset = data.get("preset")
        if raw_preset is not None and not isinstance(raw_preset, str):
            raise facade.APIError("Preset must be a string", 400)
        wanted_pre = (raw_preset or "").strip()
        if wanted_pre:
            available = await facade.asyncio.to_thread(facade.preset_utils.load_presets)
            low = wanted_pre.lower()
            if low not in available:
                raise facade.APIError(f"Unknown preset {wanted_pre!r}", 400)
            if facade._extract_command_preset(cmd) is None:
                cmd = f"{cmd} -pre {low}"

        inf_lists = facade._parse_filter_expr(data.get("inf"))
        exf_lists = facade._parse_filter_expr(data.get("exf"))
        paused = bool(data.get("paused", False))
        direct = bool(
            data["direct"]
            if isinstance(data.get("direct"), bool)
            else getattr(facade.conf, "RSS_DIRECT", True)
        )

        entry = {
            "link": clean_url,
            "last_feed": "",
            "last_title": "",
            "chat": [None],
            "command": cmd,
            "direct": direct,
            "inf": inf_lists,
            "exf": exf_lists,
            "paused": paused,
            "init_cursor_only": True,
            "allow_rss_spam": False,
        }

        async with facade.rss_dict_lock:
            if title in facade._bot.rss_dict:
                raise facade.APIError(f"RSS feed {title!r} already exists", 409)
            if not await facade.rss_utils.persist_rss_locked(title, entry, facade.db_utils.save2db2):
                raise facade.web.HTTPServiceUnavailable()
        if not paused:
            facade._resume_rss_scheduler()
        return {"ok": True, "title": title, "feed": facade._serialize_rss_feed(title, entry)}

    if action == "delete":
        if data.get("confirm") is not True:
            raise facade.APIError("Confirmation required", 400)
        raw_title = data.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise facade.APIError("Feed title is required", 400)
        title = raw_title.strip()
        async with facade.rss_dict_lock:
            if title not in facade._bot.rss_dict:
                raise facade.APIError(f"RSS feed {title!r} not found", 404)
            if not await facade.rss_utils.persist_rss_locked(title, None, facade.db_utils.save2db2):
                raise facade.web.HTTPServiceUnavailable()
        return {"ok": True, "title": title}

    if action == "toggle":
        raw_title = data.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise facade.APIError("Feed title is required", 400)
        title = raw_title.strip()
        explicit_paused = data.get("paused")
        if explicit_paused is not None and not isinstance(explicit_paused, bool):
            raise facade.APIError("'paused' must be a boolean", 400)
        async with facade.rss_dict_lock:
            feed = facade._bot.rss_dict.get(title)
            if feed is None:
                raise facade.APIError(f"RSS feed {title!r} not found", 404)
            new_paused = (
                explicit_paused
                if explicit_paused is not None
                else not bool(feed.get("paused", False))
            )
            # An idempotent request must preserve the in-flight poll's feed identity.
            # Otherwise a redundant Resume can invalidate its successful delivery cursor.
            if new_paused != bool(feed.get("paused", False)) and not await facade.rss_utils.persist_rss_locked(
                title, dict(feed, paused=new_paused), facade.db_utils.save2db2
            ):
                raise facade.web.HTTPServiceUnavailable()
        if not new_paused:
            facade._resume_rss_scheduler()
        return {"ok": True, "title": title, "paused": new_paused}

    if action == "check":
        already_running = {"ok": True, "started": False, "running": True,
                           "message": "RSS check is already running"}
        if facade._rss_check_running():
            return already_running
        async with facade.rss_dict_lock:
            has_feeds = bool(facade._bot.rss_dict)
        # Another manual or scheduled poll may have started during the lock wait.
        if facade._rss_check_running():
            return already_running
        if not has_feeds:
            return {
                "ok": True,
                "started": False,
                "running": False,
                "message": "No RSS feeds configured",
            }
        rss_chat = str(getattr(facade.conf, "RSS_CHAT", "") or "").strip()
        if not rss_chat or rss_chat == "0":
            raise facade.APIError("RSS_CHAT is not configured", 400)

        async def _run_poll() -> None:
            try:
                await facade.rss_utils.rss_monitor()
            except Exception as exc:  # noqa: BLE001
                facade.LOGS.warning("[WebRSS] Manual RSS poll failed: %s", exc)
            finally:
                if facade._rss_check_task is facade.asyncio.current_task():
                    facade._rss_check_task = None

        facade._rss_check_task = facade.bot_utils.track_background_task(
            _run_poll(), name="web_rss_check"
        )
        return {"ok": True, "started": True, "running": True}

    raise facade.web.HTTPNotFound()
