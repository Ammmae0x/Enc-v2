"""Authenticated aiohttp routes and short-lived browser sessions."""

import hmac
import secrets
import time
from collections import OrderedDict
from pathlib import Path

from aiohttp import web

from . import api

ROOT = Path(__file__).parent
COOKIE = "enc_session"
PUBLIC_PATHS = frozenset({"/healthz", "/login", "/login.css", "/login.js"})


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
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            }
        )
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

    async def clear(app):
        sessions.clear()
        attempts.clear()

    app = web.Application(middlewares=[security], client_max_size=32768)
    app.on_cleanup.append(clear)
    app.router.add_get("/healthz", health)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/api/backup/download", backup_download)
    for url, filename, mime in [
        ("/", "index.html", "text/html"),
        ("/login", "login.html", "text/html"),
        ("/login.css", "login.css", "text/css"),
        ("/login.js", "login.js", "application/javascript"),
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
        "history",
        "presets",
        "autorules",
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
        "presets/activate",
        "presets/save",
        "presets/delete",
        "autorules/add",
        "autorules/delete",
        "quarantine/replay",
        "quarantine/clear",
        "quarantine/replay_all",
        "quarantine/clear_all",
        "ops/clear_errors",
        "ops/cleanup",
        "settings",
        "settings/profile",
    ):
        app.router.add_post("/api/" + path, mutation)
    return app
