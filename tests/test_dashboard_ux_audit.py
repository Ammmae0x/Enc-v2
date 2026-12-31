"""Regression tests for the Mini App shell and consistent queue review."""

import shutil
import subprocess
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.web import api, queue_bulk, server, telegram_webapp


@pytest.mark.parametrize("enabled", [False, True])
async def test_miniapp_sdk_and_frame_headers_are_conditional(monkeypatch, enabled):
    monkeypatch.setattr(telegram_webapp, "is_enabled", lambda: enabled)
    async with TestClient(TestServer(server.create_app("test"))) as client:
        for path in ("/login", "/"):
            result = await client.get(path, headers={"Authorization": "Bearer test"})
            assert result.status == 200
            assert ("X-Frame-Options" in result.headers) is not enabled
            assert ("https://telegram.org/js/telegram-web-app.js" in await result.text()) is enabled
            assert ("https://telegram.org/js/telegram-web-app.js" in result.headers["Content-Security-Policy"]) is enabled
            assert ("https://web.telegram.org" in result.headers["Content-Security-Policy"]) is enabled


async def test_mixed_recovery_flags_agree_in_list_counts_and_bulk_review(monkeypatch):
    job = (123, 2)
    row = ["video.mkv", (123, None), ("v1", None, ("aria2", "None"), None, (False, "https://example.test/video"))]
    monkeypatch.setattr(_bot, "queue", {(123, 1): row, job: row})
    monkeypatch.setattr(_bot, "queue_meta", {job: {"host_paused": True, "subtitle_missing": True}})
    kwargs = {"page": "1", "status": "needs_subtitle"}
    listing = await api.snapshot("/api/queue", kwargs)
    assert listing["total"] == 1
    assert listing["items"][0]["stage"] == "needs_subtitle"
    assert listing["recovery_counts"]["needs_subtitle"] == 1
    reviews = queue_bulk.Reviews()
    for stage, count in (("needs_subtitle", 1), ("paused", 0)):
        result = await reviews.request(
            {"revision": _bot.queue_version, "action": "resume", "filters": {"status": stage}},
            "test-owner", "owner",
        )
        assert result["count"] == count


def test_dashboard_ux_node_regression():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard JS regressions")
    subprocess.run([node, str(Path(__file__).with_name("dashboard_ux_audit_regression.cjs"))], check=True, timeout=10)
