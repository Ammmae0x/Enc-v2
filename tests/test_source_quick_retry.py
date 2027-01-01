"""Quick codec actions must not encourage replay of unavailable sources."""
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.workers.auto.transcode_retry import can_quick_codec_retry
from bot.workers.handlers import e_callbacks


@pytest.mark.parametrize("reason,stored_category", [
    ("Cookie, login, or password required — only public non-paywalled videos are supported.", "ffmpeg_stream_compat"),
    ("HTTP 403 Forbidden", "transient_network"),
    ("HTTP 404 Not Found", "ffmpeg_stream_compat"),
    ("Video unavailable", "permanent_source_gone"),
])
async def test_blocked_source_omits_codec_buttons_and_refuses_existing_token(monkeypatch, reason, stored_category):
    qid = (123, 456)
    item = {"queue_id": qid, "job_entry": ["neutral", (1, None), []],
            "queue_meta": {"crf": 28}, "reason": reason, "err_type": "DOWNLOAD",
            "recovery_category": stored_category, "is_transient": True, "name": "neutral"}
    monkeypatch.setattr(e_callbacks, "_retry_tokens", OrderedDict())
    monkeypatch.setattr(_bot, "failed_jobs", [item])
    monkeypatch.setattr(_bot, "queue", OrderedDict())
    monkeypatch.setattr(_bot, "queue_meta", {})
    assert not can_quick_codec_retry(item)
    assert e_callbacks.retry_buttons(item, SimpleNamespace(chat_id=123, id=4)) == []
    assert not e_callbacks._retry_tokens
    # Existing/in-flight legacy token remains bound to the exact record and
    # chat, but source/policy classification blocks all three codec actions.
    e_callbacks._retry_tokens["legacy"] = (e_callbacks.time.monotonic() + 60, 123, 4, item)
    save = AsyncMock()
    monkeypatch.setattr("bot.utils.db_utils.save2db", save)
    for action in ("c", "m", "p"):
        result = await e_callbacks.retry_job(123456789, 123, 4, f"rjob_{action}_legacy")
        assert "Source authorization or replacement required" in result
    save.assert_not_awaited()
    assert _bot.failed_jobs == [item] and not _bot.queue and not _bot.queue_meta


async def test_auth_notice_still_sends_owner_explanation_without_markup(monkeypatch):
    item = {"name": "neutral", "err_type": "DOWNLOAD",
            "reason": "Cookie, login, or password required",
            "recovery_category": "auth_or_policy"}
    monkeypatch.setattr(conf, "OWNER", "123456789")
    tokens = OrderedDict()
    monkeypatch.setattr(e_callbacks, "_retry_tokens", tokens)
    execute = AsyncMock(return_value=SimpleNamespace(edit_reply_markup=AsyncMock()))
    monkeypatch.setattr(e_callbacks.tg_gate, "execute", execute)
    await e_callbacks.retry_notice(item, (SimpleNamespace(chat_id=123, id=4),))
    assert execute.await_count == 1
    assert "auth_or_policy" in execute.await_args.args[2]
    assert "Check source authorization" in execute.await_args.args[2]
    assert not tokens


def test_codec_failure_and_legacy_unclassified_remain_eligible(monkeypatch):
    monkeypatch.setattr(e_callbacks, "_retry_tokens", OrderedDict())
    message = SimpleNamespace(chat_id=123, id=4)
    for item in ({}, {"reason": "invalid stream mapping", "err_type": "ENCODE"}):
        assert can_quick_codec_retry(item)
        buttons = e_callbacks.retry_buttons(item, message)
        assert len(buttons) == 2 and sum(map(len, buttons)) == 3
    assert len(e_callbacks._retry_tokens) == 2
