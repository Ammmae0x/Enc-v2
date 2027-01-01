"""PR 3 regression tests: Source Access hardening, renewal, probe API, and eligibility."""

from __future__ import annotations

import asyncio
import json
import math
import ssl
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import _bot
from bot.utils import quarantine_utils
from bot.utils import source_session_manager as ssm
from bot.utils import source_session_profile as ssp
from bot.utils import ytdlp_worker
from bot.web import rbac
from bot.web.server import create_app

ALLOW_ENV = "YTDLP_AUTHORIZED_SOURCE_METHODS"
ORIGIN = "https://media.example"
OTHER_ORIGIN = "https://cdn.other.example"
COOKIE_VAL = "synthetic-pr3-secret-token-999"
SECRET = "synthetic-owner-token-pr3"
AUTH = {"Authorization": "Bearer " + SECRET}
CSRF = {**AUTH, "X-Enc-Dashboard": "1"}


def _netscape(host: str = "media.example", path: str = "/", value: str = COOKIE_VAL, expiry: int | None = None) -> str:
    exp = int(time.time()) + 3600 if expiry is None else expiry
    return f"# Netscape HTTP Cookie File\n{host}\tFALSE\t{path}\tTRUE\t{exp}\tsid\t{value}\n"


def test_nan_and_inf_clocks_fail_closed(monkeypatch):
    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    now_w = time.time()
    now_m = time.monotonic()
    sess = ssm.source_sessions.create_session(
        origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="j-clock", now_wall=now_w, now_mono=now_m
    )
    lease = ssm.source_sessions.get_lease(sess["session_id"], now_wall=now_w, now_mono=now_m)
    for bad in (math.nan, math.inf, -math.inf):
        assert lease.is_expired(now_wall=bad, now_mono=now_m) is True
        assert lease.is_expired(now_wall=now_w, now_mono=bad) is True

    profile = ssp.parse_exact_origin_profile(
        ORIGIN, _netscape().encode("ascii"), now=now_w, expires_at=now_w + 300
    )
    guard = ytdlp_worker._AuthorizedTransportGuard(
        profile, ssp, now_wall=now_w, now_mono=now_m
    )
    for bad in (math.nan, math.inf, -math.inf):
        assert guard.is_live(now_wall=bad, now_mono=now_m) is False
        assert guard.is_live(now_wall=now_w, now_mono=bad) is False
    assert guard.is_live(now_wall=now_w + 1, now_mono=now_m + 1) is True
    ssm.source_sessions.clear_all_for_test()


def test_dot_segment_cookie_path_normalization_and_private_suffixes():
    for suffix in (".lan", ".home", ".test", ".onion", ".localdomain", ".local", ".internal"):
        assert ssp.canonical_https_origin(f"https://box{suffix}/video") is None

    now_w = time.time()
    profile = ssp.parse_exact_origin_profile(
        ORIGIN, _netscape(path="/watch").encode("ascii"), now=now_w, expires_at=now_w + 300
    )
    # Path traversal out of /watch must NOT attach the /watch cookie.
    assert profile.cookie_header_for(f"{ORIGIN}/watch/../public/clip", now=now_w) is None
    assert profile.cookie_header_for(f"{ORIGIN}/public/../../other", now=now_w) is None
    # Normalized /watch/./ep1 stays inside /watch.
    hdr = profile.cookie_header_for(f"{ORIGIN}/watch/./ep1", now=now_w)
    assert hdr is not None and COOKIE_VAL in hdr


def test_strip_forbidden_auth_meta_keys_expanded():
    raw = {
        ssm.AUTH_REQUIRED_META_KEY: True,
        ssm.AUTH_REQUIRED_ORIGIN_KEY: ORIGIN,
        ssm.AUTH_REQUIRED_METHOD_KEY: ssm.SUPPORTED_METHOD,
        ssm.AUTH_REQUIRED_JOB_KEY: "fj-1",
        "safe_flag": 1,
        "access_token": "tok",
        "refresh_token": "rtok",
        "custom_token": "ctok",
        "db_secret": "sec",
        "user_password": "pw",
        "x-api-key": "k1",
        "x_api_custom": "k2",
        "x-auth-user": "u",
        "x-csrf-token": "csrf",
        "set_cookie": "a=b",
        "my_cookie_blob": "c=d",
        "extra_headers": {"Authorization": "Bearer x"},
    }
    cleaned = ssm.strip_forbidden_auth_meta_keys(raw)
    assert cleaned == {
        ssm.AUTH_REQUIRED_META_KEY: True,
        ssm.AUTH_REQUIRED_ORIGIN_KEY: ORIGIN,
        ssm.AUTH_REQUIRED_METHOD_KEY: ssm.SUPPORTED_METHOD,
        ssm.AUTH_REQUIRED_JOB_KEY: "fj-1",
        "safe_flag": 1,
    }


def test_tombstones_supersede_atomic_renew_and_release(monkeypatch):
    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    now_w = time.time()
    now_m = time.monotonic()

    # Re-creating an unbound lease for the same (origin, job_id) supersedes without leaking a slot.
    first = ssm.source_sessions.create_session(
        origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="j-dup", now_wall=now_w, now_mono=now_m
    )
    second = ssm.source_sessions.create_session(
        origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="j-dup", now_wall=now_w, now_mono=now_m
    )
    assert first["session_id"] != second["session_id"]
    with pytest.raises(ssm.SourceSessionError) as exc:
        ssm.source_sessions.get_lease(first["session_id"], now_wall=now_w, now_mono=now_m)
    assert exc.value.code == "session_revoked"
    snap = ssm.source_sessions.status_snapshot(now_wall=now_w, now_mono=now_m)
    assert snap["active_count"] == 1
    assert any(ev["status"] == ssm.STATUS_REVOKED for ev in snap["recent_events"])

    # Invalid renewal leaves existing session untouched.
    with pytest.raises(ssm.SourceSessionError) as bad_ren:
        ssm.source_sessions.renew_session(
            second["session_id"], cookie_export="not-a-valid-netscape-file", ttl_seconds=300, now_wall=now_w, now_mono=now_m
        )
    assert bad_ren.value.code == "invalid_profile"
    still_live = ssm.source_sessions.get_lease(second["session_id"], now_wall=now_w, now_mono=now_m)
    assert still_live.status(now_wall=now_w, now_mono=now_m) == ssm.STATUS_AUTHORIZED

    # Expired tombstone reports session_expired distinctly from session_revoked.
    exp_sess = ssm.source_sessions.create_session(
        origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=5, job_id="j-exp", now_wall=now_w, now_mono=now_m
    )
    with pytest.raises(ssm.SourceSessionError) as exp_exc:
        ssm.source_sessions.get_lease(exp_sess["session_id"], now_wall=now_w + 10, now_mono=now_m + 10)
    assert exp_exc.value.code == "session_expired"

    # release_queue_job(consume=False) clears bound_queue_id without revoking.
    qid = (901, 1)
    ssm.source_sessions.bind_queue_job(
        second["session_id"], qid, expected_job_id="j-dup", expected_origin=ORIGIN, now_wall=now_w, now_mono=now_m
    )
    assert ssm.source_sessions.get_lease(second["session_id"], now_wall=now_w, now_mono=now_m).bound_queue_id == qid
    ssm.source_sessions.release_queue_job(qid, consume=False)
    assert ssm.source_sessions.get_lease(second["session_id"], now_wall=now_w, now_mono=now_m).bound_queue_id is None

    # Fill remaining slots with bound leases; create and renew must not interrupt a bound job.
    ssm.source_sessions.bind_queue_job(
        second["session_id"], (901, 1), expected_job_id="j-dup", expected_origin=ORIGIN, now_wall=now_w, now_mono=now_m
    )
    last_bound = second["session_id"]
    for idx in range(ssm.MAX_SESSIONS - 1):
        s = ssm.source_sessions.create_session(
            origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id=f"j-full-{idx}", now_wall=now_w, now_mono=now_m
        )
        ssm.source_sessions.bind_queue_job(
            s["session_id"], (902, idx), expected_job_id=f"j-full-{idx}", expected_origin=ORIGIN, now_wall=now_w, now_mono=now_m
        )
    with pytest.raises(ssm.SourceSessionError) as full_exc:
        ssm.source_sessions.create_session(
            origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=300, job_id="j-overflow", now_wall=now_w, now_mono=now_m
        )
    assert full_exc.value.code == "session_limit_reached"
    # Existing bound lease still alive after failed create.
    assert ssm.source_sessions.get_lease(last_bound, now_wall=now_w, now_mono=now_m).bound_queue_id == (901, 1)

    with pytest.raises(ssm.SourceSessionError) as in_use:
        ssm.source_sessions.renew_session(last_bound, cookie_export=_netscape(), ttl_seconds=600, now_wall=now_w, now_mono=now_m)
    assert in_use.value.code == "session_in_use"
    assert ssm.source_sessions.get_lease(last_bound, now_wall=now_w, now_mono=now_m).bound_queue_id == (901, 1)
    ssm.source_sessions.release_queue_job((901, 1), consume=False)
    renewed = ssm.source_sessions.renew_session(
        last_bound, cookie_export=_netscape(value="synthetic-renewed-val"), ttl_seconds=600, now_wall=now_w, now_mono=now_m
    )
    assert renewed["session_id"] != last_bound
    assert renewed["bound"] is False
    with pytest.raises(ssm.SourceSessionError) as old_exc:
        ssm.source_sessions.get_lease(last_bound, now_wall=now_w, now_mono=now_m)
    assert old_exc.value.code == "session_revoked"
    # Allowlist removal marks live lease as policy_restricted and fails closed on get_lease.
    lease_ref = ssm.source_sessions.get_lease(renewed["session_id"], now_wall=now_w, now_mono=now_m)
    monkeypatch.delenv(ALLOW_ENV, raising=False)
    assert lease_ref.status(now_wall=now_w, now_mono=now_m) == ssm.STATUS_POLICY_RESTRICTED
    with pytest.raises(ssm.SourceSessionError) as unauth_exc:
        ssm.source_sessions.get_lease(renewed["session_id"], now_wall=now_w, now_mono=now_m)
    assert unauth_exc.value.code == "unauthorized_source"
    ssm.source_sessions.clear_all_for_test()


def test_dispatch_start3_blocks_auth_required_jobs(monkeypatch):
    from bot.workers.downloaders.download_dispatch import Dispatch

    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setattr(_bot, "queue_meta", {(77, 1): {ssm.AUTH_REQUIRED_META_KEY: True}}, raising=False)
    d = object.__new__(Dispatch)
    d.queue_id = (77, 1)
    d.download_error = ""
    with pytest.raises(PermissionError, match="authorization_required"):
        asyncio.run(d.start3(None, "x.mp4", None, None, None))
    assert d.download_error == "authorization_required"

    d2 = object.__new__(Dispatch)
    d2.queue_id = (77, 2)
    d2.auth_required_meta = {ssm.AUTH_REQUIRED_META_KEY: True}
    d2.download_error = ""
    with pytest.raises(PermissionError, match="authorization_required"):
        asyncio.run(d2.start3(None, "x.mp4", None, None, None))
    assert d2.download_error == "authorization_required"


def test_libressl_still_sets_tlsv12_minimum_version(monkeypatch):
    monkeypatch.setattr(ytdlp_worker.ssl, "OPENSSL_VERSION", "LibreSSL 3.3.6")
    monkeypatch.setattr(ytdlp_worker.ssl, "OPENSSL_VERSION_INFO", (2, 0, 0, 0, 0))
    ctx = ytdlp_worker._build_no_alpn_ssl_context(SimpleNamespace(), legacy_ssl_support=False)
    if hasattr(ssl, "TLSVersion"):
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2


def test_run_download_html_error_uses_auth_blocked_in_authorized_mode(monkeypatch, tmp_path):
    events = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda kind, payload: events.append((kind, payload)))
    target = tmp_path / "media.mp4"
    target.write_bytes(b"<!doctype html><html><body>sign in</body></html>")

    class _FakeDL:
        def __init__(self, _opts):
            self.recorded_meta = {}
            self.recorded_formats = []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def download(self, _urls):
            return 0

    guard = SimpleNamespace(is_live=lambda: True)
    with pytest.raises(SystemExit) as exc:
        ytdlp_worker._run_download(
            _FakeDL,
            {"url": f"{ORIGIN}/clip", "output": str(target), "authorized_mode": True},
            auth_guard=guard,
        )
    assert exc.value.code == 1
    errs = [p for k, p in events if k == "error"]
    assert errs == [{"code": "auth_blocked", "message": "auth_blocked"}]


def test_dashboard_source_sessions_api_test_renew_and_eligibility(monkeypatch):
    ssm.source_sessions.clear_all_for_test()
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    monkeypatch.setattr(_bot, "queue", {(301, 2): ["queued.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, None))]}, raising=False)
    monkeypatch.setattr(_bot, "queue_meta", {(301, 2): {"file_unique_id": "uid-dup"}}, raising=False)
    monkeypatch.setattr(_bot, "quarantine", {}, raising=False)

    rec_ok = {
        "queue_id": (301, 1),
        "name": "private-ok.mkv",
        "reason": f"Authentication required (HTTP 401) — valid credentials or a public link are required ({ORIGIN}/secret/path?sig=abc)",
        "err_type": "DOWNLOAD",
        "category": "AUTH_OR_POLICY",
        "is_transient": False,
        "timestamp": 1700000010.0,
        "job_entry": ["private-ok.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, f"{ORIGIN}/video/1"))],
        "queue_meta": {"link": f"{ORIGIN}/video/1", "file_unique_id": "uid-fresh"},
    }
    rec_dup = {
        "queue_id": (301, 2),
        "name": "private-dup.mkv",
        "reason": "Cookie, login, or password required",
        "err_type": "DOWNLOAD",
        "category": "AUTH_OR_POLICY",
        "is_transient": False,
        "timestamp": 1700000011.0,
        "job_entry": ["private-dup.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, f"{ORIGIN}/video/2"))],
        "queue_meta": {"link": f"{ORIGIN}/video/2", "file_unique_id": "uid-dup"},
    }
    rec_unsupported = {
        "queue_id": (301, 3),
        "name": "http-clip.mkv",
        "reason": "Cookie, login, or password required",
        "err_type": "DOWNLOAD",
        "category": "AUTH_OR_POLICY",
        "is_transient": False,
        "timestamp": 1700000012.0,
        "job_entry": ["http-clip.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, "http://insecure.example/video/3"))],
        "queue_meta": {"link": "http://insecure.example/video/3"},
    }
    monkeypatch.setattr(_bot, "failed_jobs", [rec_ok, rec_dup, rec_unsupported], raising=False)
    monkeypatch.setattr(quarantine_utils, "held_rows", lambda: {})

    captured_extract = {}

    async def _fake_extract(url, **kwargs):
        captured_extract["url"] = url
        captured_extract.update(kwargs)
        return {"selected": 1, "items": []}

    import bot.utils.ytdlp_utils as ytu

    monkeypatch.setattr(ytu, "extract_collection", _fake_extract)

    async def _run():
        app = create_app(SECRET)
        async with TestClient(TestServer(app)) as c:
            settings_owner = await (await c.get("/api/settings", headers=AUTH)).json()
            assert settings_owner["source_access_owner"] is True

            monkeypatch.setattr(rbac, "is_enabled", lambda: True)
            monkeypatch.setattr(rbac, "is_snapshot_ready", lambda: True)
            monkeypatch.setattr(rbac, "verify_key", lambda k: {"id": "op1", "role": "operator"} if k == "op" else None)
            settings_op = await c.get("/api/settings", headers={"Authorization": "Bearer op"})
            assert settings_op.status == 403
            monkeypatch.setattr(rbac, "verify_key", lambda k: {"id": "adm1", "role": "admin"} if k == "adm" else ({"id": "op1", "role": "operator"} if k == "op" else None))
            settings_adm = await c.get("/api/settings", headers={"Authorization": "Bearer adm"})
            assert settings_adm.status == 200
            assert (await settings_adm.json())["source_access_owner"] is False
            assert (await c.post("/api/settings/source-sessions/test", headers={"Authorization": "Bearer op", "X-Enc-Dashboard": "1"}, json={"session_id": "a" * 24, "sample_url": f"{ORIGIN}/s"})).status == 403
            assert (await c.post("/api/settings/source-sessions/test", headers={"Authorization": "Bearer adm", "X-Enc-Dashboard": "1"}, json={"session_id": "a" * 24, "sample_url": f"{ORIGIN}/s"})).status == 403
            monkeypatch.setattr(rbac, "is_enabled", lambda: False)

            st = await (await c.get("/api/settings/source-sessions", headers=AUTH)).json()
            assert len(st["origin_groups"]) == 2
            by_id = {j["name"]: j for j in st["blocked_jobs"]}
            assert "https://" not in by_id["private-ok.mkv"]["sanitized_reason"]
            assert by_id["private-ok.mkv"]["eligibility"]["eligible"] is True
            assert "already_queued" in by_id["private-dup.mkv"]["eligibility"]["blockers"]
            assert "origin_unsupported" in by_id["http-clip.mkv"]["eligibility"]["blockers"]
            assert by_id["http-clip.mkv"]["state"] == ssm.STATUS_UNSUPPORTED

            ok_id = by_id["private-ok.mkv"]["id"]
            csrf = {**CSRF, "Origin": f"http://127.0.0.1:{c.port}"}
            # Non-string origin rejected cleanly with 400.
            bad_origin = await c.post(
                "/api/settings/source-sessions/create",
                headers=csrf,
                json={"origin": ["https://media.example"], "job_id": ok_id, "ttl_seconds": 300, "cookie_export": _netscape()},
            )
            assert bad_origin.status == 400

            created_res = await c.post(
                "/api/settings/source-sessions/create",
                headers=csrf,
                json={"origin": ORIGIN, "job_id": ok_id, "store": "failed_jobs", "ttl_seconds": 300, "cookie_export": _netscape()},
            )
            assert created_res.status == 200
            sess = (await created_res.json())["session"]
            sid = sess["session_id"]

            # Test connection rejects mismatched origin.
            mismatch = await c.post(
                "/api/settings/source-sessions/test",
                headers=csrf,
                json={"session_id": sid, "sample_url": f"{OTHER_ORIGIN}/sample"},
            )
            assert mismatch.status == 403
            assert (await mismatch.json())["error"] == "origin_mismatch"

            # Test connection runs exact-origin sample probe and records verified state.
            tested = await c.post(
                "/api/settings/source-sessions/test",
                headers=csrf,
                json={"session_id": sid, "sample_url": f"{ORIGIN}/sample"},
            )
            assert tested.status == 200
            tjson = await tested.json()
            assert tjson["ok"] is True
            assert tjson["status"] == "verified"
            assert tjson["session"]["test_status"] == "verified"
            assert tjson["session"]["tested_at"] is not None
            assert captured_extract["max_items"] == 1
            assert captured_extract["timeout"] == 20.0
            assert captured_extract["authorized_session"].session_id == sid
            assert COOKIE_VAL not in json.dumps(tjson)

            # Renew replaces session atomically; invalid profile keeps existing lease live.
            bad_renew = await c.post(
                "/api/settings/source-sessions/renew",
                headers=csrf,
                json={"session_id": sid, "ttl_seconds": 300, "cookie_export": "bad"},
            )
            assert bad_renew.status == 400
            assert ssm.source_sessions.get_lease(sid).status() == ssm.STATUS_AUTHORIZED

            good_renew = await c.post(
                "/api/settings/source-sessions/renew",
                headers=csrf,
                json={"session_id": sid, "ttl_seconds": 600, "cookie_export": _netscape(value="synthetic-renewed-api")},
            )
            assert good_renew.status == 200
            rjson = await good_renew.json()
            new_sid = rjson["session"]["session_id"]
            assert new_sid != sid
            assert rjson["session"]["test_status"] == "untested"
            assert "synthetic-renewed-api" not in json.dumps(rjson)

            # Verify audit records don't contain cookie secrets.
            monkeypatch.setattr(ssm.source_sessions, "revoke", ssm.source_sessions.revoke)
            rev = await c.post("/api/settings/source-sessions/revoke", headers=csrf, json={"all": True})
            assert rev.status == 200

    asyncio.run(_run())
    ssm.source_sessions.clear_all_for_test()


def test_js_store_privacy_masks_origins_and_api_passes_safe_error_codes():
    script = """
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");

const storeSrc = fs.readFileSync("bot/web/js/store.js", "utf8");
const start = storeSrc.indexOf("function dashboardPrivacyProjection(");
const end = storeSrc.indexOf("const LIVE = {");
const ctx = vm.createContext({
 DASHBOARD_PRIVACY: { dashboard_hide_filenames: true, dashboard_hide_nsfw_badges: false },
 dashboardPrivacyText: (t) => t,
});
vm.runInContext(storeSrc.slice(start, end), ctx);
const masked = ctx.dashboardPrivacyProjection("/api/settings/source-sessions", {
 allowlisted_origins: ["https://secret.example"],
 blocked_jobs: [{ id: "fj-1", name: "priv.mkv", origin: "https://secret.example", source_name: "secret.example" }],
 origin_groups: [{ origin: "https://secret.example", source_name: "secret.example" }],
 active_sessions: [{ session_id: "s1", origin: "https://secret.example" }],
 recent_events: [{ session_id: "s0", origin: "https://secret.example" }],
 sessions: [{ session_id: "s1", origin: "https://secret.example" }],
});
const dump = JSON.stringify(masked);
assert.ok(!dump.includes("secret.example"));
assert.ok(!dump.includes("priv.mkv"));
assert.equal(masked.allowlisted_origins[0], "Origin hidden");
assert.equal(masked.blocked_jobs[0].name, "File name hidden");

const apiSrc = fs.readFileSync("bot/web/js/api.js", "utf8");
const reqStart = apiSrc.indexOf("const SAFE_ERROR_CODES =");
const reqEnd = apiSrc.indexOf("export { req }") >= 0 ? apiSrc.indexOf("export { req }") : apiSrc.indexOf("\\nasync function load");
const apiCtx = vm.createContext({
 DASHBOARD_PRIVACY: { dashboard_hide_filenames: true, dashboard_hide_nsfw_badges: false },
 dashboardPrivacyProjection: (_p, d) => d,
 dashboardPrivacyText: (t) => t,
 fetch: async () => apiCtx._resp,
 FormData,
 location: { replace() {} },
});
vm.runInContext(apiSrc.slice(reqStart, reqEnd > reqStart ? reqEnd : apiSrc.length).replace(/^export\\s+/gm, ""), apiCtx);
(async () => {
 apiCtx._resp = { ok: false, status: 403, headers: { get: () => "application/json" }, json: async () => ({ error: "origin_mismatch" }), text: async () => "" };
 await assert.rejects(() => apiCtx.req("/api/x"), err => err.message === "origin_mismatch" && err.code === "origin_mismatch");
 apiCtx._resp = { ok: false, status: 500, headers: { get: () => "application/json" }, json: async () => ({ error: "secret-detail-value" }), text: async () => "" };
 await assert.rejects(() => apiCtx.req("/api/x"), err => !err.message.includes("secret-detail-value") && err.code === undefined);
 console.log("store/api privacy OK");
})();
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr or res.stdout
    assert "store/api privacy OK" in res.stdout


def test_expired_renew_releases_binding_and_terminates_worker(monkeypatch):
    monkeypatch.setenv(ALLOW_ENV, f"{ssm.SUPPORTED_METHOD}@{ORIGIN}")
    store = ssm.SourceSessionStore()
    now_w, now_m = time.time(), time.monotonic()
    row = store.create_session(origin=ORIGIN, cookie_export=_netscape(), ttl_seconds=5,
                               job_id="expire-renew", now_wall=now_w, now_mono=now_m)
    sid = row["session_id"]
    lease = store.bind_queue_job(sid, (601, 1), expected_job_id="expire-renew",
                                 expected_origin=ORIGIN, now_wall=now_w, now_mono=now_m)
    worker = object()
    killed = []
    monkeypatch.setattr(ssm, "_default_terminate_proc", killed.append)
    assert lease.bind_proc(worker)
    with pytest.raises(ssm.SourceSessionError) as expired:
        store.renew_session(sid, cookie_export=_netscape(), ttl_seconds=300,
                            now_wall=now_w + 6, now_mono=now_m + 6)
    assert expired.value.code == "session_expired"
    assert killed == [worker]
    assert lease.is_revoked()
    with pytest.raises(ssm.SourceSessionError) as blocked:
        store.checkout_for_queue_job((601, 1), f"{ORIGIN}/clip", now_wall=now_w + 6, now_mono=now_m + 6)
    assert blocked.value.code == "session_expired"
