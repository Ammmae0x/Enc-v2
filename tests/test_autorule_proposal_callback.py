"""Malformed UI callback labels do not consume an otherwise ready proposal."""
from collections import OrderedDict
from unittest.mock import AsyncMock

import pytest

from bot.workers.handlers import automation


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["ar_unknown_mocktoken", "ar", "ar_apply_", None])
async def test_invalid_proposal_action_retains_proposal(monkeypatch, data):
    proposal = (1, automation.time.monotonic() + 60, "height>=1080 -> preset=test", "revision")
    monkeypatch.setattr(automation, "_RULE_PROPOSALS", OrderedDict({"mocktoken": proposal}))
    monkeypatch.setattr(automation, "user_is_owner", lambda user: True)
    monkeypatch.setattr("bot.utils.callback_protocol.extract_callback_identity", lambda q: (1, None, None, data))
    answered = AsyncMock()
    monkeypatch.setattr("bot.utils.callback_protocol.safe_callback_answer", answered)
    apply = AsyncMock()
    monkeypatch.setattr(automation, "change_config", apply)
    await automation.autorule_preview_callback(None, object())
    assert automation._RULE_PROPOSALS["mocktoken"] == proposal
    answered.assert_awaited_once()
    apply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action,expected", [("apply", "Rule applied."), ("cancel", "Proposal cancelled.")])
async def test_normal_proposal_buttons_complete_once(monkeypatch, action, expected):
    proposal = (1, automation.time.monotonic() + 60, "height>=1080 -> preset=test", "revision")
    monkeypatch.setattr(automation, "_RULE_PROPOSALS", OrderedDict({"mocktoken": proposal}))
    monkeypatch.setattr(automation, "user_is_owner", lambda user: True)
    monkeypatch.setattr(
        "bot.utils.callback_protocol.extract_callback_identity",
        lambda q: (1, None, None, f"ar_{action}_mocktoken"),
    )
    answered = AsyncMock()
    edited = AsyncMock()
    changed = AsyncMock(return_value=(True,))
    monkeypatch.setattr("bot.utils.callback_protocol.safe_callback_answer", answered)
    monkeypatch.setattr("bot.utils.msg_utils.edit_message", edited)
    monkeypatch.setattr(automation, "change_config", changed)
    query = object()
    await automation.autorule_preview_callback(None, query)
    assert not automation._RULE_PROPOSALS
    answered.assert_awaited_once_with(query, expected)
    edited.assert_awaited_once()
    assert changed.await_count == int(action == "apply")
