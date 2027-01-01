"""One public source-access failure event, without altering recovery semantics."""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import host_circuit_breaker as cb, media_registry, ytdlp_utils
from bot.utils.download_errors import ReportedSourceAccessFailure
from bot.workers.auto import transcode_retry as retry


@pytest.mark.parametrize("raw,status,category", [
    ("Sign in to view", None, "cookie_required"),
    ("Unauthorized", 401, "auth_required"),
    ("Verify you are human", 403, "js_wall"),
    ("Video unavailable in your country", 403, "geo_blocked"),
    ("HTTP Error 403 Forbidden", 403, "forbidden"),
    ("Too many requests", 429, "rate_limited"),
    ("Unexpected failure", None, "failed"),
])
def test_worker_error_preserves_summary_and_http_retry_metadata(raw, status, category):
    classified = media_registry.classify_media_error(raw, http_status=status)
    assert classified["category"] == category
    error = ytdlp_utils._public_worker_error(classified, {"http_status": status, "retry_after": "17"})
    assert isinstance(error, ReportedSourceAccessFailure) is (category in {"cookie_required", "auth_required", "js_wall", "geo_blocked"})
    plain = RuntimeError(str(error))
    plain.status = status
    plain.headers = {"Retry-After": "17"}
    assert error.status == status and error.headers == plain.headers
    assert cb._failure(error) == cb._failure(plain)
    assert retry.download_retry_scope(str(error), host="example.test") == retry.download_retry_scope(str(plain), host="example.test")
    if category != "failed":
        assert str(error) == classified["summary"]


@pytest.mark.parametrize("typed", [True, False])
def test_deduplicate_only_already_reported_access_error(monkeypatch, typed):
    from bot.workers import downloaders

    classified = media_registry.classify_media_error("Sign in to view")
    error = ytdlp_utils._public_worker_error(classified, {})
    if not typed:
        error = RuntimeError(str(error))
    facade = SimpleNamespace(
        asyncio=asyncio, time=SimpleNamespace(time=lambda: 1),
        safe_join_under=lambda *args: "/neutral", logger=AsyncMock(),
    )
    monkeypatch.setattr(downloaders, "download", facade, raising=False)
    monkeypatch.setattr(cb, "with_mirrors", AsyncMock(side_effect=error))
    path = Path(__file__).resolve().parents[1] / "bot/workers/downloaders/download_ytdlp.py"
    spec = importlib.util.spec_from_file_location("bot.workers.downloaders._reported_access_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    d = module.YtDlp()
    d.log_download, d.clean_download = AsyncMock(), AsyncMock()
    d.un_register = Mock()
    d.uri, d.yt_height, d.dl_folder = "https://example.test/video", 720, "/tmp"
    d.dashboard_progress = SimpleNamespace(display_name="neutral")
    d.download_error = None
    assert asyncio.run(d.start2("neutral", None, None, None)) is None
    assert d.download_error == classified["summary"]
    assert not d.host_cooldown_deferred
    d.clean_download.assert_awaited_once()
    d.un_register.assert_called_once()
    assert facade.logger.await_count == int(not typed)
