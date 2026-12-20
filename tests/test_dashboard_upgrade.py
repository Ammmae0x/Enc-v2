"""Offline dashboard integration using local aiohttp and isolated SQLite."""

import asyncio
import copy
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

import bot.web as dashboard
from bot.config import _bot
from bot.utils import web_subs
from bot.web import api, auth, intake, media, server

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
        assert (await c.post("/login", json={"token": ""})).status == 401
        res = await c.post(
            "/login/otp", headers=NULL, json={"code": magic, "remember": True}
        )
        assert res.status == 200
        cookie = res.cookies[server.COOKIE]
        assert (
            cookie["httponly"]
            and cookie["samesite"] == "Strict"
            and int(cookie["max-age"]) == 2592000
        )
        assert (await c.post("/login", json={"code": magic})).status == 401
        stored = await asyncio.to_thread(state.db.read, "web_sessions")
        assert list(stored) == [auth.digest(cookie.value)] and cookie.value not in repr(
            stored
        )
    async with TestClient(TestServer(server.create_app())) as c:
        c.session.cookie_jar.update_cookies({server.COOKIE: cookie.value})
        path = "/api/auth/sessions"
        rows = (await (await c.get(path)).json())["sessions"]
        assert len(rows) == 1 and rows[0]["is_current"] and len(rows[0]["id"]) == 16
        res = await c.post(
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
    res = await client.post(path, headers=NULL)
    body = await res.json()
    assert set(body) == {"ok", "challenge_id"}
    assert (await client.post(path)).status == 429
    assert send.await_count == 1
    poll = "/login/poll?challenge_id=" + body["challenge_id"]
    assert (await client.get(poll)).status == 202
    assert (await client.get(poll + "bad")).status == 410
    key = next(iter(client.app[auth.KEY].pending))
    q = NS(
        from_user=NS(id=auth._primary_owner_id()),
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        data=f"web_{choice}_{key}",
    )
    await auth.approval(None, q)
    result = await client.get(poll)
    assert (server.COOKIE in result.cookies) == (choice == "yes")
    assert (await client.get(poll)).status == 410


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
    assert (await client.post("/logout", headers=NULL)).status == 403
    assert (await client.post("/login", json={"token": TOKEN})).status == 200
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


@pytest.fixture
def movie(monkeypatch):
    row = {"output_chat": -100, "output_msg": 12, "name": "clip.mp4"}
    monkeypatch.setattr(_bot, "encode_history", {"records": [row]})
    monkeypatch.setattr(media, "CHUNK", 4)
    monkeypatch.setattr(media, "slots", asyncio.BoundedSemaphore(2))
    video = NS(file_size=10, thumbs=[NS(file_size=3)])
    monkeypatch.setattr(
        media.tg_gate, "execute", AsyncMock(return_value=NS(video=video))
    )

    async def stream(msg, offset=0, limit=1):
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
        ("bytes=0-1,5-9", 416, None),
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
    if span:
        assert res.headers["Content-Range"].endswith("/10")


async def test_thumbnail(client, movie):
    media.thumbs.clear()
    assert (await client.get(movie + "missing")).status == 404
    for _ in range(2):
        res = await client.get(movie.replace("/stream/", "/thumb/"))
        assert res.content_type == "image/jpeg" and await res.read() == b"0123"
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
    res = await client.post("/api/queue/configure", json=body)
    assert res.status == 200
    meta = _bot.queue_meta[JOB]
    assert _bot.queue[JOB][2][3] == "new.mkv" and meta["ladder"] == [720, 480]
    assert meta["target_size_bytes"] == 150 * 1024**2 and meta["spoiler"] is False
    assert (
        meta["map_args"]
        == _bot.job_map_overrides[JOB]
        == ["-map", "0:v:0", "-map", "0:1", "-map", "0:4"]
    )
    assert (await client.post("/api/queue/configure", json=body)).status == 409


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
        await client.post("/api/queue/configure", json=queued | updates)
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
    res = await client.post("/api/queue/upload_aux", data=body)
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


async def test_configure_reset(client, queued, monkeypatch):
    monkeypatch.setattr(api, "load_presets", lambda: {"fast": {}})
    path = "/api/queue/configure"
    res = await client.post(
        path, json=dict(queued, preset="Fast", audio_map=[1], spoiler=True)
    )
    assert res.status == 200 and _bot.queue_meta[JOB]["preset"] == "fast"
    res = await client.post(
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
    path = "/login/poll?challenge_id=expired"
    for _ in range(60):
        assert (await client.get(path)).status == 410
    assert (await client.get(path)).status == 429


async def test_single_use_concurrent_login(client):
    _, _, code, magic = client.app[auth.KEY].issue()
    results = await asyncio.gather(
        client.post("/login/otp", json={"code": code}, headers=NULL),
        client.post("/login", json={"code": magic}, headers=NULL),
    )
    assert sorted(res.status for res in results) == [200, 401]
    assert (await client.get("/login/poll", headers=NULL)).status == 403
    assert (await client.post("/logout", headers=NULL)).status == 403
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
        res = await c.post("/login", json={"token": TOKEN})
        sid = res.cookies[server.COOKIE].value
        c.session.cookie_jar.update_cookies({server.COOKIE: sid})
        response = await c.get(movie)
        assert await response.content.readexactly(4) == b"0123"
        data = {"session_id": auth.digest(sid)[:16]} if scope == "session" else {"all": True}
        result = await c.post("/api/auth/revoke", json=data, headers=HEAD)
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
    res = await client.post("/api/backup/restore", data=body)
    assert res.status == (413 if oversize else 400)
    assert not _bot.queue
