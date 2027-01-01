"""Regression for Telegram log pages with entity and UTF-16 boundaries."""
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock

import pytest

from bot.utils.ui_utils import html_escape, utf16_len
from bot.workers.handlers import rebut


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "title"), [
    ("X" * 3399 + "&rest", "<b>Logs</b>"),
    ("X" * 3398 + "<rest", "<b>Logs</b>"),
    ("X" * 3399 + ">rest", "<b>Logs</b>"),
    ("😀" * 3000, "<b>Logs</b>"),
    ("ع" * 4000 + "💡&<", "<b>Logs</b>"),
    ("Y" * 3400, "<b>Search:</b> " + html_escape("&" * 1000)),
    ("X" * 5000, "<b>Logs</b>"),
    ("normal log & <tag>", "<b>Logs</b>"),
    ("middle\n" * 700 + "last", "<b>Logs</b>"),
])
async def test_log_pages_preserve_text_and_valid_entities(monkeypatch, body, title):
    send = AsyncMock(return_value=None)
    monkeypatch.setattr(rebut, "reply_message", send)
    monkeypatch.setattr(rebut.asyncio, "sleep", AsyncMock())
    await rebut._send_log_chunks(object(), title, body)
    pages = [call.args[1] for call in send.await_args_list]
    reconstructed = []
    for page in pages:
        assert utf16_len(page) <= 4096
        node = ET.fromstring("<root>" + page + "</root>")
        reconstructed.append(node.find("pre/code").text or "")
    assert "".join(reconstructed) == body.strip()
    assert all(call.kwargs["parse_mode"] == "html" for call in send.await_args_list)


@pytest.mark.asyncio
async def test_empty_log_result_keeps_safe_title(monkeypatch):
    send = AsyncMock(return_value=None)
    monkeypatch.setattr(rebut, "reply_message", send)
    await rebut._send_log_chunks(object(), "<b>Search:</b> " + html_escape("&" * 1000), "")
    assert utf16_len(send.await_args.args[1]) <= 4096
    assert "No matching log lines found." in send.await_args.args[1]
    ET.fromstring("<root>" + send.await_args.args[1] + "</root>")
