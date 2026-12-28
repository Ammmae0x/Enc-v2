"""Phase 3 regression tests for auth guards, ReDoS, FFmpeg templates, SSRF, OTP/CSRF, CSV, history, captions, and APIs."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot, conf
from bot.utils import (
    autorule_utils,
    backup_utils,
    caption_template,
    preset_utils,
    quarantine_utils,
    queue_intel,
    queue_query,
    queue_utils,
    ui_utils,
)
from bot.web import api, auth, ops, server
from bot.workers.handlers import (
    manage_diag,
    manage_lifecycle,
    media_trim,
    queue_bulk,
    queue_enqueue,
)
from tests.dashboard_client import dashboard_post


def _owner_id() -> int:
    return int(str(conf.OWNER).split()[0])


@pytest.mark.asyncio
async def test_f06_auth_guards_and_token_atomicity(tmp_path):
    owner = _owner_id()
    other = owner + 999
    old_q = dict(_bot.queue)
    old_m = dict(_bot.queue_meta)
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _bot.queue[(owner, 1)] = ["active.mkv", (owner, None), ("v", "f", ("", ""), None, (False, ""))]
        _bot.queue[(owner, 2)] = ["owners_job.mkv", (owner, None), ("v", "f", ("", ""), None, (False, ""))]
        tok = queue_utils.register_qm_key((owner, 2))

        # Non-owner cannot mutate owner's job via qm_del_ or set invalid preset
        q_non_owner = SimpleNamespace(
            from_user=SimpleNamespace(id=other),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100), id=1),
            data=f"qm_del_{tok}_1",
            answer=AsyncMock(),
        )
        with patch("bot.utils.queue_utils.user_is_allowed", return_value=True):
            await queue_utils.handle_queue_manage_callback(None, q_non_owner)
        assert (owner, 2) in _bot.queue

        # Invalid preset rejected in qm_setp_
        q_bad_preset = SimpleNamespace(
            from_user=SimpleNamespace(id=owner),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100), id=1),
            data=f"qm_setp_{tok}_1_does_not_exist_preset",
            answer=AsyncMock(),
        )
        await queue_utils.handle_queue_manage_callback(None, q_bad_preset)
        assert "preset" not in (_bot.queue_meta.get((owner, 2)) or {})

        # Non-owner cannot run /qbulk sort episode
        ev = SimpleNamespace(sender_id=other, reply=AsyncMock())
        with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True):
            await queue_bulk.qbulk_cmd(ev, "sort episode")
        assert "Owner only" in ev.reply.await_args.args[0]

        # Non-owner cannot consume someone else's dupf_ token
        from bot.workers.handlers import queue as queue_facade
        queue_facade._DUP_FORCE_TOKENS["tokdup"] = {"ts": time.time(), "sender_id": owner, "chat_id": -1, "msg_id": 1}
        q_dup = SimpleNamespace(
            from_user=SimpleNamespace(id=other),
            message=SimpleNamespace(chat=SimpleNamespace(id=-1), id=1),
            data="dupf_tokdup",
            answer=AsyncMock(),
        )
        with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True):
            await queue_enqueue.dup_force_callback(None, q_dup)
        assert "tokdup" in queue_facade._DUP_FORCE_TOKENS
        queue_facade._DUP_FORCE_TOKENS.pop("tokdup", None)

        # crfe_ pops token BEFORE async get_messages await
        from bot.workers.handlers import media_tools
        media_tools._ESTIMATOR_SESSIONS["tokest"] = {"user_id": owner, "chat_id": -1, "msg_id": 10}

        async def _check_popped(*a, **kw):
            assert "tokest" not in media_tools._ESTIMATOR_SESSIONS
            return None

        q_est = SimpleNamespace(
            from_user=SimpleNamespace(id=owner),
            message=SimpleNamespace(chat=SimpleNamespace(id=-1), id=1),
            data="crfe_tokest_fast",
            answer=AsyncMock(),
        )
        cli = SimpleNamespace(get_messages=AsyncMock(side_effect=_check_popped))
        await media_trim.estimator_action_callback(cli, q_est)
        assert cli.get_messages.await_count == 1

        # /clean unknown_arg must NOT wipe queue or invoke _execute_clean_all
        ev_clean = SimpleNamespace(sender_id=owner, reply=AsyncMock())
        with patch("bot.workers.handlers.manage._execute_clean_all", AsyncMock()) as m_clean:
            await manage_lifecycle.clean(ev_clean, "bogus_target", None)
            m_clean.assert_not_awaited()
    finally:
        _bot.queue.clear()
        _bot.queue.update(old_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(old_m)


def test_f07_redos_patterns_rejected_in_autorules_and_queue_query():
    for bad in (r"(a+)+$", r"([a-zA-Z]+)*$", r"(a|aa)+$", r"(.*a){10}$", "a" * 300):
        with pytest.raises(ValueError):
            queue_query.compile_safe_regex(bad)
        with pytest.raises(ValueError):
            autorule_utils._compile_autorule_regex(bad)
    # Normal patterns still compile fast
    assert queue_query.compile_safe_regex(r"^\[SubsPlease\].*1080p.*\.mkv$").search("[SubsPlease] Foo 1080p.mkv")


@pytest.mark.asyncio
async def test_f08_preset_validation_blocks_filters_muxers_shell_and_testcmd_owner_only(tmp_path):
    pfile = str(tmp_path / "presets.json")
    for bad in (
        "ffmpeg -i {} -vf movie=/etc/passwd {} -y",
        "ffmpeg -i {} -vf subtitles=/etc/passwd {} -y",
        "ffmpeg -i {} -f segment out_%d.mkv {} -y",
        "ffmpeg -i {} -f hls {} -y",
        "ffmpeg -i {} -metadata title={} {} -y",
        "ffmpeg -i {} -c:v libx265 {} ; id",
        "ffmpeg -i {} -c:v libx265 {} | cat",
        "ffmpeg -i {} -c:v libx265 {} -y\necho pwn",
        "ffmpeg -i {} -vf scale=1:1 -i subfile:/etc/passwd {} -y",
    ):
        with pytest.raises(ValueError):
            preset_utils.save_preset("evil", bad, path=pfile)

    # Non-owner /testcmd denied
    ev = SimpleNamespace(sender_id=_owner_id() + 555, delete=AsyncMock())
    with patch("bot.workers.handlers.manage.user_is_allowed", return_value=True), \
         patch("bot.workers.handlers.manage.try_delete", AsyncMock()) as m_del:
        await manage_diag.testcmd_cmd(ev, "ffmpeg -i {} -c:v copy {}", None)
        m_del.assert_awaited_once()


@pytest.mark.asyncio
async def test_f16_f17_f18_f21_f28_web_security_hardening(tmp_path, monkeypatch):
    app = server.create_app("secret-tok")
    async with TestClient(TestServer(app)) as client:
        # F-21: /healthz with bad bearer must NOT rate-limit real authenticated endpoints
        for _ in range(10):
            r = await client.get("/healthz", headers={"Authorization": "Bearer wrong"})
            assert r.status == 200
        assert (await client.get("/api/overview", headers={"Authorization": "Bearer secret-tok"})).status == 200

        # F-21: _is_secure_request uses exact host match, not prefix match
        monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "app.example")
        fake_req = SimpleNamespace(
            remote="1.2.3.4",
            headers={},
            secure=False,
            url=SimpleNamespace(host="app.example.evil.com"),
            host="app.example.evil.com",
        )
        assert server._is_secure_request(fake_req) is False

        # F-18: /login/request_code rejects Origin: null and does NOT lock cooldown if send() fails
        r_null = await dashboard_post(client, "/login/request_code", headers={"Origin": "null"})
        assert r_null.status == 403
        r_nocsrf = await client.post("/login/request_code")
        assert r_nocsrf.status == 403
        state = app[auth.KEY]
        monkeypatch.setattr(state, "send", AsyncMock(side_effect=RuntimeError("tg down")))
        r_fail = await dashboard_post(client, "/login/request_code", headers={"X-Enc-Dashboard": "1"})
        assert r_fail.status == 503
        assert state.next_request == 0

        # F-16: nested multipart/mixed inside multipart/form-data returns 400 instead of 500
        raw_mp = (
            b"--outer\r\n"
            b'Content-Disposition: form-data; name="file"; filename="b.json"\r\n'
            b"Content-Type: multipart/mixed; boundary=inner\r\n\r\n"
            b"--inner\r\n"
            b"Content-Type: text/plain\r\n\r\nhello\r\n"
            b"--inner--\r\n"
            b"--outer--\r\n"
        )
        r_mp = await dashboard_post(client,
            "/api/backup/restore",
            data=raw_mp,
            headers={
                "Authorization": "Bearer secret-tok",
                "Content-Type": "multipart/form-data; boundary=outer",
            },
        )
        assert r_mp.status == 400

        # F-28: revision: true must NOT match queue_version == 1
        old_ver = _bot.queue_version
        try:
            _bot.queue_version = 1
            r_rev = await dashboard_post(client,
                "/api/queue/clear_idle",
                json={"confirm": True, "revision": True},
                headers={"Authorization": "Bearer secret-tok"},
            )
            assert r_rev.status == 409
        finally:
            _bot.queue_version = old_ver

    # F-17: backup_utils & quarantine_utils reject disallowed URL schemes
    bad_entry = ["x.mkv", (1, None), ("v", "f", ("aria2", "None"), None, (True, "file:///etc/passwd"))]
    ok_b, msg_b, _ = backup_utils.validate_backup_payload(
        {"version": 1, "queue": [{"queue_id": [1, 2], "queue_id_is_tuple": True, "entry": bad_entry}]}
    )
    assert ok_b is False and "scheme" in msg_b.lower()
    with pytest.raises(ValueError, match="scheme"):
        quarantine_utils.validate(
            {
                quarantine_utils.key((1, 2)): {
                    "count": 1,
                    "held": True,
                    "record": {"name": "x.mkv", "reason": "err", "queue_id": [1, 2], "queue_id_is_tuple": True, "job_entry": bad_entry},
                }
            }
        )

    # F-28: api drain tolerates empty OWNER
    with patch.object(conf, "OWNER", "   "):
        old_paused = list(_bot.paused)
        old_draining = _bot.draining
        try:
            _bot.paused[:] = []
            _bot.draining = False
            await api.change("/api/queue/drain", {})
            assert _bot.drain_owner == 0
        finally:
            _bot.paused[:] = old_paused
            _bot.draining = old_draining


def test_f20_f22_f24_csv_history_and_caption_safety():
    # F-20: CSV neutralizes control/BOM/newline triggers while exempting finite negative floats
    assert ops._csv_safe_cell(-0.5) == "-0.5"
    assert ops._csv_safe_cell("\ufeff=CMD()").startswith("'")
    assert ops._csv_safe_cell("\n+1+1").startswith("'")
    assert ops._csv_safe_cell("  @SUM(A1)").startswith("'")

    # F-22: malformed records, q=none, sort=ssim 0.0, timestamp: None
    old_hist = _bot.encode_history
    try:
        _bot.encode_history = {
            "records": [
                "not-a-dict",
                {"name": "zero_ssim.mkv", "preset": None, "input_bytes": 1000, "output_bytes": 500, "ssim": 0.0, "timestamp": None},
                {"name": "none_ssim.mkv", "preset": "fast", "input_bytes": 1000, "output_bytes": 400, "ssim": None, "timestamp": 100},
            ]
        }
        assert queue_intel.daily_totals(_bot.encode_history["records"])["input_bytes"] == 0
        assert ops._filter_sort_history(_bot.encode_history["records"], {"q": "none"}) == [
            _bot.encode_history["records"][2]
        ]
        ssim_sorted = ops._filter_sort_history(_bot.encode_history["records"], {"sort": "ssim"})
        assert ssim_sorted[0]["name"] == "zero_ssim.mkv"
        csv_bytes, _, cnt = ops.history_export_csv({})
        assert cnt == 2 and b"50.0" in csv_bytes
    finally:
        _bot.encode_history = old_hist

    # F-24: conditional branch HTML balance, NUL strip, and plain caption clamping
    ok_ct, _, err_ct = caption_template.validate_caption_template("{{#if vcodec}}<b>{{/if}}{title}")
    assert ok_ct is False and err_ct
    rendered = caption_template.render_caption_template("{title} [{vcodec}]", {"title": "a\x00b", "vcodec": ""})
    assert "\x00" not in rendered and "ab" in rendered
    plain_cap = "<b>not html</b> " * 100
    clamped = ui_utils.clamp_telegram_caption(plain_cap, 40)
    assert clamped.endswith("…") and not clamped.endswith("</b>") and len(clamped) <= 40
