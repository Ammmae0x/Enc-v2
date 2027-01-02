"""P1 regression tests: bounded structured diagnostics, IPC/persistence roundtrip, and authorized-session privacy."""

from __future__ import annotations

import io
import json
import logging
import ssl
import time
from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.utils import (
    download_errors,
    host_telemetry,
    media_registry as mr,
    quarantine_utils,
    source_session_manager as ssm,
    ytdlp_utils,
    ytdlp_worker,
)
from bot.workers.auto import transcode, transcode_retry as tr


def test_build_diagnostic_record_separates_classification_from_confirmed_evidence():
    pub = download_errors.build_diagnostic_record(
        error_category="failed",
        evidence_code="ambiguous_missing_or_expired_text",
        http_status=None,
        extractor="ExampleIE",
        origin="https://www.cdn.example/video/123?token=SECRET_TOK&sig=SECRET_SIG",
        stage="resolve",
        retry_decision="retry_job",
        elapsed_ms=234.56,
        ytdlp_version="2026.12.12",
    )
    assert pub["classification"] == {"error_category": "failed", "diagnostic_code": "UNCLASSIFIED"}
    assert pub["evidence"]["http_status"] is None
    assert pub["evidence"]["evidence_code"] == "ambiguous_missing_or_expired_text"
    assert pub["evidence"]["extractor"] == "exampleie"
    assert pub["evidence"]["stage"] == "resolve"
    assert pub["evidence"]["retry_decision"] == "retry_job"
    assert pub["evidence"]["elapsed_ms"] == 234.6
    assert pub["canonical_origin"] == "https://cdn.example"
    assert pub["origin_id"].startswith("origin:")
    assert "SECRET_TOK" not in json.dumps(pub)
    assert "SECRET_SIG" not in json.dumps(pub)

    auth = download_errors.build_diagnostic_record(
        error_category="session_expired",
        evidence_code="http_401_session_expired",
        http_status=401,
        extractor="SecretSiteIE",
        origin="https://members-only-secret.example/item/42?auth=TOP_SECRET",
        authorized_mode=True,
        stage="download",
        retry_decision="park_session_expired",
        elapsed_ms=912.0,
    )
    assert auth["canonical_origin"] == "authorized-source"
    assert "extractor" not in auth["evidence"]
    assert auth["origin_id"].startswith("origin:")
    raw_auth = json.dumps(auth)
    assert "members-only-secret.example" not in raw_auth
    assert "secretsiteie" not in raw_auth.lower()
    assert "TOP_SECRET" not in raw_auth


def test_log_worker_failure_emits_structured_fields_and_never_leaks_secrets(caplog):
    secret_url = "https://private-host.example/super_secret_filename.mp4?token=TOK_999&sig=SIG_888"
    error_box = {
        "code": "failed",
        "message": f"HTTP Error 403? {secret_url}",
        "detail": (
            f"ERROR: [Example] secret_vid: Authorization: Bearer BEARER_999 "
            f"Cookie: sid=COOKIE_999 --cookies /tmp/my_cookies.txt {secret_url}"
        ),
        "extractor": "Example:Playlist",
    }
    with caplog.at_level(logging.ERROR, logger=ytdlp_utils.LOGS.name):
        classified = ytdlp_utils._log_worker_failure(
            "download",
            1,
            error_box,
            origin=secret_url,
            stage="resolve",
            retry_decision="terminal_candidate",
            elapsed_ms=421.3,
        )
        ytdlp_utils._log_worker_failure(
            "download",
            1,
            {
                "code": "session_expired",
                "message": "Authorization: Bearer AUTH_BEARER",
                "detail": "https://secret-auth-origin.example/private.mp4?cookie=AUTH_COOKIE",
                "extractor": "PrivateAuthIE",
            },
            authorized_mode=True,
            origin="https://secret-auth-origin.example/private.mp4?cookie=AUTH_COOKIE",
            stage="download",
            retry_decision="park_auth_policy",
            elapsed_ms=118.0,
        )
    assert classified["category"] == "forbidden"
    rendered = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "http_status=none" in rendered
    assert "evidence=http_403_text" in rendered
    assert "extractor=example:playlist" in rendered
    assert "origin=https://private-host.example" in rendered
    assert "origin_id=origin:" in rendered
    assert "stage=resolve" in rendered
    assert "retry_decision=terminal_candidate" in rendered
    assert "elapsed_ms=421" in rendered
    assert "authorized worker failed rc=1 code=session_expired" in rendered
    for forbidden in (
        "TOK_999",
        "SIG_888",
        "BEARER_999",
        "COOKIE_999",
        "my_cookies.txt",
        "super_secret_filename.mp4",
        "AUTH_BEARER",
        "AUTH_COOKIE",
        "secret-auth-origin.example",
        "PrivateAuthIE",
        "privateauthie",
        "private.mp4",
    ):
        assert forbidden not in rendered


def test_worker_sanitize_detail_scrubs_cookies_flags():
    raw = (
        "yt-dlp --cookies /etc/secret/cookies.txt --cookies-from-browser chrome:PersonalProfile "
        "Authorization: Bearer MY_JWT_TOKEN Cookie: session=SESS_VAL"
    )
    cleaned = ytdlp_worker._sanitize_detail(raw, max_len=300)
    for secret in ("/etc/secret/cookies.txt", "chrome:PersonalProfile", "MY_JWT_TOKEN", "SESS_VAL"):
        assert secret not in cleaned
    assert "--cookies [REDACTED]" in cleaned
    assert "--cookies-from-browser [REDACTED]" in cleaned


def test_worker_download_error_emits_resolve_vs_download_stage(monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    events = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)
    monkeypatch.setattr(ytdlp_worker, "_install_parent_deferred_merger", lambda: None)
    monkeypatch.setattr(ytdlp_worker.sys, "addaudithook", lambda _fn: None)

    for resolve_ts, expected_stage in ((None, "resolve"), (1.0, "download")):
        events.clear()
        monkeypatch.setattr(
            ytdlp_worker.sys,
            "stdin",
            io.StringIO(json.dumps({"mode": "download", "url": "https://93.184.216.34/v", "height": "best"}) + "\n"),
        )

        def _fail(_cls, _cfg, _rts=resolve_ts):
            ytdlp_worker._worker_telemetry["dl_start_ts"] = 0.5
            ytdlp_worker._worker_telemetry["resolve_done_ts"] = _rts
            ytdlp_worker._worker_telemetry["dl_end_ts"] = 1.5
            raise yt_dlp.utils.DownloadError("ERROR: [Example] id1: HTTP Error 404: Not Found")

        monkeypatch.setattr(ytdlp_worker, "_run_download", _fail)
        with pytest.raises(SystemExit):
            ytdlp_worker.main()
        assert events[0][1]["stage"] == expected_stage


def test_record_serialize_deserialize_and_group_preserve_p1_fields_and_mask_auth(monkeypatch):
    monkeypatch.setattr(transcode, "json", json, raising=False)
    monkeypatch.setattr(transcode, "time", time, raising=False)
    monkeypatch.setattr(_bot, "failed_jobs", [], raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {}, raising=False)
    monkeypatch.setattr(quarantine_utils, "record", lambda _item: False)
    monkeypatch.setattr(transcode, "persist_failed_jobs", lambda *a, **kw: True)

    pub_entry = ["clip.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, "https://cdn.example/clip.mp4?token=NOLEAK"))]
    pub_rec = tr._record_failed_job(
        (-100, 10),
        "clip.mp4",
        mr.classify_media_error("ERROR: [Example] a: HTTP Error 404: Not Found", http_status=404)["summary"],
        job_val=pub_entry,
        err_type="DOWNLOAD",
        error_category="expired_or_404",
        evidence_code="http_404",
        http_status=404,
        extractor="ExampleIE",
        ytdlp_version="2026.12.12",
        stage="resolve",
        retry_decision="park_permanent_gone",
        elapsed_ms=345.2,
        stage_timings={"resolve_ms": 300.0, "download_ms": 45.2, "bad_key": 999.0},
    )
    ser_pub = tr._serialize_failed_job_record(pub_rec)
    deser_pub = tr._deserialize_failed_job_record(ser_pub)
    for field, val in (
        ("error_category", "expired_or_404"),
        ("diagnostic_code", "MISSING_OR_EXPIRED_MEDIA"),
        ("evidence_code", "http_404"),
        ("http_status", 404),
        ("extractor", "exampleie"),
        ("canonical_origin", "https://cdn.example"),
        ("stage", "resolve"),
        ("retry_decision", "park_permanent_gone"),
        ("elapsed_ms", 345.2),
        ("stage_timings", {"resolve_ms": 300.0, "download_ms": 45.2}),
    ):
        assert deser_pub[field] == val
    assert deser_pub["origin_id"].startswith("origin:")
    assert "NOLEAK" not in json.dumps(deser_pub["canonical_origin"])

    # Authorized-session record must mask canonical_origin & extractor across persistence and grouping.
    auth_qid = (-100, 11)
    auth_url = "https://private-vault.example/secret-file.mp4?sig=SECRET_SIG"
    _bot.queue_meta[auth_qid] = ssm.build_auth_required_marker(
        origin="https://private-vault.example",
        method=ssm.SUPPORTED_METHOD,
        job_id="auth-11",
    )
    auth_entry = ["secret-file.mp4", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, auth_url))]
    auth_rec = tr._record_failed_job(
        auth_qid,
        "secret-file.mp4",
        "session_expired",
        job_val=auth_entry,
        err_type="DOWNLOAD",
        error_category="session_expired",
        evidence_code="session_expired",
        extractor="SecretVaultIE",
        stage="download",
        retry_decision="park_session_expired",
        elapsed_ms=89.0,
    )
    ser_auth = tr._serialize_failed_job_record(auth_rec)
    deser_auth = tr._deserialize_failed_job_record(ser_auth)
    assert deser_auth["canonical_origin"] == "authorized-source"
    assert "extractor" not in deser_auth
    assert deser_auth["origin_id"].startswith("origin:")
    groups = download_errors.group_failure_diagnostics([deser_pub, deser_auth])
    assert len(groups) == 2
    auth_group = next(g for g in groups if g["canonical_origin"] == "authorized-source")
    assert auth_group["extractor"] == "authorized"
    assert auth_group["http_status_counts"] == {"none": 1}
    assert auth_group["stages"] == {"download": 1}
    assert auth_group["retry_decisions"] == {"park_session_expired": 1}
    assert "private-vault.example" not in json.dumps(auth_group)
    assert "secretvaultie" not in json.dumps(auth_group).lower()
    assert "SECRET_SIG" not in json.dumps(auth_group)


def test_host_telemetry_records_bounded_evidence_and_retry_decisions():
    host_telemetry.clear_host_telemetry()
    try:
        host_telemetry.record_download_event(
            "https://cdn.example/secret.mp4?token=NOLEAK",
            ok=False,
            mode="yt-dlp",
            error_category="signed_url_expired",
            evidence_code="http_403_signed_url_expired",
            retry_decision="terminal_candidate",
            extractor="ExampleIE",
            http_status=403,
            stage="download",
            duration_ms=250.0,
        )
        snap = host_telemetry.get_host_health_snapshot()
        assert snap["evidence_code_counts"] == {"http_403_signed_url_expired": 1}
        assert snap["retry_decision_counts"] == {"terminal_candidate": 1}
        assert "NOLEAK" not in json.dumps(snap)
        assert "secret.mp4" not in json.dumps(snap)
    finally:
        host_telemetry.clear_host_telemetry()


def test_strict_tls_remains_enforced():
    handler = SimpleNamespace(verify=True, legacy_ssl_support=False, prefer_system_certs=False, _client_cert={})
    ctx = ytdlp_worker._build_no_alpn_ssl_context(handler)
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
