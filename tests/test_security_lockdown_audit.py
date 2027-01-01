"""Regression tests for the audited dashboard and media input boundaries."""

import asyncio
import base64
import json
import logging
import time
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import feedparser
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import conf
from bot.utils import log_utils, preset_utils, rss_utils, watermark_utils, ytdlp_utils
from bot.web import auth, rbac, server, telegram_webapp
from bot.workers.downloaders.download import Downloader
from bot.workers.handlers import manage
from tests.dashboard_client import dashboard_post
from tests.test_milestone1_foundation import _sign_init_data


@pytest.mark.parametrize("parse", [rss_utils.feedparse, manage.feedparse])
@pytest.mark.parametrize("source", ["http://127.0.0.1", "/etc/passwd", b"/etc/passwd"])
def test_feedparse_treats_sources_as_data(monkeypatch, parse, source):
    http_get = Mock(side_effect=AssertionError("unexpected network request"))
    open_file = Mock(side_effect=AssertionError("unexpected file read"))
    monkeypatch.setattr(feedparser.http, "get", http_get)
    monkeypatch.setattr(feedparser.api, "open", open_file, raising=False)
    assert not parse(source).entries
    http_get.assert_not_called()
    open_file.assert_not_called()


@pytest.mark.parametrize("option", [
    ["-pre", "custom"], ["-pre:v", "custom"], ["-pass", "1"], ["-pass:v", "1"],
    ["-vf", "lut3d@instance=custom"], ["-vf", "removelogo=custom"], ["-vf", "arnndn=model=custom"],
    ["-x265-params", "pools=2:csv=custom"], ["-x264-params", "stats=custom"],
    ["-x264opts:v", "qpfile=custom"], ["-x265-params=analysis-save=custom"],
    ["-x265-params", "analysis-load=custom"], ["-x265-params", "lambda-file=custom"],
    ["-x265-params", "dhdr10-info=custom"],
    *[["-f", name] for name in ("stream_segment", "smoothstreaming", "hds", "webm_chunk", "singlejpeg")],
])
def test_template_rejects_file_io_options(option):
    argv = ["ffmpeg", "-i", "{}", *option, "{}"]
    assert preset_utils._check_unsafe_ffmpeg_template_tokens(argv, len(argv) - 1)


def test_operator_cannot_save_presets():
    permission = rbac.required_permission("POST", "/api/presets/save")
    assert rbac.role_allows("admin", permission)
    assert not rbac.role_allows("operator", permission)


async def test_telegram_replay_poll_and_persisted_revocation(monkeypatch):
    monkeypatch.setattr(conf, "OWNER", "999")
    monkeypatch.setattr(conf, "BOT_TOKEN", "123456:TEST-BOT-TOKEN")
    monkeypatch.setattr(telegram_webapp, "is_enabled", lambda: True)
    auth_date = int(time.time()) - 1
    data = _sign_init_data(conf.BOT_TOKEN, {"id": 999}, auth_date=auth_date)
    unused = _sign_init_data(conf.BOT_TOKEN, {"id": 999, "first_name": "Owner"}, auth_date=auth_date)

    async with TestClient(TestServer(server.create_app("test-key"))) as client:
        state = client.app[auth.KEY]
        key, challenge, _, _ = state.issue()
        state.pending[key]["approved"] = True
        gone = await client.get("/login/poll", params={"challenge_id": challenge})
        assert gone.status == 405 and key in state.pending
        path = "/api/auth/telegram"
        results = await asyncio.gather(
            dashboard_post(client, path, json={"init_data": data}),
            dashboard_post(client, path, json={"init_data": data}),
        )
        assert sorted(result.status for result in results) == [200, 401]
        assert (await dashboard_post(client, "/api/auth/revoke", json={"all": True})).status == 200
        assert (await dashboard_post(client, path, json={"init_data": unused})).status == 401
        cutoff = state.revoked_before

    async with TestClient(TestServer(server.create_app("test-key"))) as client:
        assert client.app[auth.KEY].revoked_before == cutoff
        assert (await dashboard_post(client, path, json={"init_data": unused})).status == 401


async def test_direct_http_download_skips_aria2(monkeypatch):
    dl = Downloader(uri="https://example.com/media.mp4")
    dl.aria2 = Mock()
    monkeypatch.setattr(dl, "log_download", AsyncMock())
    monkeypatch.setattr(dl, "wait", AsyncMock())
    monkeypatch.setattr(dl, "un_register", Mock())
    direct = AsyncMock(return_value=SimpleNamespace(name="media.mp4"))
    monkeypatch.setattr(dl, "_download_http_direct", direct)
    assert await dl.start2("media.mp4", None, None, None) is direct.return_value
    direct.assert_awaited_once_with("media.mp4", None)
    dl.aria2.add.assert_not_called()


def test_worker_diagnostics_exclude_provider_payload(monkeypatch):
    monkeypatch.setattr(log_utils, "_live_log_ring", deque(maxlen=10))
    monkeypatch.setattr(log_utils, "_live_log_seq", 0)
    logger = logging.Logger("test-provider")
    logger.addHandler(log_utils._LiveLogRingHandler())
    monkeypatch.setattr(ytdlp_utils, "LOGS", logger)
    canary = "provider-account-private-canary"
    generic = ytdlp_utils._log_worker_failure("download", 1, {"code": canary, "message": canary, "detail": canary})
    missing = ytdlp_utils._log_worker_failure("download", 1, {})
    auth = ytdlp_utils._log_worker_failure(
        "download", 1,
        {"code": "failed", "message": f"Login required: {canary}", "detail": f"https://private.invalid/{canary}"},
    )
    rate = ytdlp_utils._log_worker_failure("extract", 1, {"code": "failed", "http_status": 429})
    height = ytdlp_utils._log_worker_failure("download", 1, {"code": "height"})
    rows = log_utils.get_recent_live_logs()
    assert rows and "code=unknown" in str(rows)
    assert generic["category"] == missing["category"] == "failed"
    assert auth["category"] == "cookie_required"
    assert rate["category"] == "rate_limited"
    assert height["category"] == "height_cap"
    assert "category=failed" in str(rows)
    assert "category=cookie_required" in str(rows)
    assert "category=rate_limited" in str(rows)
    assert "category=height_cap" in str(rows)
    assert canary not in str(rows) and "private.invalid" not in str(rows)


def test_watermark_image_header_and_confinement(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    cfg_path = tmp_path / "watermark.json"
    outside = tmp_path / "outside.png"
    (fonts / "escape.png").symlink_to(outside)
    png = b"\x89PNG\r\n\x1a\nbody"

    for path, payload, expected in [
        (outside, png, False),
        (fonts / "escape.png", png, False),
        (fonts / "not-an-image.png", b"invalid image", False),
        (fonts / "watermark.png", png, True),
    ]:
        cfg_path.write_text(json.dumps({
            "mode": "image",
            "image_path": str(path),
            "image_b64": base64.b64encode(payload).decode(),
        }))
        assert watermark_utils.restore_watermark_image_if_needed(str(cfg_path)) is expected
    assert not outside.exists()
    assert not (fonts / "not-an-image.png").exists()
    assert (fonts / "watermark.png").read_bytes() == png
