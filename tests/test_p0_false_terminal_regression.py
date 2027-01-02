"""P0 regression tests: false-terminal 404/410 elimination, evidence propagation, anomaly brake, and 12k-queue burst durability."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web

from bot import batch_lock, queue_lock
from bot.config import _bot
from bot.utils import (
    db_utils,
    download_errors,
    host_circuit_breaker as hcb,
    media_registry as mr,
    quarantine_utils,
    ytdlp_utils,
    ytdlp_worker,
)
from bot.workers.auto import transcode, transcode_retry as tr


@pytest.mark.parametrize(
    ("message", "detail", "http_status", "expected_cat", "expected_ev", "expected_recovery", "expected_scope"),
    [
        # Confirmed HTTP statuses keep exact truth and never fabricate "(404/410)".
        ("ERROR: [Example] abc: HTTP Error 404: Not Found", "", 404, "expired_or_404", "http_404", "permanent_source_gone", None),
        ("ERROR: [Example] abc: HTTP Error 410: Gone", "", 410, "expired_or_404", "http_410", "permanent_source_gone", None),
        ("ERROR: [Example] abc: HTTP Error 401: Unauthorized", "", 401, "auth_required", "http_401", "auth_or_policy", None),
        ("ERROR: [Example] abc: Your session has expired", "", 401, "session_expired", "http_401_session_expired", "session_expired", None),
        ("ERROR: [Example] abc: HTTP Error 403: Forbidden", "", 403, "forbidden", "http_403", "auth_or_policy", None),
        ("ERROR: [Example] abc: HTTP Error 403: Content is private", "", 403, "forbidden", "http_403", "auth_or_policy", None),
        ("ERROR: [Example] abc: HTTP Error 403: authentication token expired", "", 403, "session_expired", "http_403_session_expired", "session_expired", None),
        ("ERROR: [Example] abc: HTTP Error 403: Signature expired", "", 403, "signed_url_expired", "http_403_signed_url_expired", "source_review", None),
        ("ERROR: [Example] abc: HTTP Error 403: object does not exist", "", 403, "forbidden", "http_403", "auth_or_policy", None),
        ("ERROR: [Example] abc: HTTP Error 403: NoSuchKey", "", 403, "expired_or_404", "http_403_nosuchkey", "permanent_source_gone", None),
        ("HTTP Error 429: Too Many Requests", "", 429, "rate_limited", "http_429", "cdn_rate_limit", "host:cdn.example"),
        ("HTTP Error 503: Service Unavailable", "", 503, "rate_limited", "http_503", "cdn_rate_limit", "host:cdn.example"),
        ("HTTP Error 502: Bad Gateway", "", 502, "upstream_5xx", "http_502", "transient_network", "host:cdn.example"),
        # Ambiguous text / unknown status must NEVER become expired_or_404 or permanent_source_gone.
        ("Unable to extract video; no metadata found", "", None, "extractor_no_formats", "extractor_no_formats", "source_review", None),
        ("Unable to extract video; metadata not found", "", None, "extractor_no_formats", "extractor_no_formats", "source_review", None),
        ("Requested format not found", "", None, "extractor_no_formats", "extractor_no_formats", "source_review", None),
        ("authentication token expired", "", None, "session_expired", "session_expired_text", "session_expired", None),
        ("authentication token expired; use --cookies to sign in", "", None, "session_expired", "session_expired_text", "session_expired", None),
        ("session expired", "", None, "session_expired", "session_expired_text", "session_expired", None),
        ("cookie expired — please log in again", "", None, "session_expired", "session_expired_text", "session_expired", None),
        ("CAPTCHA expired; verify you are human", "", None, "js_wall", "bot_challenge_text", "auth_or_policy", None),
        ("Redirection detected; the video may be deleted or require login", "", None, "failed", "ambiguous_missing_or_expired_text", "source_review", "job"),
        ("ERROR: [Example] abc: format 404 unavailable; please report this issue", "", None, "failed", "unclassified", "source_review", "job"),
        ("Something has gone wrong while parsing player", "", None, "failed", "ambiguous_missing_or_expired_text", "source_review", "job"),
        ("Legacy endpoint removed; use --cookies", "", None, "cookie_required", "login_explicit", "auth_or_policy", None),
        ("Legacy endpoint removed during API migration", "", None, "failed", "ambiguous_missing_or_expired_text", "source_review", "job"),
        ("Login form not found on page; sign in required", "", None, "cookie_required", "login_explicit", "auth_or_policy", None),
        ("TLS certificate expired", "", None, "tls_error", "tls_error", "permanent_source_gone", None),
        ("HTTP download truncated (403/1000 bytes)", "", None, "corrupt_media", "corrupt_media", "permanent_source_gone", None),
        ("HTTP download truncated (404/1000 bytes)", "", None, "corrupt_media", "corrupt_media", "permanent_source_gone", None),
        ("Server returned a JSON/text error payload instead of a playable video", "", None, "non_video", "non_video_payload", "permanent_source_gone", None),
        ("Download timed out", "", None, "timeout", "timeout_text", "transient_network", "host:cdn.example"),
        ("Unexpected upstream error", "", None, "failed", "unclassified", "source_review", "job"),
        # yt-dlp prefix stripping must preserve multi-word error clauses.
        ("ERROR: [Example] HTTP Error 403: Access denied", "", None, "forbidden", "http_403_text", "auth_or_policy", None),
        ("ERROR: [Example] HTTP Error 404: Not Found", "", None, "expired_or_404", "http_404_text", "permanent_source_gone", None),
        ("ERROR: [Example] Session expired: please re-authenticate", "", None, "session_expired", "session_expired_text", "session_expired", None),
        # Captured stderr fallback / detail prefix with auth/missing words inside ID.
        ("yt-dlp exited with status 1", "ERROR: [Example] abc: access token expired", None, "session_expired", "session_expired_text", "session_expired", None),
        ("yt-dlp failed to fetch media", "ERROR: [Example] video-not-found-101: Unable to extract video; login required", None, "extractor_no_formats", "extractor_no_formats", "source_review", None),
    ],
)
def test_ambiguous_wording_and_priority_matrix(
    message, detail, http_status, expected_cat, expected_ev, expected_recovery, expected_scope
):
    classified = mr.classify_media_error(message, detail, http_status=http_status)
    assert classified["category"] == expected_cat
    assert classified["evidence_code"] == expected_ev
    assert "(404/410)" not in classified["summary"]
    rec = tr.recovery_category(
        classified["summary"],
        "DOWNLOAD",
        error_category=classified["category"],
        http_status=http_status,
        evidence_code=classified["evidence_code"],
    )
    assert rec == expected_recovery
    scope = tr.download_retry_scope(
        classified["summary"],
        None,
        "cdn.example",
        error_category=classified["category"],
        http_status=http_status,
        evidence_code=classified["evidence_code"],
    )
    assert scope == expected_scope


def test_public_worker_error_and_recovery_never_guess_http_status():
    raw_msg = "Something has gone wrong while parsing player"
    classified = mr.classify_media_error(raw_msg)
    err = ytdlp_utils._public_worker_error(classified, {"code": "failed", "detail": raw_msg})
    assert err.error_category == "failed"
    assert err.evidence_code == "ambiguous_missing_or_expired_text"
    assert getattr(err, "http_status", None) is None
    assert err.status is None
    assert "(404/410)" not in str(err)
    assert tr.recovery_category(str(err), "DOWNLOAD") == "source_review"
    assert tr._HTTP_CODE.search("Link expired, deleted, or not found (404/410).") is None
    # Non-HTTP error string must remain distinct from permanent_source_gone.
    assert (
        tr.recovery_category(
            "Link expired, deleted, or not found (404/410).",
            "DOWNLOAD",
            error_category="signed_url_expired",
            http_status=403,
            evidence_code="http_403_signed_url_expired",
        )
        == "source_review"
    )


def test_worker_does_not_overwrite_short_explicit_error_or_read_non_http_code(monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    events = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)
    monkeypatch.setattr(ytdlp_worker, "_install_parent_deferred_merger", lambda: None)
    monkeypatch.setattr(ytdlp_worker.sys, "addaudithook", lambda _fn: None)
    monkeypatch.setattr(
        ytdlp_worker.sys,
        "stdin",
        __import__("io").StringIO(
            json.dumps({"mode": "download", "url": "https://93.184.216.34/video", "height": "best"}) + "\n"
        ),
    )

    class _NonHttpCodeError(RuntimeError):
        code = 404  # Not an HTTP error (no response/headers/HTTPError class)

    def _raise_short(_cls, _cfg):
        ytdlp_worker._worker_telemetry["last_error"] = "ERROR: [StaleIE] x: HTTP Error 404: Not Found"
        raise yt_dlp.utils.DownloadError("Connection reset", exc_info=(_NonHttpCodeError, _NonHttpCodeError("boom"), None))

    monkeypatch.setattr(ytdlp_worker, "_run_download", _raise_short)
    with pytest.raises(SystemExit):
        ytdlp_worker.main()
    assert len(events) == 1
    payload = events[0][1]
    assert payload["detail"] == "Connection reset"
    assert "http_status" not in payload


@pytest.mark.asyncio
async def test_loopback_http_matrix_with_retry_after_and_json_html_errors():
    async def handler(request: web.Request) -> web.Response:
        case = request.match_info["case"]
        if case == "404":
            return web.Response(status=404, text="Not Found")
        if case == "410":
            return web.Response(status=410, text="Gone")
        if case == "401":
            return web.Response(status=401, text="Unauthorized")
        if case == "403-generic":
            return web.Response(status=403, text="Forbidden")
        if case == "403-signed":
            return web.Response(status=403, text="Signature expired")
        if case == "429":
            return web.Response(status=429, text="Too Many Requests", headers={"Retry-After": "17"})
        if case == "json-err":
            return web.Response(status=200, text='{"status":"fail","error":"expired"}', content_type="application/json")
        if case == "html-err":
            return web.Response(status=200, text="<html><title>Just a moment...</title></html>", content_type="text/html")
        return web.Response(status=200, text="unknown error")

    app = web.Application()
    app.router.add_get("/{case}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession() as session:
            cases = [
                ("404", 404, "expired_or_404", "http_404"),
                ("410", 410, "expired_or_404", "http_410"),
                ("401", 401, "auth_required", "http_401"),
                ("403-generic", 403, "forbidden", "http_403"),
                ("403-signed", 403, "signed_url_expired", "http_403_signed_url_expired"),
                ("429", 429, "rate_limited", "http_429"),
            ]
            for case, exp_status, exp_cat, exp_ev in cases:
                async with session.get(f"http://127.0.0.1:{port}/{case}") as resp:
                    body = await resp.text()
                    assert resp.status == exp_status
                    got = mr.classify_media_error(body, http_status=resp.status)
                    assert got["category"] == exp_cat
                    assert got["evidence_code"] == exp_ev
                    if case == "429":
                        assert hcb.parse_retry_after(resp.headers) == 17.0
            async with session.get(f"http://127.0.0.1:{port}/json-err") as resp:
                raw = await resp.read()
                assert mr.looks_like_html_or_error_page(raw) is True
                got = mr.classify_media_error("Server returned a JSON/text error payload instead of a playable video")
                assert got["category"] == "non_video"
            async with session.get(f"http://127.0.0.1:{port}/html-err") as resp:
                raw = await resp.read()
                assert mr.looks_like_html_or_error_page(raw) is True
                got = mr.classify_media_error("Server returned an HTML/challenge page instead of a playable video")
                assert got["category"] == "non_video"
    finally:
        await runner.cleanup()


def test_anomaly_brake_isolates_affected_host_and_detects_false_positives():
    now = [100.0]
    brake = hcb.FailureAnomalyBrake(clock=lambda: now[0])

    # 3 item-specific 403s / auth denials never trip the brake.
    for _ in range(5):
        res = brake.record_failure("private.example", "cookie_required")
        assert not res["host_deferred"] and not res["pause_global"]
        assert brake.cooldown("private.example") == 0.0

    # Mixed categories do not trip the brake.
    assert not brake.record_failure("mixed.example", "failed")["host_deferred"]
    assert not brake.record_failure("mixed.example", "expired_or_404")["host_deferred"]
    assert not brake.record_failure("mixed.example", "failed")["host_deferred"]
    assert not brake.record_failure("mixed.example", "signed_url_expired")["host_deferred"]
    assert brake.cooldown("mixed.example") == 0.0

    # Sparse failures outside 180s window do not trip the brake.
    for _ in range(5):
        assert not brake.record_failure("sparse.example", "failed")["host_deferred"]
        now[0] += 200.0

    # 4 consecutive ambiguous failures on bad.example defer ONLY bad.example.
    for i in range(4):
        res = brake.record_failure("bad.example", "failed")
        assert res["host_deferred"] is (i == 3)
        assert not res["pause_global"]
    assert brake.cooldown("bad.example") == 120.0
    assert brake.cooldown("healthy.example") == 0.0

    # Healthy success clears global streak without un-deferring bad.example.
    brake.record_success("healthy.example")
    assert brake.cooldown("bad.example") == 120.0

    # Confirmed 404/410 tolerates 5 in a row before deferring only that host at #6.
    for i in range(6):
        res = brake.record_failure("gone.example", "expired_or_404", confirmed_permanent=True)
        assert res["host_deferred"] is (i == 5)
        assert not res["pause_global"]
    assert brake.cooldown("gone.example") == 120.0

    # Multi-host systemic burst (8 consecutive across 2 hosts) triggers global pause signal.
    brake.record_success("healthy.example")
    triggered = False
    for i in range(8):
        host = "a.example" if i % 2 == 0 else "b.example"
        res = brake.record_failure(host, "failed")
        if res["pause_global"]:
            triggered = True
    assert triggered is True


def test_serialize_and_deserialize_preserve_evidence_fields(monkeypatch):
    facade = SimpleNamespace(json=json, time=time, classify_failure_category=tr.classify_failure_category)
    monkeypatch.setattr(transcode, "json", json, raising=False)
    monkeypatch.setattr(transcode, "time", time, raising=False)
    _ = facade
    item = {
        "queue_id": (-100, 77),
        "name": "clip.mp4",
        "reason": "Signed media URL expired (HTTP 403) — refresh the link or re-extract.",
        "err_type": "DOWNLOAD",
        "category": "DOWNLOAD_ERROR",
        "is_transient": False,
        "error_category": "signed_url_expired",
        "evidence_code": "http_403_signed_url_expired",
        "http_status": 403,
        "timestamp": 1700000000.0,
        "job_entry": ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://cdn.example/v"))],
        "queue_meta": {"yt_title": "clip"},
    }
    ser = tr._serialize_failed_job_record(item)
    assert ser["error_category"] == "signed_url_expired"
    assert ser["evidence_code"] == "http_403_signed_url_expired"
    assert ser["http_status"] == 403
    assert ser["recovery_category"] == "source_review"
    deser = tr._deserialize_failed_job_record(ser)
    assert deser["error_category"] == "signed_url_expired"
    assert deser["evidence_code"] == "http_403_signed_url_expired"
    assert deser["http_status"] == 403
    assert deser["recovery_category"] == "source_review"
    assert deser["is_transient"] is False


@pytest.mark.asyncio
async def test_12k_queue_12_job_failure_burst_preserves_every_job_and_progresses_healthy_host(
    tmp_path, monkeypatch
):
    queue = OrderedDict()
    qmeta = {}
    for i in range(12):
        qid = (-100, i + 1)
        queue[qid] = [f"bad-{i}.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, f"https://bad.example/{i}"))]
        qmeta[qid] = {"yt_title": f"bad-{i}", "marker": i}
    healthy_qid = (-100, 500)
    queue[healthy_qid] = ["ok.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://healthy.example/ok"))]
    qmeta[healthy_qid] = {"yt_title": "healthy", "marker": 500}
    for i in range(12_000 - 13):
        qid = (-100, 1000 + i)
        queue[qid] = [f"fill-{i}.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, f"https://other-{i % 5}.example/{i}"))]
        qmeta[qid] = {"yt_title": f"fill-{i}"}
    assert len(queue) == 12_000

    existing_failed = [
        {"queue_id": (-200, i), "name": f"prev-{i}", "reason": "HTTP 404", "err_type": "DOWNLOAD", "timestamp": 1.0}
        for i in range(64)
    ]
    failed_file = tmp_path / ".failed_jobs.json"
    monkeypatch.setattr(_bot, "queue", queue, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", qmeta, raising=False)
    monkeypatch.setattr(_bot, "batch_queue", {}, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", list(existing_failed), raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
    monkeypatch.setattr(_bot, "draining", False, raising=False)
    monkeypatch.setattr(_bot, "abtest_active", False, raising=False)
    monkeypatch.setattr(_bot, "paused", [], raising=False)
    monkeypatch.setattr(_bot, "quick_wins_first", False, raising=False)
    monkeypatch.setattr(_bot, "series_grouping_enabled", False, raising=False)
    monkeypatch.setattr(_bot, "queue_scheduler", "fifo", raising=False)
    monkeypatch.setattr(transcode, "FAILED_JOBS_FILE", str(failed_file))
    monkeypatch.setattr(transcode, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(transcode, "skip", lambda qid, force=True: _bot.queue.pop(qid, None))
    monkeypatch.setattr(transcode, "mark_file_as_done", lambda *a, **kw: None)
    monkeypatch.setattr(transcode, "_finish_skip", lambda *a, **kw: None)
    monkeypatch.setattr(db_utils, "database", None)
    monkeypatch.setattr(quarantine_utils, "record", lambda _item: False)
    hcb.anomaly_brake.reset()
    try:
        # Simulate 4 consecutive ambiguous failures on bad.example reaching brake deferral.
        # Because they are unconfirmed (no 404/410), ZERO are retired as permanent_source_gone.
        retired_bad = 0
        for i in range(4):
            qid = (-100, i + 1)
            action = hcb.anomaly_brake.record_failure("bad.example", "failed", confirmed_permanent=False)
            if i == 3:
                assert action["host_deferred"] is True
            scope = tr.download_retry_scope(
                "Unclassified download failure (HTTP status unconfirmed) — review or retry safely.",
                None,
                "bad.example",
                error_category="failed",
                http_status=None,
                evidence_code="ambiguous_missing_or_expired_text",
            )
            assert scope == "job"
            # Verify bounded retry only (attempt 1 retries, attempt 2 parks in source_review).
            rec = await tr.record_failure(
                qid,
                f"bad-{i}.mp4",
                "Unclassified download failure (HTTP status unconfirmed) — review or retry safely.",
                job_val=_bot.queue[qid],
                err_type="DOWNLOAD",
                error_category="failed",
                evidence_code="ambiguous_missing_or_expired_text",
            )
            assert rec["recovery_category"] == "source_review"
            assert rec["is_transient"] is False
            assert "http_status" not in rec
            async with queue_lock, batch_lock:
                assert qid in _bot.queue
            retired_bad += 1
        assert retired_bad == 4

        # Next eligible job in the 12,000-item queue skips all remaining bad.example items (5..12)
        # and immediately selects the healthy unrelated host.
        next_qid, _ = tr.get_next_processable_job(_bot.queue)
        assert next_qid == healthy_qid

        # Verify durable failed store preserved all 64 prior + 4 new = 68 records with metadata intact.
        saved = json.loads(failed_file.read_text(encoding="utf-8"))
        assert len(saved) == 68
        assert len(_bot.queue) == 12_000
        assert all(qmeta[(-100, j + 1)]["marker"] == j for j in range(12))

        # Verify legitimate confirmed HTTP 404 remains durably recoverable before retirement.
        perm_qid = (-100, 12)
        await tr.record_failure(
            perm_qid,
            "bad-11.mp4",
            "Source returned HTTP 404 (not found).",
            job_val=_bot.queue[perm_qid],
            err_type="DOWNLOAD",
            error_category="expired_or_404",
            evidence_code="http_404",
            http_status=404,
        )
        ctx = SimpleNamespace(queue_id=perm_qid, keep_job_map=False, keep_journal_ckpt=False, retirement_pending=False)
        await transcode.retire_job(ctx)
        assert perm_qid not in _bot.queue
        assert len(_bot.queue) == 11_999
        assert any(r["queue_id"] == perm_qid and r["recovery_category"] == "permanent_source_gone" for r in _bot.failed_jobs)
        assert len(_bot.failed_jobs) == 69

        # Verify capacity refusal never silently truncates existing records.
        _bot.failed_jobs.extend(
            {"queue_id": (-300, k), "name": f"cap-{k}", "reason": "err", "err_type": "DOWNLOAD", "timestamp": 2.0}
            for k in range(200 - len(_bot.failed_jobs))
        )
        assert len(_bot.failed_jobs) == 200
        with pytest.raises(tr.FailedRecordPersistenceError):
            tr._record_failed_job((-100, 1000), "overflow.mp4", "err", err_type="DOWNLOAD")
        assert len(_bot.failed_jobs) == 200
    finally:
        hcb.anomaly_brake.reset()


def test_media_registry_is_strictly_stdlib_only():
    script = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location('media_registry', 'bot/utils/media_registry.py'); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert mod.classify_media_error('HTTP Error 404', http_status=404)['evidence_code'] == 'http_404'; "
        "assert mod.classify_media_error('Link not found')['category'] == 'failed'; "
        "assert 'yt_dlp' not in sys.modules and 'aiohttp' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_authorized_jobs_never_pollute_anomaly_brake_and_mongo_ack_preserves_queue(
    tmp_path, monkeypatch
):
    from bot.utils import source_session_manager as ssm

    hcb.anomaly_brake.reset()
    marker = ssm.build_auth_required_marker(
        origin="https://auth.example",
        method=ssm.SUPPORTED_METHOD,
        job_id="auth-job-1",
    )
    qid = (-100, 999)
    entry = ["priv.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://auth.example/v"))]
    monkeypatch.setattr(_bot, "queue", OrderedDict({qid: entry}), raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {qid: dict(marker)}, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)
    monkeypatch.setattr(transcode, "FAILED_JOBS_FILE", str(tmp_path / ".failed_jobs.json"))
    monkeypatch.setattr(transcode, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(quarantine_utils, "record", lambda _item: False)
    monkeypatch.setattr(db_utils, "database", "mock-mongo")
    monkeypatch.setattr(db_utils, "_has_unhydrated_mongo_keys", lambda _s: [])
    monkeypatch.setattr(db_utils, "schedule_mongo_mirror", lambda _d, _s: 7)
    monkeypatch.setattr(db_utils, "await_mongo_mirror_acks", AsyncMock(return_value=(False, ["failed_jobs"])))
    monkeypatch.setattr(transcode.entime, "ind_pause", False, raising=False)
    paused_calls = []
    monkeypatch.setattr(transcode.entime, "pause_indefinitely", lambda *a, **kw: paused_calls.append(True))

    # Auth-required job cannot enter retry scope even with transient text.
    assert tr.download_retry_scope("connection timed out", None, "auth.example", queue_meta=marker) is None
    # Unconfirmed Mongo ACK pauses acquisition and retains the job in queue (never retires).
    with pytest.raises(tr.FailedRecordPersistenceError):
        await tr.record_failure(
            qid,
            "priv.mp4",
            "session_expired",
            job_val=entry,
            err_type="DOWNLOAD",
            error_category="session_expired",
            evidence_code="session_expired_text",
        )
    assert paused_calls == [True]
    assert qid in _bot.queue
    assert hcb.anomaly_brake.cooldown("auth.example") == 0.0
    assert download_errors.canonical_diagnostic_code("signed_url_expired") == "SIGNED_URL_EXPIRED"
    assert download_errors.canonical_diagnostic_code("failed") == "UNCLASSIFIED"
