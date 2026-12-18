"""Authenticated aiohttp routes and short-lived browser sessions."""

import asyncio
import hmac
import json
import secrets
import time
from collections import OrderedDict
from pathlib import Path

from aiohttp import web

from . import api, ops

ROOT = Path(__file__).parent
COOKIE = "enc_session"
MAX_SSE_STREAMS = 4
SSE_INTERVAL_KEY = web.AppKey("sse_interval", float)
SSE_KEEPALIVE_KEY = web.AppKey("sse_keepalive", float)
MAX_SSE_STREAMS_KEY = web.AppKey("max_sse_streams", int)
PUBLIC_PATHS = frozenset(
    {
        "/healthz",
        "/login",
        "/login.css",
        "/login.js",
        "/manifest.webmanifest",
        "/icon.svg",
    }
)
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


async def json_body(request):
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType()
    try:
        data = await request.json()
    except (ValueError, UnicodeError, LookupError, RecursionError):
        raise web.HTTPBadRequest() from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest()
    return data


def _allowed_origins(request):
    hosts = set()
    for raw in (request.host, request.url.host):
        host = (raw or "").strip().lower()
        if host:
            hosts.add(host)
            if ":" in host and not host.startswith("[") and host.count(":") > 1:
                hosts.add(f"[{host}]")
    forwarded = (
        request.headers.get("X-Forwarded-Host", "").split(",", 1)[0].strip().lower()
    )
    if forwarded:
        hosts.add(forwarded)
        if forwarded.startswith("["):
            end = forwarded.find("]")
            if end != -1 and len(forwarded) > end + 1 and forwarded[end + 1] == ":":
                hosts.add(forwarded[: end + 1])
        elif forwarded.count(":") == 1:
            host_only = forwarded.split(":", 1)[0].strip()
            if host_only:
                hosts.add(host_only)
    return {f"{scheme}://{host}" for host in hosts for scheme in ("https", "http")}


def create_app(token):
    if not token:
        raise ValueError("Missing dashboard credential")
    secret = token.encode()
    sessions = OrderedDict()
    attempts = OrderedDict()
    active_streams: set[asyncio.Event] = set()
    shutdown_event = asyncio.Event()

    def matches(value):
        return isinstance(value, str) and hmac.compare_digest(value.encode(), secret)

    @web.middleware
    async def security(request, handler):
        try:
            auth = request.headers.get("Authorization", "")
            bearer = auth.startswith("Bearer ") and matches(auth[7:])
            sid = request.cookies.get(COOKIE, "")
            public = request.path in PUBLIC_PATHS
            if not public and not bearer and sessions.get(sid, 0) <= time.monotonic():
                if (
                    request.method == "GET"
                    and request.path == "/"
                    and "text/html" in request.headers.get("Accept", "").lower()
                ):
                    response = web.Response(status=302, headers={"Location": "/login"})
                else:
                    raise web.HTTPUnauthorized()
            else:
                if request.method == "POST" and not bearer:
                    origin = request.headers.get("Origin")
                    origin_lower = origin.strip().lower() if origin else ""
                    if (
                        origin_lower
                        and not (request.path == "/login" and origin_lower == "null")
                        and origin_lower not in _allowed_origins(request)
                    ):
                        raise web.HTTPForbidden()
                    # Custom headers require a successful CORS preflight from foreign origins.
                    if not public and request.headers.get("X-Enc-Dashboard") != "1":
                        raise web.HTTPForbidden()
                response = await handler(request)
        except api.APIError as exc:
            response = web.json_response({"error": exc.message}, status=exc.status)
        except web.HTTPException as exc:
            response = web.json_response({"error": exc.reason}, status=exc.status)
        except (ValueError, TypeError, KeyError, OverflowError):
            response = web.json_response({"error": "Invalid request"}, status=400)
        except (RuntimeError, OSError):
            response = web.json_response({"error": "Operation unavailable"}, status=503)
        if not response.prepared:
            response.headers.update(SECURITY_HEADERS)
        return response

    async def health(request):
        return web.json_response({"status": "ok"})

    async def login(request):
        key = request.remote
        now = time.monotonic()
        since, count = attempts.get(key, (now, 0))
        if now - since >= 60:
            since, count = now, 0
        if count >= 5:
            raise web.HTTPTooManyRequests()
        attempts[key] = (since, count + 1)
        if len(attempts) > 1024:
            attempts.popitem(last=False)
        form = request.content_type == "application/x-www-form-urlencoded"
        body = await request.post() if form else await json_body(request)
        if not matches(body.get("token")):
            raise web.HTTPUnauthorized()
        attempts.pop(key, None)
        sid = secrets.token_urlsafe(32)
        sessions.pop(request.cookies.get(COOKIE), None)
        sessions[sid] = now + 28800
        if len(sessions) > 64:
            sessions.popitem(last=False)
        wants_json = "application/json" in request.headers.get("Accept", "").lower()
        response = (
            web.Response(status=303, headers={"Location": "/"})
            if (form and not wants_json)
            else web.json_response({"ok": True})
        )
        response.set_cookie(
            COOKIE,
            sid,
            httponly=True,
            samesite="Strict",
            max_age=28800,
            secure=request.secure
            or request.url.host not in ("localhost", "127.0.0.1", "::1"),
        )
        return response

    async def logout(request):
        sessions.pop(request.cookies.get(COOKIE), None)
        response = web.json_response({"ok": True})
        response.del_cookie(COOKIE)
        return response

    async def mutation(request):
        payload = await json_body(request)
        return web.json_response(await api.change(request.path, payload))

    async def read(request):
        return web.json_response(await api.snapshot(request.path, request.query))

    async def backup_download(request):
        data, filename = await api.build_gzip_backup()
        return web.Response(
            body=data,
            content_type="application/gzip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    async def stream(request):
        max_streams = int(request.app.get(MAX_SSE_STREAMS_KEY, MAX_SSE_STREAMS))
        if shutdown_event.is_set() or len(active_streams) >= max_streams:
            raise web.HTTPTooManyRequests()
        close_ev = asyncio.Event()
        active_streams.add(close_ev)
        interval = max(0.05, float(request.app.get(SSE_INTERVAL_KEY, 2.0)))
        keepalive = max(0.2, float(request.app.get(SSE_KEEPALIVE_KEY, 15.0)))
        headers = {
            **SECURITY_HEADERS,
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-store, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
        response = web.StreamResponse(status=200, headers=headers)
        try:
            await response.prepare(request)
            last_ov_key = ""
            last_log_seq = 0
            last_write = time.monotonic()

            def _ov_fingerprint(ov_data: dict) -> str:
                comparable = {k: v for k, v in ov_data.items() if k != "uptime_seconds"}
                return json.dumps(comparable, sort_keys=True, separators=(",", ":"))

            async def _send(event_name: str, payload) -> None:
                nonlocal last_write
                frame = f"event: {event_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
                await response.write(frame.encode("utf-8"))
                last_write = time.monotonic()

            ov = api.overview()
            last_ov_key = _ov_fingerprint(ov)
            await _send("overview", ov)
            init_logs, last_log_seq = ops.live_logs_since(0, limit=100)
            await _send("logs", {"entries": init_logs, "seq": last_log_seq, "reset": True})

            if request.query.get("once") == "1":
                return response

            while not shutdown_event.is_set() and not close_ev.is_set():
                if request.transport is None or request.transport.is_closing():
                    break
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
                    break
                except TimeoutError:
                    pass
                if (
                    shutdown_event.is_set()
                    or close_ev.is_set()
                    or request.transport is None
                    or request.transport.is_closing()
                ):
                    break
                ov = api.overview()
                ov_key = _ov_fingerprint(ov)
                wrote = False
                if ov_key != last_ov_key:
                    last_ov_key = ov_key
                    await _send("overview", ov)
                    wrote = True
                new_logs, next_seq = ops.live_logs_since(last_log_seq, limit=100)
                if new_logs:
                    last_log_seq = next_seq
                    await _send("logs", {"entries": new_logs, "seq": next_seq, "reset": False})
                    wrote = True
                if not wrote and time.monotonic() - last_write >= keepalive:
                    await response.write(b": keepalive\n\n")
                    last_write = time.monotonic()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
            pass
        finally:
            active_streams.discard(close_ev)
            if response.prepared:
                try:
                    await response.write_eof()
                except Exception:  # noqa: BLE001, S110
                    pass
        return response

    async def on_shutdown(app):
        shutdown_event.set()
        for ev in list(active_streams):
            ev.set()

    async def clear(app):
        shutdown_event.set()
        for ev in list(active_streams):
            ev.set()
        active_streams.clear()
        sessions.clear()
        attempts.clear()

    app = web.Application(middlewares=[security], client_max_size=32768)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(clear)
    app.router.add_get("/healthz", health)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/api/backup/download", backup_download)
    app.router.add_get("/api/stream", stream)
    for url, filename, mime in [
        ("/", "index.html", "text/html"),
        ("/login", "login.html", "text/html"),
        ("/login.css", "login.css", "text/css"),
        ("/login.js", "login.js", "application/javascript"),
        ("/manifest.webmanifest", "manifest.webmanifest", "application/manifest+json"),
        ("/icon.svg", "icon.svg", "image/svg+xml"),
        ("/app.js", "app.js", "application/javascript"),
        ("/app.css", "app.css", "text/css"),
    ]:
        body = (ROOT / filename).read_bytes()

        async def asset(request, content=body, kind=mime):
            return web.Response(body=content, content_type=kind, charset="utf-8")

        app.router.add_get(url, asset)
    for name in (
        "overview",
        "queue",
        "queue/inspect",
        "history",
        "presets",
        "autorules",
        "rss",
        "quarantine",
        "ops",
        "settings",
    ):
        app.router.add_get("/api/" + name, read)
    for path in (
        "queue/pause",
        "queue/drain",
        "queue/resume",
        "queue/promote",
        "queue/move",
        "queue/preset",
        "queue/remove",
        "queue/clear_idle",
        "queue/enqueue",
        "presets/activate",
        "presets/save",
        "presets/delete",
        "autorules/add",
        "autorules/delete",
        "rss/add",
        "rss/delete",
        "rss/toggle",
        "rss/check",
        "quarantine/replay",
        "quarantine/clear",
        "quarantine/replay_all",
        "quarantine/clear_all",
        "ops/clear_errors",
        "ops/clear_logs",
        "ops/cleanup",
        "settings",
        "settings/profile",
    ):
        app.router.add_post("/api/" + path, mutation)
    return app
