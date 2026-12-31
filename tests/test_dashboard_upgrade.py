"""Offline dashboard integration using local aiohttp and isolated SQLite."""

import asyncio
import copy
import os
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import bot.web as dashboard
from bot.config import _bot
from bot.utils import web_subs
from bot.web import api, auth, intake, media, server
from tests.dashboard_client import dashboard_post

TOKEN = "test-only"
HEAD = {"Authorization": f"Bearer {TOKEN}"}
NULL = {"Origin": "null"}
JOB = (1, 2)


@pytest.fixture
async def client():
    async with TestClient(TestServer(server.create_app(TOKEN)), headers=HEAD) as c:
        yield c


@pytest.fixture
def queued(monkeypatch):
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "job_map_overrides", {})
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    for i in (1, 2):
        _bot.queue[(1, i)] = [
            f"{i}.mp4",
            (1, None),
            (1, None, ("aria2", "None"), None, (True, "url")),
        ]
    return {"id": api.identity(JOB), "revision": _bot.queue_version}


def test_codes(monkeypatch):
    state = auth.Auth()
    key, _, code, magic = state.issue()
    assert len(code) == 8 and code.isdigit()
    compare = Mock(wraps=auth.hmac.compare_digest)
    monkeypatch.setattr(auth.hmac, "compare_digest", compare)
    assert state.consume(code) and compare.call_count == 2
    assert not state.consume(code) and not state.consume(magic)
    key, _, code, _ = state.issue()
    state.pending[key]["until"] = 0
    assert not state.consume(code)
    for _ in range(8):
        state.issue()
    assert len(state.pending) == 5


async def test_zero_token_and_restart(monkeypatch):
    app = server.create_app()
    async with TestClient(TestServer(app)) as c:
        state = app[auth.KEY]
        _, _, _, magic = state.issue()
        page = await c.get("/login?code=" + magic)
        assert "Use API Token" not in await page.text() and not page.cookies
        assert (await dashboard_post(c, "/login", json={"token": ""})).status == 401
        res = await dashboard_post(c,
            "/login/otp", headers={}, json={"code": magic, "remember": True}
        )
        assert res.status == 200
        cookie = res.cookies[server.COOKIE]
        assert (
            cookie["httponly"]
            and cookie["samesite"] == "Strict"
            and int(cookie["max-age"]) == 2592000
        )
        assert (await dashboard_post(c, "/login", json={"code": magic})).status == 401
        stored = await asyncio.to_thread(state.db.read, "web_sessions")
        assert list(stored) == [auth.digest(cookie.value)] and cookie.value not in repr(
            stored
        )
    async with TestClient(TestServer(server.create_app())) as c:
        c.session.cookie_jar.update_cookies({server.COOKIE: cookie.value})
        path = "/api/auth/sessions"
        rows = (await (await c.get(path)).json())["sessions"]
        assert len(rows) == 1 and rows[0]["is_current"] and len(rows[0]["id"]) == 16
        res = await dashboard_post(c,
            "/api/auth/revoke",
            headers={"X-Enc-Dashboard": "1"},
            json={"session_id": rows[0]["id"]},
        )
        assert res.status == 200 and (await c.get(path)).status == 401


@pytest.mark.parametrize("choice", ["yes", "no"])
async def test_request_and_approval(client, monkeypatch, choice):
    monkeypatch.setattr(dashboard, "_runner", NS(app=client.app))
    send = AsyncMock()
    monkeypatch.setattr(auth.pyro, "send_message", send)
    path = "/login/request_code"
    assert (await dashboard_post(client, path, headers=NULL)).status == 403
    res = await dashboard_post(client, path, headers={"X-Enc-Dashboard": "1"})
    body = await res.json()
    assert set(body) == {"ok", "challenge_id"}
    assert (await dashboard_post(client, path, headers={"X-Enc-Dashboard": "1"})).status == 429
    assert send.await_count == 1
    poll = "/login/poll"
    challenge = {"challenge_id": body["challenge_id"]}
    assert (await dashboard_post(client, poll, json=challenge)).status == 202
    assert (await dashboard_post(client, poll, json={"challenge_id": "invalid"})).status == 410
    key = next(iter(client.app[auth.KEY].pending))
    q = NS(
        from_user=NS(id=auth._primary_owner_id()),
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        data=f"web_{choice}_{key}",
    )
    await auth.approval(None, q)
    result = await dashboard_post(client, poll, json=challenge)
    assert (server.COOKIE in result.cookies) == (choice == "yes")
    assert (await dashboard_post(client, poll, json=challenge)).status == 410


async def test_command_and_revoke(client, monkeypatch):
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "demo.example")
    monkeypatch.setattr(dashboard, "_runner", NS(app=client.app))
    send = AsyncMock()
    monkeypatch.setattr(auth.pyro, "send_message", send)
    event = NS(sender_id=9, chat_id=-100, reply=AsyncMock())
    await auth.web_cmd(event, "")
    send.assert_not_awaited()
    event.sender_id = auth._primary_owner_id()
    await auth.web_cmd(event, "login")
    owner, text = send.await_args.args
    assert owner == event.sender_id and "https://demo.example/login?code=" in text
    assert event.reply.await_args.args == ("Check your private messages.",)
    assert (await client.get("/api/auth/sessions", headers=NULL)).status == 403
    assert (await dashboard_post(client, "/logout", headers=NULL)).status == 403
    assert (await dashboard_post(client, "/login", json={"token": TOKEN})).status == 200
    stream = await client.get("/api/stream")
    await stream.content.readline()
    await auth.web_cmd(event, "revoke")
    await asyncio.wait_for(stream.read(), 1)
    assert not client.app[auth.KEY].sessions and not client.app[auth.KEY].pending


@pytest.mark.parametrize("failure", [False, RuntimeError(), asyncio.CancelledError()])
async def test_session_rollback(client, monkeypatch, failure):
    state = client.app[auth.KEY]
    await state.create("", False, "ip", "ua")
    old = state.sessions.copy()
    monkeypatch.setattr(
        auth, "_save_local", AsyncMock(return_value=False, side_effect=failure or None)
    )
    with pytest.raises(
        asyncio.CancelledError
        if isinstance(failure, asyncio.CancelledError)
        else web.HTTPServiceUnavailable
    ):
        await state.revoke()
    assert (
        state.sessions == old == await asyncio.to_thread(state.db.read, "web_sessions")
    )


def _fixture_thumbnail():
    out = BytesIO()
    Image.new("RGB", (4, 4), "red").save(out, format="JPEG")
    return out.getvalue()


@pytest.fixture
def movie(monkeypatch):
    row = {"output_chat": -100, "output_msg": 12, "name": "clip.mp4"}
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})
    monkeypatch.setattr(media, "CHUNK", 4)
    monkeypatch.setattr(media, "slots", asyncio.BoundedSemaphore(2))
    thumb_bytes = _fixture_thumbnail()
    picture = NS(file_size=len(thumb_bytes))
    video = NS(file_size=10, thumbs=[picture])
    monkeypatch.setattr(
        media.tg_gate, "execute", AsyncMock(return_value=NS(video=video))
    )

    async def stream(msg, offset=0, limit=1):
        if msg is picture:
            yield thumb_bytes
            return
        for i in range(offset, offset + limit):
            yield b"0123456789"[4 * i : 4 * i + 4]

    monkeypatch.setattr(media.pyro, "stream_media", stream)
    return "/api/media/stream/" + media.history_id(row)


@pytest.mark.parametrize(
    "span,status,data",
    [
        (None, 200, b"0123456789"),
        ("bytes=3-8", 206, b"345678"),
        ("bytes=0-0", 206, b"0"),
        ("bytes=-500", 206, b"0123456789"),
        ("bytes=-00", 416, None),
        ("bytes=0-1,5-9", 200, b"0123456789"),
        ("items=0-5", 200, b"0123456789"),
        ("bytes=" + "9" * 150 + "-", 416, None),
        ("bytes=-2", 206, b"89"),
        ("bytes=4-", 206, b"456789"),
        ("bytes=10-", 416, None),
        ("bytes=4-2", 416, None),
    ],
)
async def test_ranges(client, movie, span, status, data):
    res = await client.get(
        movie + "?download=1", headers={"Range": span} if span else {}
    )
    assert res.status == status
    if data:
        assert await res.read() == data and res.content_length == len(data)
        assert (
            res.headers["Accept-Ranges"] == "bytes" and res.content_type == "video/mp4"
        )
        assert res.headers["Content-Disposition"].startswith("attachment")
    if status == 200:
        assert "Content-Range" not in res.headers
    else:
        assert res.headers["Content-Range"].endswith("/10")


async def test_thumbnail(client, movie):
    media.thumbs.clear()
    assert (await client.get(movie + "missing")).status == 404
    for _ in range(2):
        res = await client.get(movie.replace("/stream/", "/thumb/"))
        assert res.content_type == "image/jpeg" and await res.read() == _fixture_thumbnail()
    assert media.tg_gate.execute.await_count == 1


async def test_media_bound_and_cancel(movie, monkeypatch):
    ready = asyncio.Event()

    async def blocked(*args, **kwargs):
        if media.slots.locked():
            ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(media.tg_gate, "execute", blocked)
    req = NS(match_info={"history_id": movie.split("/")[-1], "kind": "stream"})
    tasks = [asyncio.create_task(media.telegram(req)) for _ in range(4)]
    await asyncio.wait_for(ready.wait(), 1)
    assert media.slots.locked()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert media.slots._value == 2


async def test_frames(client, monkeypatch):
    encoder = NS(
        _input_file="input", _progress_state=NS(get_processed_seconds=lambda: 12)
    )
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [encoder])
    monkeypatch.setattr(media, "frame", AsyncMock(return_value=b"frame"))
    monkeypatch.setattr(media, "last_pair", ("input", "output", 90, 1))
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "preview_cache", None)
    for _ in range(2):
        assert await (await client.get("/api/encode/preview")).read() == b"frame"
    media.frame.assert_awaited_once_with("input", 12)
    pair = await (await client.get("/api/encode/compare")).json()
    assert set(pair) == {"before", "after"}
    media.frame.assert_awaited_with("output", 45)


@pytest.mark.parametrize("exc", [TimeoutError, asyncio.CancelledError])
async def test_frame_cleanup(monkeypatch, exc):
    stream = NS(readexactly=AsyncMock(side_effect=exc), read=AsyncMock(return_value=b""))
    proc = NS(stdout=stream, kill=Mock(), wait=AsyncMock())
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(web.HTTPGatewayTimeout if exc == TimeoutError else exc):
        await media.frame(__file__, 7)
    argv = spawn.await_args.args
    assert argv.index("-ss") < argv.index("-i")
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


async def test_configure(client, queued):
    body = dict(
        queued,
        rename="new.mkv",
        target_size="150MB",
        ladder="720p,480p",
        spoiler=False,
        audio_map=[1],
        sub_map=[4],
    )
    res = await dashboard_post(client, "/api/queue/configure", json=body)
    assert res.status == 200
    meta = _bot.queue_meta[JOB]
    assert _bot.queue[JOB][2][3] == "new.mkv" and meta["ladder"] == [720, 480]
    assert meta["target_size_bytes"] == 150 * 1024**2 and meta["spoiler"] is False
    assert (
        meta["map_args"]
        == _bot.job_map_overrides[JOB]
        == ["-map", "0:v:0", "-map", "0:1", "-map", "0:4"]
    )
    assert (await dashboard_post(client, "/api/queue/configure", json=body)).status == 409


@pytest.mark.parametrize("mode", ["soft", "hard", "off"])
async def test_configure_job_autosub_roundtrip(client, queued, mode):
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {"auto_sub_mode": mode})
    assert res.status == 200
    assert _bot.queue_meta[JOB]["auto_sub_mode"] == mode
    rows = (await (await client.get("/api/queue")).json())["items"]
    item = next(row for row in rows if row["id"] == queued["id"])
    assert item["auto_sub_mode"] == mode
    # Saving other settings must preserve the explicit per-job override.
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {
        "revision": _bot.queue_version, "spoiler": False,
    })
    assert res.status == 200 and _bot.queue_meta[JOB]["auto_sub_mode"] == mode
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {
        "revision": _bot.queue_version, "auto_sub_mode": None,
    })
    assert res.status == 200
    assert "auto_sub_mode" not in _bot.queue_meta[JOB]


@pytest.mark.parametrize("mode", [True, 1, "", "unknown", [], {}])
async def test_configure_job_autosub_rejects_invalid_value(client, queued, mode):
    before = copy.deepcopy(_bot.queue_meta)
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {
        "auto_sub_mode": mode,
    })
    assert res.status == 400 and _bot.queue_meta == before
    api.save2db.assert_not_awaited()


@pytest.mark.parametrize("profile", ["low_ram", "ultra_low_ram"])
async def test_configure_job_autosub_low_ram_roundtrip(client, queued, profile):
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {"auto_sub_mode": "soft", "auto_sub_profile": profile})
    assert res.status == 200
    assert _bot.queue_meta[JOB]["auto_sub_profile"] == profile
    rows = (await (await client.get("/api/queue")).json())["items"]
    assert next(row for row in rows if row["id"] == queued["id"])["auto_sub_profile"] == profile
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {"revision": _bot.queue_version, "spoiler": False})
    assert res.status == 200 and _bot.queue_meta[JOB]["auto_sub_profile"] == profile
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {"revision": _bot.queue_version, "auto_sub_profile": None})
    assert res.status == 200
    assert "auto_sub_profile" not in _bot.queue_meta[JOB]
    assert _bot.queue_meta[JOB]["auto_sub_mode"] == "soft"


@pytest.mark.parametrize("profile", [True, 1, "", "unknown", [], {}])
async def test_configure_job_autosub_low_ram_rejects_invalid(client, queued, profile):
    before = copy.deepcopy(_bot.queue_meta)
    res = await dashboard_post(client, "/api/queue/configure", json=queued | {"auto_sub_profile": profile})
    assert res.status == 400 and _bot.queue_meta == before
    api.save2db.assert_not_awaited()


@pytest.mark.parametrize(
    "updates,status",
    [
        ({"preset": "no-such-preset"}, 400),
        ({"rename": "../x"}, 400),
        ({"spoiler": 1}, 400),
        ({"audio_map": ["1"]}, 400),
        ({"target_size": "-2"}, 400),
        ({"ladder": "720p"}, 400),
        ({"id": api.identity((1, 1))}, 409),
    ],
)
async def test_invalid_config(client, queued, updates, status):
    assert (
        await dashboard_post(client, "/api/queue/configure", json=queued | updates)
    ).status == status
    api.save2db.assert_not_awaited()


@pytest.mark.parametrize("operation", ["config", "subtitle", "torrent"])
@pytest.mark.parametrize("failure", [False, RuntimeError(), asyncio.CancelledError()])
async def test_queue_rollback(monkeypatch, tmp_path, queued, operation, failure):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(intake, "torrent_backend", lambda: "aria2")
    api.save2db.return_value = False
    api.save2db.side_effect = failure or None
    old = copy.deepcopy((_bot.queue, _bot.queue_meta, _bot.job_map_overrides))
    with pytest.raises(
        asyncio.CancelledError
        if isinstance(failure, asyncio.CancelledError)
        else web.HTTPServiceUnavailable
    ):
        if operation == "config":
            await api.configure(dict(queued, rename="foo", audio_map=[1]))
        elif operation == "subtitle":
            await intake.attach_subtitle(
                {"job_id": queued["id"]}, ".ass", b"[Script Info]"
            )
        else:
            await intake.enqueue_torrent("clip.torrent", b"d4:infod4:name4:clipee")
    assert old == (_bot.queue, _bot.queue_meta, _bot.job_map_overrides)
    assert not list(tmp_path.rglob("*.ass"))


@pytest.mark.parametrize(
    "filename,payload,status",
    [
        ("test.srt", b"1\n00:00:00,000 --> 00:00:01,000\nHi", 200),
        ("file.ass", b"[Script Info]", 200),
        ("clip.torrent", b"d4:infod4:name4:clipee", 200),
        ("x.torrent", b"fake", 400),
        ("x.srt", b"plain text", 400),
        ("x.ass", b"plain text", 400),
        ("x.srt", b"a\0b", 400),
        ("x.vtt", b"\xff", 400),
        ("x.ssa", b"a" * (5242881), 413),
        ("x.bin", b"text", 415),
    ],
)
async def test_upload(queued, client, tmp_path, monkeypatch, filename, payload, status):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(intake, "torrent_backend", lambda: "aria2")
    body = FormData()
    body.add_field("job_id", queued["id"])
    body.add_field("file", BytesIO(payload), filename=filename)
    res = await dashboard_post(client, "/api/queue/upload_aux", data=body)
    assert res.status == status
    if status == 200 and filename.endswith(".torrent"):
        assert list(_bot.queue.values())[-1][2][-1][1].startswith("magnet:")
    elif status == 200:
        meta = _bot.queue_meta[JOB]
        assert (tmp_path / meta["web_subtitle"]).read_bytes() == payload
        cmd, _ = web_subs.inject(["ffmpeg", "-i", "source", "out.mkv"], meta)
        assert "1:s:0" in cmd
        monkeypatch.setattr(
            api, "save2db_queue_and_batches", AsyncMock(return_value=True)
        )
        await api.queue_action("remove", dict(queued, revision=_bot.queue_version))
        assert not (tmp_path / meta["web_subtitle"]).exists()


async def test_lru_eviction(client):
    state = client.app[auth.KEY]
    oldest, ttl = await state.create("", False, "localhost", "test")
    assert ttl == 28800
    for _ in range(32):
        await state.create("", False, "localhost", "test")
    assert len(state.live()) == 32
    assert not state.valid(auth.digest(oldest))


async def test_stream_disconnect(movie, monkeypatch):
    closed = asyncio.Event()

    async def chunks(*args, **kwargs):
        try:
            yield b"data"
        finally:
            closed.set()

    monkeypatch.setattr(media.pyro, "stream_media", chunks)
    req = NS(
        match_info={"kind": "stream", "history_id": movie.split("/")[-1]},
        headers={},
        query={},
        method="GET",
        transport=Mock(),
    )
    response = NS(
        prepare=AsyncMock(),
        write=AsyncMock(side_effect=ConnectionResetError),
        force_close=Mock(),
    )
    monkeypatch.setattr(web, "StreamResponse", Mock(return_value=response))
    await media.telegram(req)
    assert closed.is_set() and media.slots._value == 2
    response.force_close.assert_called_once()


async def test_stream_slow_browser_releases_media_slot(movie, monkeypatch):
    closed = asyncio.Event()
    write_cancelled = asyncio.Event()

    async def chunks(*args, **kwargs):
        try:
            yield b"data"
        finally:
            closed.set()

    async def slow_write(part):
        assert part == b"data"
        try:
            await asyncio.Event().wait()
        finally:
            write_cancelled.set()

    monkeypatch.setattr(media, "STREAM_TIMEOUT", 0.05)
    monkeypatch.setattr(media.pyro, "stream_media", chunks)
    req = NS(
        match_info={"kind": "stream", "history_id": movie.split("/")[-1]},
        headers={}, query={}, method="GET", transport=Mock(),
    )
    response = NS(prepare=AsyncMock(), write=AsyncMock(side_effect=slow_write), force_close=Mock())
    monkeypatch.setattr(web, "StreamResponse", Mock(return_value=response))
    # The dashboard must end its own stalled write, not depend on a caller
    # cancelling the request; both media slot and iterator are released.
    assert await asyncio.wait_for(media.telegram(req), 0.5) is response
    assert write_cancelled.is_set() and closed.is_set() and media.slots._value == 2
    response.force_close.assert_called_once()
    req.transport.close.assert_called_once()


async def test_configure_reset(client, queued, monkeypatch):
    monkeypatch.setattr(api, "load_presets", lambda: {"fast": {}})
    path = "/api/queue/configure"
    res = await dashboard_post(client,
        path, json=dict(queued, preset="Fast", audio_map=[1], spoiler=True)
    )
    assert res.status == 200 and _bot.queue_meta[JOB]["preset"] == "fast"
    res = await dashboard_post(client,
        path,
        json=dict(
            queued, revision=_bot.queue_version, preset="", audio_map=None, spoiler=None
        ),
    )
    assert res.status == 200 and JOB not in _bot.job_map_overrides
    assert not {"preset", "spoiler", "map_args"}.intersection(_bot.queue_meta[JOB])


async def test_no_backend(monkeypatch):
    monkeypatch.setattr(intake.bot_utils, "get_aria2", lambda: None)
    monkeypatch.setattr(
        "bot.workers.downloaders.dl_helpers.get_qbclient",
        Mock(side_effect=RuntimeError),
    )
    with pytest.raises(api.APIError) as exc:
        await intake.enqueue_torrent("clip.torrent", b"d4:infod4:name4:clipee")
    assert exc.value.status == 503


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["softsub", "hardsub"])
async def test_real_subtitles_and_frame(queued, tmp_path, monkeypatch, mode):
    monkeypatch.chdir(tmp_path)
    await intake.attach_subtitle(
        {"job_id": queued["id"], "mode": mode},
        ".srt",
        b"1\n00:00:00,000 --> 00:00:01,000\nExample\n",
    )
    args = [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=320x240:d=1",
        "-c:v",
        "libx264",
        "out.mkv",
    ]
    cmd, _ = await asyncio.to_thread(web_subs.inject, args, _bot.queue_meta[JOB])
    proc = await asyncio.create_subprocess_exec(*cmd)
    assert await proc.wait() == 0
    assert (await media.frame("out.mkv", 0.5)).startswith(b"\xff\xd8")
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type",
        "out.mkv",
        stdout=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    assert (b"subtitle" in out) == (mode == "softsub")


def test_credential_redaction():
    from bot.utils.log_utils import scrub_log_secrets

    text = scrub_log_secrets(
        "Dashboard code  12345678 /login?code=xyz_ab-C enc_session=secretSID"
    )
    assert not any(s in text for s in ("12345678", "xyz_ab-C", "secretSID"))


async def test_saved_comparison(client, monkeypatch):
    from PIL import Image

    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    assert (await client.get("/api/encode/compare?saved=1")).status == 404
    images = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
    await media.save_midpoint("source", "out", 100, images)
    media.remember_pair(NS(dl="source", out="out", input_duration=100))
    result = await (await client.get("/api/encode/compare")).json()
    assert result["before"].startswith("data:image/jpeg;base64,")
    assert result["before"] != result["after"]
    assert result == await (await client.get("/api/encode/compare?saved=1")).json()


async def test_empty_range(client, movie):
    media.tg_gate.execute.return_value.video.file_size = 0
    res = await client.get(movie, headers={"Range": "bytes=0-0"})
    assert res.status == 416 and res.headers["Content-Range"] == "bytes */0"


async def test_frame_output_cap(monkeypatch):
    stream = asyncio.StreamReader()
    stream.feed_data(b"x" * 262145)
    proc = NS(stdout=stream, kill=Mock(), wait=AsyncMock(), returncode=None)
    proc.kill.side_effect = stream.feed_eof
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    with pytest.raises(web.HTTPNotFound):
        await asyncio.wait_for(media.frame(__file__, 0), 1)
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


def test_softsub_trailing_overwrite():
    args = ["ffmpeg", "-i", "input", "-map", "0:v", "out.mp4", "-y"]
    meta = {"web_subtitle": "temp/web_subs/" + "a" * 32 + ".srt", "subtitle_mode": "softsub"}
    cmd, _ = web_subs.inject(args, meta)
    assert cmd[-6:] == ["-map", "1:s:0", "-c:s", "mov_text", "out.mp4", "-y"]


async def test_poll_budget(client):
    path = "/login/poll"
    challenge = {"challenge_id": "expired"}
    for _ in range(60):
        assert (await dashboard_post(client, path, json=challenge)).status == 410
    assert (await dashboard_post(client, path, json=challenge)).status == 429


async def test_single_use_concurrent_login(client):
    _, _, code, magic = client.app[auth.KEY].issue()
    results = await asyncio.gather(
        dashboard_post(client, "/login/otp", json={"code": code}, headers={}),
        dashboard_post(client, "/login", json={"code": magic}, headers={}),
    )
    assert sorted(res.status for res in results) == [200, 401]
    assert (await dashboard_post(client, "/login/poll", headers=NULL)).status == 403
    assert (await dashboard_post(client, "/logout", headers=NULL)).status == 403
    assert (await client.get("/api/queue", headers=NULL)).status == 403


async def test_stalled_thumbnail_releases_slot(client, movie, monkeypatch):
    closed = asyncio.Event()

    async def stalled(*args, **kwargs):
        try:
            await asyncio.Event().wait()
            yield b""
        finally:
            closed.set()

    media.thumbs.clear()
    monkeypatch.setattr(media, "STREAM_TIMEOUT", 0.02, raising=False)
    monkeypatch.setattr(media.pyro, "stream_media", stalled)
    async with asyncio.timeout(1):
        result = await client.get(movie.replace("/stream/", "/thumb/"))
    assert result.status == 504 and closed.is_set() and media.slots._value == 2


@pytest.mark.parametrize("scope", ["session", "all"])
async def test_revoke_stalled_media(movie, monkeypatch, scope):
    closed = asyncio.Event()

    async def stalled(*args, **kwargs):
        try:
            yield b"0123"
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(media.pyro, "stream_media", stalled)
    async with TestClient(TestServer(server.create_app(TOKEN))) as c:
        res = await dashboard_post(c, "/login", json={"token": TOKEN})
        sid = res.cookies[server.COOKIE].value
        c.session.cookie_jar.update_cookies({server.COOKIE: sid})
        response = await c.get(movie)
        assert await response.content.readexactly(4) == b"0123"
        data = {"session_id": auth.digest(sid)[:16]} if scope == "session" else {"all": True}
        result = await dashboard_post(c, "/api/auth/revoke", json=data, headers=HEAD)
        assert result.status == 200
        try:
            await asyncio.wait_for(closed.wait(), 1)
            assert not c.app[auth.KEY].sessions
        finally:
            response.close()


async def test_expired_session_pruned_on_restart():
    async with TestClient(TestServer(server.create_app())) as c:
        await c.app[auth.KEY].commit({"expired": {"expires_at": 1}})
    async with TestClient(TestServer(server.create_app())) as c:
        state = c.app[auth.KEY]
        assert not state.sessions
        assert not await asyncio.to_thread(state.db.read, "web_sessions")


@pytest.mark.parametrize("oversize", [True, False])
async def test_gzip_restore_rejection(client, oversize):
    import gzip

    content = gzip.compress(b" " * ((8 << 20) + 1)) if oversize else b"broken"
    body = FormData()
    body.add_field("file", content, filename="backup.json.gz")
    body.add_field("dry_run", "true")
    res = await dashboard_post(client, "/api/backup/restore", data=body)
    assert res.status == (413 if oversize else 400)
    assert not _bot.queue


async def test_preview_headers_advance_and_fresh_throttle(client, monkeypatch):
    clock = {"now": 100.0}
    pos = {"sec": 12.4}
    monkeypatch.setattr(media.time, "monotonic", lambda: clock["now"])
    encoder = NS(
        _input_file="input",
        _progress_state=NS(get_processed_seconds=lambda: pos["sec"]),
    )
    active = [encoder]
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: active)
    monkeypatch.setattr(
        media,
        "frame",
        AsyncMock(side_effect=lambda path, sec: f"jpeg-{sec}-{clock['now']}".encode()),
    )
    monkeypatch.setattr(media, "preview_cache", None)

    expected_cc = "no-store, no-cache, must-revalidate, max-age=0"

    # Initial extraction rounds processed seconds and emits no-cache headers
    r1 = await client.get("/api/encode/preview")
    assert r1.status == 200
    assert r1.content_type == "image/jpeg"
    assert r1.headers["Cache-Control"] == expected_cc
    assert r1.headers["Pragma"] == "no-cache"
    assert r1.headers["X-Frame-Seconds"] == "12"
    b1 = await r1.read()
    assert media.frame.await_count == 1
    media.frame.assert_awaited_with("input", 12)

    # Same processed_seconds within 2.0s TTL serves cached frame
    clock["now"] = 100.5
    r2 = await client.get("/api/encode/preview")
    assert await r2.read() == b1
    assert r2.headers["X-Frame-Seconds"] == "12"
    assert r2.headers["Cache-Control"] == expected_cc
    assert media.frame.await_count == 1

    # Advancing processed_seconds invalidates cache immediately even within 2.0s TTL
    pos["sec"] = 25.0
    clock["now"] = 100.8
    r3 = await client.get("/api/encode/preview")
    b3 = await r3.read()
    assert b3 != b1
    assert r3.headers["X-Frame-Seconds"] == "25"
    assert media.frame.await_count == 2
    media.frame.assert_awaited_with("input", 25)

    # ?fresh=1 within < 1.0s of last extraction is throttled and reports cached position
    pos["sec"] = 26.0
    clock["now"] = 101.4
    r4 = await client.get("/api/encode/preview?fresh=1")
    assert await r4.read() == b3
    assert r4.headers["X-Frame-Seconds"] == "25"
    assert media.frame.await_count == 2

    # ?fresh=1 after >= 1.0s bypasses 2.0s TTL and refreshes frame
    pos["sec"] = 25.0
    clock["now"] = 101.9
    r5 = await client.get("/api/encode/preview?fresh=1")
    b5 = await r5.read()
    assert b5 != b3
    assert r5.headers["X-Frame-Seconds"] == "25"
    assert media.frame.await_count == 3

    # After 2.0s TTL expires, non-fresh request re-extracts even at same position
    clock["now"] = 104.0
    r6 = await client.get("/api/encode/preview")
    assert await r6.read() != b5
    assert media.frame.await_count == 4

    # When encode stops, cache is cleared and 404 is returned
    active.clear()
    r7 = await client.get("/api/encode/preview")
    assert r7.status == 404
    assert media.preview_cache is None


async def test_overview_live_telemetry_and_saved_comparison_flag(client, monkeypatch):
    state = NS(
        get_processed_seconds=lambda: 12.6,
        fps=24.0,
        speed_str="1.5x",
        total_size=4 << 20,
        bitrate="500k",
    )
    enc = NS(
        _progress_state=state,
        _total_duration=100.0,
        _input_bytes=20 << 20,
        _output_file="secret-movie.mkv",
        _compute_eta_seconds=lambda *_: 58,
        _get_active_elapsed_seconds=lambda: 9,
        _is_paused=False,
    )
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    monkeypatch.setattr(media, "comparison", None)
    ov1 = await (await client.get("/api/overview")).json()
    assert ov1["has_saved_comparison"] is False
    assert ov1["active_job"]["processed_seconds"] == 12.6
    assert ov1["active_job"]["duration_seconds"] == 100.0
    assert "filename" not in ov1["active_job"]
    assert "secret-movie" not in repr(ov1)

    monkeypatch.setattr(media, "comparison", (("a", "b", 10.0, "report"), {"before": "x", "after": "y"}))
    ov2 = await (await client.get("/api/overview")).json()
    assert ov2["has_saved_comparison"] is True


def test_live_preview_frontend_contract():
    from pathlib import Path

    from tests.dashboard_source import read_dashboard_js

    web_root = Path(server.__file__).parent
    app_js = read_dashboard_js(web_root)
    app_css = (web_root / "app.css").read_text(encoding="utf-8")

    # Dedicated "live" view, icon, and nav wiring
    assert '{ id: "live", label: "Live Preview"' in app_js
    assert "live: renderLive" in app_js
    assert "live: " in app_js and '"live"' in app_js.split("STROKE_ICONS", 1)[1].split(";", 1)[0]
    assert 'if (S.view === "live") return "/api/overview";' in app_js

    # Old inline preview removed from Overview liveCard(); Open Live Preview button added
    overview_js = (web_root / "js" / "views" / "overview.js").read_text(encoding="utf-8")
    live_card_src = overview_js.split("function liveCard(", 1)[1].split("function renderOverview(", 1)[0]
    assert "addFrame" not in live_card_src
    assert "live-frame" not in live_card_src
    assert "Open Live Preview" in live_card_src
    assert 'go("live")' in live_card_src
    assert "autoPreview = false" not in app_js
    assert "function addFrame(" not in app_js

    # Flicker-free double-buffered live preview mechanics
    for needle in (
        'enc_live_interval_ms',
        'liveIntervalMs: 5000',
        'cache: "no-store"',
        'credentials: "same-origin"',
        '&fresh=1',
        'X-Frame-Seconds',
        'URL.revokeObjectURL',
        'AbortController',
        'loader.decode()',
        'No active encode running',
        'Last saved comparison',
        'Retrying…',
    ):
        assert needle in app_js, f"Missing {needle!r} in bot/web/app.js"

    # Strict CSP: zero forbidden DOM sinks
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in app_js, f"Forbidden DOM sink {sink!r} found in bot/web/app.js"

    # CSP allows blob: object URLs for double-buffered frame swaps
    assert "img-src 'self' data: blob:;" in server.SECURITY_HEADERS["Content-Security-Policy"]

    # Mobile bottom nav accommodates all 6 primary slots including Live Preview
    assert "repeat(6,minmax(0,1fr))" in app_css

    # Timer-starvation regression: steady-state SSE/poll updates must preserve pending LIVE.timer
    sched_src = app_js.split("const scheduleLiveTimer =", 1)[1].split("async function fetchLiveFrame", 1)[0]
    assert "(reset = false)" in sched_src
    assert "if (reset) clearLiveTimer();" in sched_src
    assert "if (LIVE.timer) return;" in sched_src
    update_live_src = app_js.split("function updateLive(ov)", 1)[1].split("function renderLive(", 1)[0]
    steady_branch = update_live_src.split("} else {", 3)[-1]
    assert "scheduleLiveTimer(false);" in steady_branch
    assert "scheduleLiveTimer(true)" not in steady_branch
    assert "clearLiveTimer()" not in steady_branch
    assert "scheduleLiveTimer(true);" in app_js.split("async function fetchLiveFrame", 1)[1].split("function teardownLive", 1)[0]
    # Interval changes delegate to a single handler; steady snapshots still
    # must not restart the timer. Manual interval changes intentionally do.
    interval_src = app_js.split("const setLiveInterval =", 1)[1].split("function mountLive()", 1)[0]
    assert "scheduleLiveTimer(true);" in interval_src
    mount_src = app_js.split("function mountLive()", 1)[1].split("function updateLive", 1)[0]
    assert "setLiveInterval(Number(intervalSel.value))" in mount_src


def test_compare_frames_mobile_contract():
    from pathlib import Path

    web_root = Path(server.__file__).parent
    app_js = (web_root / "js" / "views" / "studio_compare.js").read_text(encoding="utf-8")
    app_css = (web_root / "app.css").read_text(encoding="utf-8")

    compare_src = app_js.split("async function compareFrames(", 1)[1].split("const clearLiveTimer =", 1)[0]
    for needle in (
        "split-modes",
        "split-divider",
        "split-handle",
        "split-badge-left",
        "split-badge-right",
        "split-range",
        "split-flip-btn",
        "split-stacked",
        "setPointerCapture",
        "releasePointerCapture",
        'addEventListener("pointerdown"',
        'addEventListener("pointermove"',
        'addEventListener("pointerup"',
        'addEventListener("pointercancel"',
        '"Slider"',
        '"Flip"',
        '"Stacked"',
        "Original",
        "Encoded",
    ):
        assert needle in compare_src, f"Missing {needle!r} in compareFrames()"

    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in compare_src, f"Forbidden DOM sink {sink!r} in compareFrames()"

    for css_needle in (
        "touch-action:none",
        "user-select:none",
        "object-fit:contain",
        ".split-divider",
        ".split-handle",
        ".split-badge",
        ".split-range::-webkit-slider-thumb",
        ".split-range::-moz-range-thumb",
        "width:26px;height:26px",
        "max-height:55dvh",
        "max-height:62vh",
        "width:min(96vw,880px)",
        "max-height:92dvh",
        "padding:12px 14px",
    ):
        assert css_needle in app_css, f"Missing {css_needle!r} in bot/web/app.css"


async def test_mkv_with_font_to_mp4_web_subs_and_video_intel(queued, tmp_path, monkeypatch):
    import json
    import shutil

    from bot.utils import video_intel

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not available")

    monkeypatch.chdir(tmp_path)
    font_file = tmp_path / "dummy.ttf"
    font_file.write_bytes(b"\x00\x01\x00\x00" + b"FONT" * 64)
    src_mkv = tmp_path / "with_font.mkv"

    # Build a real MKV containing video, audio, and an attached .ttf font stream
    mk = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", "1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-metadata:s:a:0", "language=eng",
        "-attach", str(font_file),
        "-metadata:s:t", "mimetype=application/x-truetype-font",
        str(src_mkv),
    )
    assert await mk.wait() == 0

    await intake.attach_subtitle(
        {"job_id": queued["id"], "mode": "softsub"},
        ".srt",
        b"1\n00:00:00,000 --> 00:00:00,800\nHello MP4\n",
    )
    meta = _bot.queue_meta[JOB]

    # Part A: web_subs.inject with NO -map targeting MP4 excludes 0:t and 0:d
    out_mp4 = tmp_path / "out_websub.mp4"
    cmd_no_map, _ = await asyncio.to_thread(
        web_subs.inject,
        ["ffmpeg", "-v", "error", "-y", "-i", str(src_mkv), "-c:v", "libx264", "-c:a", "aac", str(out_mp4)],
        meta,
    )
    assert cmd_no_map[cmd_no_map.index("-map") : cmd_no_map.index("-map") + 6] == [
        "-map", "0", "-map", "-0:t?", "-map", "-0:d?"
    ]
    p_a = await asyncio.create_subprocess_exec(*cmd_no_map)
    assert await p_a.wait() == 0

    # Probe resulting MP4: video + audio + mov_text subtitle, NO attachment/data
    pr = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out_mp4),
        stdout=asyncio.subprocess.PIPE,
    )
    pr_out, _ = await pr.communicate()
    assert pr.returncode == 0
    streams = json.loads(pr_out.decode())["streams"]
    ctypes = {s["codec_type"] for s in streams}
    assert {"video", "audio", "subtitle"}.issubset(ctypes)
    assert "attachment" not in ctypes and "data" not in ctypes
    assert any(s["codec_type"] == "subtitle" and s["codec_name"] == "mov_text" for s in streams)

    # Part B: web_subs.inject with explicit -map 0 targeting MP4 excludes 0:t and 0:d
    out_map0 = tmp_path / "out_map0.mp4"
    cmd_map0, _ = await asyncio.to_thread(
        web_subs.inject,
        ["ffmpeg", "-v", "error", "-y", "-i", str(src_mkv), "-map", "0", "-c:v", "libx264", "-c:a", "aac", str(out_map0)],
        meta,
    )
    assert "-0:t?" in cmd_map0 and "-0:d?" in cmd_map0
    p_b = await asyncio.create_subprocess_exec(*cmd_map0)
    assert await p_b.wait() == 0

    # Part C: MKV output does not strip attachments
    cmd_mkv, _ = await asyncio.to_thread(
        web_subs.inject,
        ["ffmpeg", "-i", str(src_mkv), str(tmp_path / "out.mkv")],
        meta,
    )
    assert "-0:t?" not in cmd_mkv and "-0:d?" not in cmd_mkv

    # Part D: video_intel.tracks with spec == "0" and ext in MP4 excludes 0:t and 0:d
    out_intel = tmp_path / "out_intel.mp4"
    profile = {
        "audio_streams": [{"index": 1, "codec_name": "aac", "tags": {"language": "eng"}}],
        "subtitle_streams": [],
    }
    intel_args = video_intel.tracks(
        ["ffmpeg", "-v", "error", "-y", "-i", str(src_mkv), "-map", "0", "-c:v", "libx264", "-c:a", "aac"],
        profile,
        {"audio_lang_filter": "eng", "subtitle_hygiene": True, "subtitle_lang_filter": ""},
        ".mp4",
    )
    assert "-0:t?" in intel_args and "-0:d?" in intel_args
    p_d = await asyncio.create_subprocess_exec(*intel_args, str(out_intel))
    assert await p_d.wait() == 0
    pr_d = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(out_intel),
        stdout=asyncio.subprocess.PIPE,
    )
    pr_d_out, _ = await pr_d.communicate()
    d_types = {s["codec_type"] for s in json.loads(pr_d_out.decode())["streams"]}
    assert {"video", "audio"}.issubset(d_types)
    assert "attachment" not in d_types and "data" not in d_types


@pytest.mark.parametrize("preserve_stat", [False, True])
async def test_compare_cache_invalidates_on_file_replace_and_preserves_saved(
    client, tmp_path, monkeypatch, preserve_stat
):
    from PIL import Image

    src = tmp_path / "src.mp4"
    out = tmp_path / "out.mp4"
    src.write_bytes(b"source-v1")
    out.write_bytes(b"output-v1")

    expected_cc = "no-store, no-cache, must-revalidate, max-age=0"
    monkeypatch.setattr(media, "comparison", None)
    monkeypatch.setattr(media, "last_pair", None)
    monkeypatch.setattr(media, "upload_pipeline", NS(active_context=None))
    monkeypatch.setattr(media.job_control, "active", None)

    red = Image.new("RGB", (20, 20), "red")
    blue = Image.new("RGB", (20, 20), "blue")
    await media.save_midpoint(str(src), str(out), 10.0, [red, blue])
    media.remember_pair(NS(dl=str(src), out=str(out), input_duration=10.0))

    # Same file fingerprints -> hits saved report frames with no-cache headers
    calls = []

    async def fake_frame(path, sec):
        calls.append((path, sec))
        return f"frame:{path}:{len(calls)}".encode()

    async def fake_timed_frame(path, sec):
        return await fake_frame(path, sec), sec

    monkeypatch.setattr(media, "frame", fake_frame)
    monkeypatch.setattr(media, "timed_frame", fake_timed_frame)
    r1 = await client.get("/api/encode/compare")
    assert r1.status == 200
    assert r1.headers["Cache-Control"] == expected_cc
    assert r1.headers["Pragma"] == "no-cache"
    initial = await r1.json()
    assert calls == []

    # Replace files at exact same paths and duration -> must invalidate cache
    src.write_bytes(b"source-v2-different-size")
    out.write_bytes(b"output-v2-different-size")
    r2 = await client.get("/api/encode/compare")
    assert r2.status == 200
    assert r2.headers["Cache-Control"] == expected_cc
    second = await r2.json()
    assert second != initial
    assert len(calls) == 2

    # Same active job while output grows on disk -> must re-extract fresh frames
    job = NS(dl=str(src), out=str(out), input_duration=10.0)
    monkeypatch.setattr(media.job_control, "active", NS(stage="encode", job=job))
    r3 = await client.get("/api/encode/compare")
    assert r3.status == 200
    third = await r3.json()
    assert third == second  # unchanged file fingerprints -> cache hit
    assert len(calls) == 2

    if preserve_stat:
        prior = out.stat()
        old = out.read_bytes()
        out.write_bytes(b"X" + old[1:])
        os.utime(out, ns=(prior.st_atime_ns, prior.st_mtime_ns))
        new = out.stat()
        assert (prior.st_ino, prior.st_size, prior.st_mtime_ns) == (
            new.st_ino, new.st_size, new.st_mtime_ns,
        )
    else:
        out.write_bytes(b"output-v3-grown-further-on-disk")
    r4 = await client.get("/api/encode/compare")
    assert r4.status == 200
    fourth = await r4.json()
    assert fourth != third
    assert len(calls) == 4

    # Even after temp files are deleted, ?saved=1 still returns the last saved comparison
    src.unlink()
    out.unlink()
    r_saved = await client.get("/api/encode/compare?saved=1")
    assert r_saved.status == 200
    assert r_saved.headers["Cache-Control"] == expected_cc
    assert await r_saved.json() == initial


async def test_backup_export_warns_on_omitted_subtitles_and_preview(
    client, tmp_path, monkeypatch
):
    import gzip
    import json

    from bot.utils import backup_utils, db_utils, web_subs

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(backup_utils, "AUTORULES_FILE", str(tmp_path / "ar.json"))

    sub1 = f"{web_subs.ROOT}/{'1' * 32}.srt"
    sub2 = f"{web_subs.ROOT}/{'2' * 32}.srt"
    sub_big = f"{web_subs.ROOT}/{'3' * 32}.srt"
    sub_missing = f"{web_subs.ROOT}/{'4' * 32}.srt"

    web_subs.store(sub1, b"a" * (3 << 20))
    web_subs.store(sub2, b"b" * (3 << 20))
    web_subs.store(sub_big, b"c" * ((5 << 20) + 1))

    q = {
        (1, 1): ["ep1.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))],
        (1, 2): ["ep2.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))],
        (1, 3): ["ep3.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))],
        (1, 4): ["ep4.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))],
    }
    qm = {
        (1, 1): {"web_subtitle": sub1, "subtitle_mode": "softsub"},
        (1, 2): {"web_subtitle": sub2, "subtitle_mode": "softsub"},
        (1, 3): {"web_subtitle": sub_big, "subtitle_mode": "softsub"},
        (1, 4): {"web_subtitle": sub_missing, "subtitle_mode": "softsub"},
    }
    monkeypatch.setattr(_bot, "queue", q)
    monkeypatch.setattr(_bot, "queue_meta", qm)

    payload = await asyncio.to_thread(
        backup_utils.build_backup_payload,
        queue=q,
        queue_meta=qm,
        presets_path=str(tmp_path / "presets.json"),
        autorules_path=str(tmp_path / "ar.json"),
        settings_dict={},
    )
    assert sub1 in payload["web_subtitles"]
    assert sub2 not in payload["web_subtitles"]
    assert sub_big not in payload["web_subtitles"]
    assert sub_missing not in payload["web_subtitles"]

    ew = payload["export_warnings"]
    assert len(ew) == 3
    assert any(sub2 in w and "aggregate 5 MiB limit exceeded" in w for w in ew)
    assert any(sub_big in w and "single-file 5 MiB limit exceeded" in w for w in ew)
    assert any(sub_missing in w and "file missing" in w for w in ew)

    # Caption surfaces export warnings (HTML-escaped)
    cap = backup_utils.format_backup_export_caption(payload)
    assert "Export warnings (3):" in cap

    # Validation accepts optional export_warnings and rejects malformed values
    ok, err, bundle = backup_utils.validate_backup_payload(payload)
    assert ok and err is None and bundle["export_warnings"] == ew
    bad = dict(payload, export_warnings="not-a-list")
    assert backup_utils.validate_backup_payload(bad)[0] is False

    # Backward compatibility: payload without export_warnings still validates
    legacy = {k: v for k, v in payload.items() if k != "export_warnings"}
    ok_legacy, _, bundle_legacy = backup_utils.validate_backup_payload(legacy)
    assert ok_legacy and bundle_legacy["export_warnings"] == []

    # Dry-run restore preview surfaces omitted/unembedded subtitle warnings
    monkeypatch.setattr(_bot, "queue", {})
    monkeypatch.setattr(_bot, "queue_meta", {})
    preview = await backup_utils.preview_portable_backup(bundle, mode="merge")
    assert "warnings" in preview
    assert any(sub2 in w for w in preview["warnings"])
    assert any(sub_missing in w and "not embedded" in w for w in preview["warnings"])

    # /api/backup/download returns X-Backup-Warnings header and embeds export_warnings
    monkeypatch.setattr(db_utils, "export_portable_backup", AsyncMock(return_value=payload))
    res = await client.get("/api/backup/download")
    assert res.status == 200
    assert res.headers.get("X-Backup-Warnings") == "3"
    dl_payload = json.loads(gzip.decompress(await res.read()).decode("utf-8"))
    assert dl_payload["export_warnings"] == ew


async def test_stream_stops_on_session_expiry(movie, monkeypatch):
    import aiohttp

    sent = []
    async def stream(*args, **kwargs):
        yield b"0123"
        monkeypatch.setattr(auth.Auth, "valid", lambda *_: False)
        sent.append(1)
        yield b"4567"
        sent.append(2)
        yield b"89"

    monkeypatch.setattr(media.pyro, "stream_media", stream)
    async with TestClient(TestServer(server.create_app(TOKEN))) as c:
        assert (await dashboard_post(c, "/login", json={"token": TOKEN})).status == 200
        response = await c.get(movie)
        with pytest.raises(aiohttp.ClientPayloadError):
            await response.read()
        assert sent == [1]


async def test_history_media_ignores_malformed_legacy_rows(client, movie):
    """A malformed old row must not hide an unrelated valid history video."""
    _bot.encode_history["records"][:0] = [None, "legacy row", 42]
    media.thumbs.clear()
    response = await client.get(movie, headers={"Range": "bytes=3-8"})
    assert response.status == 206
    assert await response.read() == b"345678"
    thumb = await client.get(movie.replace("/stream/", "/thumb/"))
    assert thumb.status == 200
    assert await thumb.read() == _fixture_thumbnail()


async def test_history_media_missing_records_is_not_found(client, monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"records": None})
    assert (await client.get("/api/media/stream/" + "0" * 24)).status == 404
