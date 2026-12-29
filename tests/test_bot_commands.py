"""Unit tests for auto-registering Telegram bot commands (`set_bot_commands`)."""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from wzgram.types import BotCommand
except ImportError:
    from pyrogram.types import BotCommand

from bot.config import _bot, conf
from bot.startup import after as after_mod
from bot.utils.bot_commands import (
    BOT_COMMAND_RE,
    BOT_COMMANDS,
    BOT_DESCRIPTION_MAX_LEN,
    COMMAND_SPECS,
    TELEGRAM_MAX_BOT_COMMANDS,
    build_bot_commands,
    validate_bot_commands,
)
from bot.workers.handlers.stuff import build_icommands_view

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_main_command_groups() -> list[list[str]]:
    """AST-parse `bot/__main__.py` to extract every registered command handler group."""
    src = (REPO_ROOT / "bot" / "__main__.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    groups: list[list[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            for sub in ast.walk(dec):
                if not isinstance(sub, ast.Call):
                    continue
                fn = sub.func
                if isinstance(fn, ast.Name) and fn.id == "command":
                    cmds = [
                        el.value
                        for el in sub.args[0].elts
                        if isinstance(el, ast.Constant) and isinstance(el.value, str)
                    ]
                    if cmds:
                        groups.append(cmds)
                elif isinstance(fn, ast.Attribute) and fn.attr == "command":
                    cmds = []
                    for el in sub.args[0].elts:
                        if isinstance(el, ast.JoinedStr) and el.values:
                            first = el.values[0]
                            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                                cmds.append(first.value)
                        elif isinstance(el, ast.Constant) and isinstance(el.value, str):
                            cmds.append(el.value)
                    if cmds:
                        groups.append(cmds)
    return groups


def _extract_readme_botfather_commands() -> list[tuple[str, str]]:
    """Extract `cmd - description` lines from README.md's `@BotFather` command list block."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    marker = re.search(r"^###\s+.*@BotFather.*$", readme, flags=re.MULTILINE)
    assert marker is not None, "README.md is missing an `@BotFather` command list heading"
    tail = readme[marker.end() :]
    block = re.search(r"```(?:text)?\s*\r?\n(.*?)\r?\n```", tail, flags=re.DOTALL)
    assert block is not None, "README.md `@BotFather` section is missing a fenced command block"

    pairs: list[tuple[str, str]] = []
    for raw_line in block.group(1).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        assert " - " in line, f"Malformed @BotFather line in README.md: {line!r}"
        cmd, desc = line.split(" - ", 1)
        pairs.append((cmd.strip(), desc.strip()))
    return pairs


def test_bot_commands_telegram_api_constraints():
    assert 1 <= len(BOT_COMMANDS) <= TELEGRAM_MAX_BOT_COMMANDS
    seen: set[str] = set()
    for cmd, desc in BOT_COMMANDS:
        assert BOT_COMMAND_RE.fullmatch(cmd), f"Invalid Telegram command: {cmd!r}"
        assert isinstance(desc, str) and desc == desc.strip()
        assert "\n" not in desc and "\r" not in desc
        assert 1 <= len(desc) <= BOT_DESCRIPTION_MAX_LEN
        assert cmd not in seen, f"Duplicate command in BOT_COMMANDS: {cmd!r}"
        seen.add(cmd)

    assert validate_bot_commands(BOT_COMMANDS) == BOT_COMMANDS


def test_validate_and_build_bot_commands_edge_cases():
    with pytest.raises(ValueError):
        validate_bot_commands([("BadCmd", "Uppercase not allowed")])
    with pytest.raises(ValueError):
        validate_bot_commands([("bad-cmd", "Hyphen not allowed")])
    with pytest.raises(ValueError):
        validate_bot_commands([("a" * 33, "Too long")])
    with pytest.raises(ValueError):
        validate_bot_commands([("ok", "")])
    with pytest.raises(ValueError):
        validate_bot_commands([("ok", "x" * 257)])
    with pytest.raises(ValueError):
        validate_bot_commands([("dup", "one"), ("dup", "two")])
    with pytest.raises(ValueError):
        validate_bot_commands([(f"cmd_{i}", f"desc {i}") for i in range(101)])

    # Valid CMD_SUFFIX is appended cleanly; invalid suffix falls back safely
    suffixed = build_bot_commands([("start", "Start"), ("ping", "Ping")], suffix="_2")
    assert suffixed == [("start_2", "Start"), ("ping_2", "Ping")]

    fallback = build_bot_commands([("start", "Start")], suffix="-BAD")
    assert fallback == [("start", "Start")]


def test_bot_commands_synced_with_main_handlers():
    handler_groups = _extract_main_command_groups()
    assert handler_groups, "Failed to extract any command handlers from bot/__main__.py"

    bot_cmd_names = [cmd for cmd, _ in BOT_COMMANDS]
    bot_cmd_set = set(bot_cmd_names)

    # Every registered handler group in bot/__main__.py must map to exactly 1 canonical BOT_COMMANDS entry
    for group in handler_groups:
        matches = [c for c in group if c in bot_cmd_set]
        assert len(matches) == 1, (
            f"Expected exactly 1 canonical BOT_COMMANDS entry for handler group {group}, got {matches}"
        )

    assert len(BOT_COMMANDS) == len(handler_groups)

    # Exact parity across all primary commands + aliases
    main_all_names = {c for group in handler_groups for c in group}
    spec_all_names = {
        name
        for spec in COMMAND_SPECS
        for name in (spec.command, *spec.aliases)
    }
    assert spec_all_names == main_all_names


def test_bot_commands_synced_with_readme_and_icommands():
    readme_pairs = _extract_readme_botfather_commands()
    assert readme_pairs == BOT_COMMANDS

    # Every BOT_COMMANDS entry must appear in its icommands() category tab AND the "all" tab
    tab_texts: dict[str, str] = {}
    for tab in ("queue", "media", "config", "admin", "all"):
        text, buttons = build_icommands_view(tab=tab, suffix="_suffix")
        assert len(text) < 3500, f"icommands tab {tab!r} exceeded 3500 chars ({len(text)})"
        assert buttons
        tab_texts[tab] = text

    all_plain, _ = build_icommands_view(tab="all", suffix="")
    for spec in COMMAND_SPECS:
        assert f"/{spec.command}_suffix" in tab_texts[spec.category]
        assert f"<code>{spec.command}</code>" in all_plain


@pytest.mark.asyncio
async def test_register_bot_commands_success_and_suffix(monkeypatch):
    fake_pyro = SimpleNamespace(
        is_connected=True,
        set_bot_commands=AsyncMock(return_value=True),
    )
    info_mock = MagicMock()
    warn_mock = MagicMock()
    monkeypatch.setattr(after_mod.LOGS, "info", info_mock)
    monkeypatch.setattr(after_mod.LOGS, "warning", warn_mock)
    monkeypatch.setattr(conf, "CMD_SUFFIX", "")

    ok = await after_mod.register_bot_commands(fake_pyro)
    assert ok is True
    assert fake_pyro.set_bot_commands.await_count == 1
    sent_cmds = fake_pyro.set_bot_commands.await_args.args[0]
    assert len(sent_cmds) == len(BOT_COMMANDS)
    assert all(isinstance(c, BotCommand) for c in sent_cmds)
    assert [(c.command, c.description) for c in sent_cmds] == BOT_COMMANDS
    info_mock.assert_any_call(
        f"[BotCommands] Registered {len(BOT_COMMANDS)} commands with Telegram"
    )
    assert warn_mock.call_count == 0

    # Verify valid CMD_SUFFIX propagates to registered BotCommand names
    fake_pyro.set_bot_commands.reset_mock()
    monkeypatch.setattr(conf, "CMD_SUFFIX", "_2")
    ok_suf = await after_mod.register_bot_commands(fake_pyro)
    assert ok_suf is True
    sent_suf = fake_pyro.set_bot_commands.await_args.args[0]
    assert sent_suf[0].command == f"{BOT_COMMANDS[0][0]}_2"


@pytest.mark.asyncio
async def test_register_bot_commands_non_fatal_on_timeout_and_errors(monkeypatch):
    warn_mock = MagicMock()
    monkeypatch.setattr(after_mod.LOGS, "warning", warn_mock)
    monkeypatch.setattr(conf, "CMD_SUFFIX", "")

    # 1. TimeoutError when RPC hangs beyond timeout
    async def _hang(_commands):
        await asyncio.sleep(1.0)

    slow_pyro = SimpleNamespace(is_connected=True, set_bot_commands=_hang)
    ok_timeout = await after_mod.register_bot_commands(slow_pyro, timeout=0.05)
    assert ok_timeout is False
    assert warn_mock.call_count == 1
    assert "[BotCommands]" in warn_mock.call_args.args[0]

    # 2. Generic / FloodWait-style exception is swallowed non-fatally
    warn_mock.reset_mock()
    err_pyro = SimpleNamespace(
        is_connected=True,
        set_bot_commands=AsyncMock(side_effect=RuntimeError("FLOOD_WAIT_30")),
    )
    ok_err = await after_mod.register_bot_commands(err_pyro)
    assert ok_err is False
    assert warn_mock.call_count == 1
    assert "FLOOD_WAIT_30" in warn_mock.call_args.args[0]


@pytest.mark.asyncio
async def test_register_bot_commands_guards_disconnected_or_invalid_client():
    # Real unstarted bot.pyro in unit tests has is_connected=None -> no live network call
    assert await after_mod.register_bot_commands(after_mod.pyro) is False

    disconnected = SimpleNamespace(
        is_connected=False,
        set_bot_commands=AsyncMock(side_effect=AssertionError("Must not call network")),
    )
    assert await after_mod.register_bot_commands(disconnected) is False
    assert disconnected.set_bot_commands.await_count == 0

    assert await after_mod.register_bot_commands(None) is False


@pytest.mark.asyncio
async def test_on_startup_calls_register_bot_commands_once(monkeypatch):
    orig_started = _bot.started
    _bot.started = False
    reg_mock = AsyncMock(return_value=True)
    sched_mock = MagicMock()
    entime_mock = SimpleNamespace(start=AsyncMock())
    ejob_mock = MagicMock()

    async def _fast_sleep(_sec):
        return None

    worker = None

    async def idle_worker():
        await asyncio.Event().wait()

    def track_worker(coro, name=None):
        nonlocal worker
        if name == "queue_worker":
            worker = asyncio.create_task(coro, name=name)
            return worker
        coro.close()

    try:
        with (
            patch.object(after_mod, "register_bot_commands", reg_mock),
            patch.object(after_mod, "scheduler", sched_mock),
            patch.object(after_mod, "init_encode_window_on_startup", MagicMock()),
            patch.object(after_mod, "init_daily_digest_on_startup", MagicMock()),
            patch.object(after_mod, "track_background_task", side_effect=track_worker),
            patch.object(after_mod, "_queue_worker_task", None),
            patch.object(after_mod, "something", idle_worker),
            patch.object(after_mod, "onstart", AsyncMock()),
            patch.object(after_mod, "onrestart", AsyncMock()),
            patch.object(after_mod, "entime", entime_mock),
            patch.object(after_mod, "ejob", ejob_mock),
            patch.object(after_mod.asyncio, "sleep", side_effect=_fast_sleep),
            patch("bot.workers.handlers.e_callbacks.log_callback_registry", MagicMock()),
            patch("bot.workers.handlers.settings.init_settings_on_startup", MagicMock()),
        ):
            await after_mod.on_startup()
        assert reg_mock.await_count == 1
        assert reg_mock.await_args.args == (after_mod.pyro,)
        assert _bot.started is True
    finally:
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        _bot.started = orig_started
