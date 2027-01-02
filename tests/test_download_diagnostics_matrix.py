"""Reproducible diagnostic matrix, false login-required tests, and durability rollback regressions (PR 2)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web

from bot.utils import (
    db_utils,
    download_errors,
    media_registry as mr,
    quarantine_utils,
    ytdlp_utils,
)
from bot.workers.auto import transcode_retry as tr


@pytest.mark.parametrize(
    ("message", "http_status", "expected_cat", "expected_login_eligible"),
    [
        # False login-required / 403 qualifier cases
        ("HTTP 403 Signature expired", 403, "signed_url_expired", False),
        ("HTTP 403 NoSuchKey: object does not exist", 403, "expired_or_404", False),
        ("HTTP 403 rate limit exceeded", 403, "forbidden", False),
        ("HTTP 403 login unavailable", 403, "forbidden", False),
        ("rate limit exceeded", None, "rate_limited", False),
        ("HTTP 403 Forbidden (datacenter IP blocked)", 403, "forbidden", False),
        ("Failed to load cookies file", None, "cookie_config_error", False),
        ("Invalid cookies file format", None, "cookie_config_error", False),
        ("Cloudflare 503 Service Unavailable", 503, "rate_limited", False),
        ("DRM protected Widevine stream", None, "drm_protected", False),
        ("Disk quota exceeded (EDQUOT)", None, "disk_space", False),
        ("Invalid URL: missing scheme", None, "malformed_url", False),
        ("HTML5 player unsupported", None, "unsupported", False),
        ("hostname not found", None, "failed", False),
        ("FileNotFoundError: local temp", None, "failed", False),
        # Genuine access / block taxonomy
        ("Sign in to view this video", None, "cookie_required", True),
        ("HTTP 401 Unauthorized", 401, "auth_required", True),
        ("Video behind a paywall; login required", None, "paywall", False),
        ("Sign in to confirm your age", None, "age_verification_required", False),
        ("Geo-blocked in your region", None, "geo_blocked", False),
        ("Cloudflare Just a moment Turnstile challenge", None, "js_wall", False),
        ("Destination blocked by SSRF guard", None, "ssrf_blocked", False),
        ("certificate verify failed", None, "tls_error", False),
        ("No video formats found!", None, "extractor_no_formats", False),
        ("HTTP 410 Gone", 410, "expired_or_404", False),
    ],
)
def test_diagnostic_matrix_avoids_false_login_classifications(
    message, http_status, expected_cat, expected_login_eligible
):
    classified = mr.classify_media_error(message, http_status=http_status)
    assert classified["category"] == expected_cat
    rec = {
        "reason": classified["summary"],
        "error_category": classified["category"],
        "err_type": "DOWNLOAD",
        "job_entry": ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://example.test/v"))],
    }
    assert tr.is_login_eligible_for_auth_session(rec) is expected_login_eligible


def test_truncated_403_bytes_and_policy_substrings_not_auth_blocked():
    # Byte counts like 403/1000 bytes must never be misread as HTTP 403.
    reason = "HTTP download truncated (403/1000 bytes)"
    assert tr.recovery_category(reason, "DOWNLOAD") != "auth_or_policy"
    rec = {
        "reason": reason,
        "err_type": "DOWNLOAD",
        "job_entry": ["clip.mp4", (1, None), ("v", "f", ("http", "None"), None, (True, "https://example.test/v.mp4"))],
    }
    assert tr.is_source_access_blocked(rec) is False

    # Bare "policy", "killed", and "4130" must not trigger false auth/OOM/upload errors.
    assert tr.recovery_category("redirect policy rejected cross-scheme hop", "DOWNLOAD") != "auth_or_policy"
    assert tr.classify_failure_category("User cancelled; line 4130", "ENCODE")[0] == "CODEC_CONFIG"


def test_public_worker_error_fallback_has_no_height_cap_poisoning():
    err = ytdlp_utils._public_worker_error(
        {"category": "failed", "summary": "raw failed"},
        {"code": "failed", "http_status": 502, "retry_after": "15"},
    )
    assert "height cap" not in str(err).lower()
    assert mr.classify_media_error(str(err))["category"] != "height_cap"
    assert err.error_category == "failed"
    assert err.http_status == 502
    assert err.headers == {"Retry-After": "15"}


@pytest.mark.parametrize(
    "summary",
    [
        "Unsupported URL or no playable extractor matched.",
        "Malformed or invalid URL — check the link syntax.",
        "Live streams are not supported.",
        "Video resolution exceeds the requested quality cap.",
        "DRM-protected media cannot be downloaded or bypassed.",
        "TLS/SSL certificate verification failed for this host.",
        "No playable video formats were found on this page (removed media or site layout change).",
        "Local cookie configuration is unreadable or invalid (not a website login prompt).",
        "URL did not return a playable public video file.",
        "Too many redirects",
    ],
)
def test_permanent_download_failures_are_never_transient_or_quick_codec_retryable(summary):
    cat, is_trans = tr.classify_failure_category(summary, "DOWNLOAD")
    assert is_trans is False, f"{summary!r} leaked as transient ({cat})"
    rec = {"reason": summary, "err_type": "DOWNLOAD", "is_transient": True}
    assert tr._failed_record_is_transient(rec, True) is False
    assert tr.can_quick_codec_retry(rec) is False


def test_quick_codec_retry_excludes_network_rate_limit_and_disk():
    for reason in (
        "Download timed out or connection stalled.",
        "Rate-limited or quota exceeded by host — retry shortly.",
        "Insufficient disk space available for this download.",
    ):
        assert tr.can_quick_codec_retry({"reason": reason, "err_type": "DOWNLOAD"}) is False
    # Codec/output errors remain eligible for quick codec retry.
    assert tr.can_quick_codec_retry({"reason": "Output validation failed", "err_type": "OUTPUT_INVALID"}) is True


@pytest.mark.asyncio
async def test_reproducible_local_fixture_http_matrix():
    """Spin up a local synthetic aiohttp fixture server and verify exact classification of every status."""
    import aiohttp

    async def handler(request: web.Request) -> web.Response:
        case = request.match_info["case"]
        if case == "401":
            return web.Response(status=401, text="Unauthorized")
        if case == "403-ip":
            return web.Response(status=403, text="Forbidden by datacenter IP policy")
        if case == "403-expired":
            return web.Response(status=403, text="Request has expired: Signature expired")
        if case == "403-nosuchkey":
            return web.Response(status=403, text="NoSuchKey")
        if case == "404":
            return web.Response(status=404, text="Not Found")
        if case == "410":
            return web.Response(status=410, text="Gone")
        if case == "429":
            return web.Response(status=429, text="Too Many Requests", headers={"Retry-After": "12"})
        if case == "503":
            return web.Response(status=503, text="Service Unavailable")
        if case == "js-wall":
            return web.Response(
                status=403,
                text="<html><title>Just a moment...</title>cf-mitigated challenge</html>",
                content_type="text/html",
            )
        return web.Response(status=200, text="ok")

    app = web.Application()
    app.router.add_get("/{case}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    expected = {
        "401": ("auth_required", True),
        "403-ip": ("forbidden", False),
        "403-expired": ("signed_url_expired", False),
        "403-nosuchkey": ("expired_or_404", False),
        "404": ("expired_or_404", False),
        "410": ("expired_or_404", False),
        "429": ("rate_limited", False),
        "503": ("rate_limited", False),
        "js-wall": ("js_wall", False),
    }
    try:
        async with aiohttp.ClientSession() as session:
            for case, (exp_cat, exp_login) in expected.items():
                async with session.get(f"http://127.0.0.1:{port}/{case}") as resp:
                    body = await resp.text()
                    got = mr.classify_media_error(body, http_status=resp.status)
                    assert got["category"] == exp_cat, f"{case}: got {got}"
                    rec = {"reason": got["summary"], "error_category": got["category"], "err_type": "DOWNLOAD"}
                    assert tr.is_login_eligible_for_auth_session(rec) is exp_login
    finally:
        await runner.cleanup()


def test_group_failure_diagnostics_and_quarantine_error_groups():
    records = [
        {
            "canonical_origin": "https://www.alpha.example/private/path?token=SECRET",
            "error_category": "cookie_required",
            "extractor": "Generic",
            "ytdlp_version": "2026.12.12",
            "is_transient": False,
            "retry_outcome": "parked",
        },
        {
            "canonical_origin": "https://alpha.example/other?sig=SECRET2",
            "error_category": "cookie_required",
            "extractor": "Generic",
            "ytdlp_version": "2026.12.12",
            "is_transient": False,
            "retry_outcome": "parked",
        },
        {
            "canonical_origin": "https://beta.example/clip",
            "error_category": "rate_limited",
            "extractor": "PornHub",
            "ytdlp_version": "2026.12.12",
            "is_transient": True,
            "retry_outcome": "deferred",
        },
    ]
    grouped = download_errors.group_failure_diagnostics(records)
    assert len(grouped) == 2
    assert grouped[0]["canonical_origin"] == "https://alpha.example"
    assert grouped[0]["count"] == 2
    assert "SECRET" not in str(grouped)
    assert "token" not in str(grouped)

    assert quarantine_utils.error_group({"error_category": "tls_error"}) == "TLS / Cert"
    assert quarantine_utils.error_group({"error_category": "rate_limited"}) == "Rate Limit"
    assert quarantine_utils.error_group({"error_category": "expired_or_404"}) == "Missing / 404"
    assert quarantine_utils.error_group({"reason": "DRM-protected media"}) == "DRM / Geo / Challenge"
    assert quarantine_utils.error_group({"reason": "Authentication required (HTTP 401)"}) == "Auth / Access"


@pytest.mark.asyncio
async def test_rollback_mongo_mirror_compensates_without_recycling_generation(monkeypatch):
    loop = asyncio.get_running_loop()
    finished = asyncio.Event()
    writes = []

    async def fake_task():
        await finished.wait()

    task = asyncio.create_task(fake_task())
    state = db_utils._MirrorState(generation=5, acknowledged=3, payload={"stale": True}, task=task)
    db_utils._mirror_states.setdefault(loop, {})["test_store_rb"] = state

    def schedule(payload, store):
        assert store == "test_store_rb"
        state.generation += 1
        state.payload = payload
        writes.append(payload)
        return state.generation

    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", schedule)
    try:
        assert db_utils.rollback_mongo_mirror("test_store_rb", 4, "[]") is None
        assert state.generation == 5 and state.payload == {"stale": True}
        assert db_utils.rollback_mongo_mirror("test_store_rb", 5, "[]") == 6
        assert state.generation == 6 and state.acknowledged == 3
        assert state.task is task and not task.done()
        assert writes == ["[]"]
        # A write already acknowledged still requires compensation.
        state.acknowledged = 6
        assert db_utils.rollback_mongo_mirror("test_store_rb", 6, "[1]") == 7
        assert db_utils.rollback_mongo_mirror("test_store_rb", 5, "[2]") is None
        assert state.generation == 7 and writes == ["[]", "[1]"]
    finally:
        finished.set()
        await task
        db_utils._mirror_states.get(loop, {}).pop("test_store_rb", None)


@pytest.mark.asyncio
async def test_rollback_mirror_orders_compensation_after_inflight_write(monkeypatch):
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), asyncio.Event()
    writes = []
    store = "test_config_compensation"

    async def save(payload, name):
        assert name == store
        writes.append(payload)
        if len(writes) == 1:
            entered.set()
            await release.wait()
        return True

    monkeypatch.setattr(db_utils, "database", "mock")
    monkeypatch.setattr(db_utils, "_has_unhydrated_mongo_keys", lambda _store: [])
    monkeypatch.setattr(db_utils, "save2db2", save)
    first = db_utils.schedule_mongo_mirror("[1]", store)
    task = db_utils._mirror_states[loop][store].task
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        compensation = db_utils.rollback_mongo_mirror(store, first, "[]")
        assert compensation == first + 1
        assert db_utils._mirror_states[loop][store].task is task
        release.set()
        assert await db_utils.await_mongo_mirror_ack(store, compensation, timeout=1)
        assert writes == ["[1]", "[]"]
        assert db_utils._mirror_states[loop][store].acknowledged == compensation
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        db_utils._mirror_states.get(loop, {}).pop(store, None)
