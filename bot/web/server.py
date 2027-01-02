"""Authenticated aiohttp routes and short-lived browser sessions."""

import asyncio
import hmac
import ipaddress
import json
import os
import re
import time
from pathlib import Path

from aiohttp import web

from . import api, media, ops
from .auth import KEY, Auth, digest
from .security import ACTOR, ROLE, TARGET, Audit, Budgets, check_write, opaque

ROOT = Path(__file__).parent
COOKIE = "enc_session"
MAX_SSE_STREAMS = 4
SSE_INTERVAL_KEY = web.AppKey("sse_interval", float)
SSE_KEEPALIVE_KEY = web.AppKey("sse_keepalive", float)
MAX_SSE_STREAMS_KEY = web.AppKey("max_sse_streams", int)
RBAC_KEY = web.RequestKey("rbac_key", dict)
PUBLIC_PATHS = frozenset(
    {
        "/healthz",
        "/readyz",
        "/login",
        "/login/request_code",
        "/login/otp",
        "/login/poll",
        "/api/auth/telegram",
        "/login.css",
        "/login.js",
        "/manifest.webmanifest",
        "/icon.svg",
        "/icon-192.png",
        "/icon-512.png",
        "/sw.js",
    }
)
JS_MODULES = frozenset(
    {
        "api.js",
        "charts.js",
        "router.js",
        "store.js",
        "ui.js",
        "views/history.js",
        "views/ops.js",
        "views/operations_analytics.js",
        "views/overview.js",
        "views/queue_job.js",
        "views/queue_controls.js",
        "views/history_media.js",
        "views/studio_compare.js",
        "views/cockpit.js",
        "views/queue.js",
        "views/rss.js",
        "views/settings.js",
        "views/studio.js",
        "views/workflows.js",
    }
)
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; object-src 'none'; style-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}
TELEGRAM_WEBAPP_CSP = (
    "default-src 'self'; script-src 'self' https://telegram.org/js/telegram-web-app.js; "
    "object-src 'none'; style-src 'self'; img-src 'self' data: blob:; "
    "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org; "
    "base-uri 'none'; form-action 'self'"
)


def _security_headers() -> dict[str, str]:
    from .telegram_webapp import is_enabled as tg_webapp_enabled

    if tg_webapp_enabled():
        headers = dict(SECURITY_HEADERS, **{"Content-Security-Policy": TELEGRAM_WEBAPP_CSP})
        headers.pop("X-Frame-Options")
        return headers
    return SECURITY_HEADERS


class _OverviewSampler:
    """Share only concurrent SSE snapshots, never a completed stale snapshot."""

    def __init__(self):
        self._task: asyncio.Task | None = None

    def _finished(self, task):
        if self._task is task:
            self._task = None
        # A browser may disconnect before the shared worker finishes. Retrieve
        # any error even if all of the original waiters have been cancelled.
        if not task.cancelled():
            task.exception()

    @staticmethod
    def _sample_bundle() -> tuple[dict, str, bytes]:
        ov_data = api.stamped_overview()
        comparable = {k: v for k, v in ov_data.items() if k not in ("uptime_seconds", "sample_started")}
        fp = json.dumps(comparable, sort_keys=True, separators=(",", ":"))
        frame = f"event: overview\ndata: {json.dumps(ov_data, separators=(',', ':'))}\n\n".encode()
        return ov_data, fp, frame

    async def read_bundle(self) -> tuple[dict, str, bytes]:
        task = self._task
        if task is None or task.done():
            task = self._task = asyncio.create_task(asyncio.to_thread(self._sample_bundle))
            task.add_done_callback(self._finished)
        return await asyncio.shield(task)

    async def read(self):
        ov_data, _, _ = await self.read_bundle()
        return ov_data

    async def close(self):
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _reject_non_finite_json(token: str):
    raise ValueError(f"Non-finite JSON constant not allowed: {token!r}")


async def json_body(request):
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType()
    try:
        raw = await request.text()
        data = json.loads(raw, parse_constant=_reject_non_finite_json)
    except (ValueError, UnicodeError, LookupError, RecursionError):
        raise web.HTTPBadRequest() from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest()
    return data


_RAILWAY_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def _trusted_hop(ip):
    railway = os.environ.get("RAILWAY_PUBLIC_DOMAIN") or os.environ.get("RAILWAY_ENVIRONMENT")
    peer = getattr(ip, "ipv4_mapped", None) or ip
    if railway and (peer.is_loopback or any(peer in net for net in _RAILWAY_PRIVATE_NETWORKS)):
        return True
    for item in os.environ.get("TRUSTED_PROXIES", "").split(","):
        try:
            if ip in ipaddress.ip_network(item.strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def _trust_forwarded_headers(request) -> bool:
    try:
        return _trusted_hop(ipaddress.ip_address(request.remote or ""))
    except ValueError:
        return False


def _rate_limit_addr_key(address) -> str:
    addr = getattr(address, "ipv4_mapped", None) or address
    if addr.version == 6:
        net = ipaddress.ip_network(f"{addr}/64", strict=False)
        return str(net)
    return str(addr)


def _client_rate_limit_key(request) -> str:
    if _trust_forwarded_headers(request):
        headers = request.headers
        chain = ",".join(headers.getall("X-Forwarded-For", [])) if hasattr(headers, "getall") else headers.get("X-Forwarded-For", "")
        for hop in reversed(chain.split(",")):
            if "%" in hop:
                break
            try:
                address = ipaddress.ip_address(hop.strip())
            except ValueError:
                break
            if not _trusted_hop(address):
                return _rate_limit_addr_key(address)
    raw_remote = request.remote or "unknown"
    try:
        return _rate_limit_addr_key(ipaddress.ip_address(raw_remote))
    except ValueError:
        return raw_remote


def _railway_public_host() -> str:
    raw = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        raw = raw.split("://", 1)[1]
    return raw.split("/", 1)[0].strip().rstrip(".")


def _forwarded_proto(request) -> str:
    if not _trust_forwarded_headers(request):
        return ""
    proto = (
        request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    )
    return proto if proto in ("http", "https") else ""


def _is_secure_request(request) -> bool:
    xf_proto = _forwarded_proto(request)
    if xf_proto:
        return xf_proto == "https"
    if request.secure:
        return True
    host = (request.url.host or "").strip().lower().rstrip(".")
    req_host = (request.host or "").strip().lower()
    if req_host.startswith("["):
        end = req_host.find("]")
        req_host_only = req_host[: end + 1] if end != -1 else req_host
    else:
        req_host_only = req_host.split(":", 1)[0].rstrip(".")
    rw_host = _railway_public_host()
    if rw_host:
        rw_host_only = rw_host.split(":", 1)[0].rstrip(".")
        if host == rw_host_only or req_host == rw_host or req_host_only == rw_host_only:
            return True
    return bool(host.endswith(".railway.app"))


def _allowed_origins(request):
    host = request.host.lower()
    if _trust_forwarded_headers(request):
        host = (request.headers.get("X-Forwarded-Host", "").split(",")[0].strip().lower() or host)
    secure = _is_secure_request(request) or (not _forwarded_proto(request) and host.split(":")[0].endswith(".railway.app"))
    scheme = "https" if secure else "http"
    host = host.removesuffix(":443" if secure else ":80")
    return {f"{scheme}://{host}"}


def create_app(token=""):
    secret = (token or "").encode()
    state = Auth()
    budgets = Budgets()
    audit = Audit()

    def current(request):
        return digest(request.cookies.get(COOKIE, ""))

    active_streams: dict[asyncio.Event, str] = state.streams
    shutdown_event = asyncio.Event()
    overview_sampler = _OverviewSampler()

    def matches(value):
        return (
            bool(secret)
            and isinstance(value, str)
            and hmac.compare_digest(value.encode(), secret)
        )

    @web.middleware
    async def security(request, handler):
        try:
            write = request.method in ("POST", "PUT", "PATCH", "DELETE")
            if write:
                check_write(request.headers, _allowed_origins(request))
            elif request.headers.get("Origin", "").lower() == "null":
                raise web.HTTPForbidden()
            auth = request.headers.get("Authorization", "")
            has_bearer_hdr = auth.startswith("Bearer ")
            bearer = False
            key = _client_rate_limit_key(request)
            public = request.path in PUBLIC_PATHS
            if write and public:
                request[ACTOR], request[ROLE] = opaque(key), "anonymous"
            if has_bearer_hdr:
                if not public:
                    budgets.check("bearer", key, spend=False)
                raw_bearer = auth[7:]
                if matches(raw_bearer):
                    bearer = True
                    budgets.rows.pop(("bearer", key), None)
                elif not public:
                    from . import rbac as _rbac

                    if _rbac.is_enabled():
                        key_info = (
                            _rbac.verify_key(raw_bearer)
                            if _rbac.is_snapshot_ready()
                            else await asyncio.to_thread(_rbac.verify_key, raw_bearer)
                        )
                    else:
                        key_info = None
                    if key_info is not None:
                        perm = _rbac.required_permission(request.method, request.path)
                        if not write and not _rbac.role_allows(key_info["role"], perm):
                            raise web.HTTPForbidden()
                        bearer = True
                        request[RBAC_KEY] = key_info
                        budgets.rows.pop(("bearer", key), None)
                    else:
                        budgets.check("bearer", key)
                        raise web.HTTPUnauthorized()
            sid = current(request)
            if not public and not bearer and not await state.touch(sid):
                if (
                    request.method == "GET"
                    and request.path == "/"
                    and "text/html" in request.headers.get("Accept", "").lower()
                ):
                    response = web.Response(status=302, headers={"Location": "/login"})
                else:
                    raise web.HTTPUnauthorized()
            else:
                if write and not public:
                    from . import rbac as _rbac

                    info = request.get(RBAC_KEY) or {}
                    role = info.get("role", "owner")
                    actor = opaque(info.get("id") or ("master" if bearer else sid))
                    request[ACTOR], request[ROLE] = actor, role
                    if not _rbac.role_allows(role, _rbac.required_permission(request.method, request.path)):
                        raise web.HTTPForbidden()
                    costly = any(part in request.path for part in ("bulk", "backup", "probe", "test", "upload", "rss/check", "reclaim", "source-sessions"))
                    for scope, principal in (("ip", key), ("actor", actor)):
                        budgets.check((scope, costly), principal, 12 if costly else 120)
                if handler is media.telegram:
                    task = asyncio.current_task()
                    state.media_requests[task] = ("" if bearer else sid, request.transport)
                    try:
                        response = await handler(request, session=None if bearer else (state, sid))
                    finally:
                        state.media_requests.pop(task, None)
                else:
                    response = await handler(request)
        except api.APIError as exc:
            response = web.json_response({"error": exc.message}, status=exc.status)
        except web.HTTPException as exc:
            extra_headers = {}
            for hdr in ("Allow", "Retry-After", "WWW-Authenticate", "Content-Range"):
                if hdr in exc.headers:
                    extra_headers[hdr] = exc.headers[hdr]
            response = web.json_response(
                {"error": exc.reason}, status=exc.status, headers=extra_headers
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            response = web.json_response({"error": "Invalid request"}, status=400)
        except (RuntimeError, OSError):
            response = web.json_response({"error": "Operation unavailable"}, status=503)
        if ACTOR in request:
            audit.record(request, response.status)
        if response.status == 429:
            response.headers.setdefault("Retry-After", "60")
        if not response.prepared:
            for hdr, val in _security_headers().items():
                response.headers.setdefault(hdr, val)
        return response

    async def login(request):
        key = _client_rate_limit_key(request)
        budgets.check("login", key)
        form = request.content_type == "application/x-www-form-urlencoded"
        body = await request.post() if form else await json_body(request)
        if not state.consume(body.get("code")) and not matches(body.get("token")):
            raise web.HTTPUnauthorized()
        budgets.rows.pop(("login", key), None)
        return await issue(
            request,
            body.get("remember") is True or (form and body.get("remember") == "true"),
            form,
        )

    async def request_code(request):
        budgets.check("otp", _client_rate_limit_key(request))
        remaining = state.next_request - time.monotonic()
        if remaining > 0:
            raise web.HTTPTooManyRequests(headers={"Retry-After": str(int(min(30, remaining)) + 1)})
        # Reserve before yielding to Telegram. Release immediately on failure.
        state.next_request = float("inf")
        try:
            challenge_id = await state.send(True)
        except BaseException:
            state.next_request = 0
            raise
        state.next_request = time.monotonic() + 30
        return web.json_response({"ok": True, "challenge_id": challenge_id})

    async def poll(request):
        # The browser polls 24 times per minute while waiting for approval.
        budgets.check("poll", _client_rate_limit_key(request), 60)
        state.prune()
        params = await json_body(request)
        challenge = params.get("challenge_id", "")
        if not isinstance(challenge, str):
            raise web.HTTPBadRequest()
        key = digest(challenge)[:24]
        item = state.pending.get(key)
        if not item:
            raise web.HTTPGone()
        if not item["approved"]:
            return web.json_response({"ok": False}, status=202)
        del state.pending[key]
        return await issue(request, params.get("remember") in (True, "true"), False)

    async def telegram_login(request):
        from .telegram_webapp import is_enabled as tg_webapp_enabled
        from .telegram_webapp import verify_init_data

        if not tg_webapp_enabled():
            raise web.HTTPForbidden()
        key = _client_rate_limit_key(request)
        budgets.check("login", key)
        body = await json_body(request)
        init_data = body.get("init_data")
        try:
            verified = verify_init_data(init_data)
        except PermissionError as exc:
            raise web.HTTPForbidden() from exc
        except ValueError as exc:
            raise web.HTTPUnauthorized() from exc
        budgets.rows.pop(("login", key), None)
        telegram = (digest(init_data), verified["_signature"], verified["auth_date"])
        return await issue(request, body.get("remember") is True, False, telegram=telegram)

    async def list_sessions(request):
        return web.json_response(
            {
                "sessions": [
                    dict(row, id=k[:16], is_current=k == current(request))
                    for k, row in state.live().items()
                ]
            }
        )

    async def revoke(request):
        data = await json_body(request)
        prefix = data.get("session_id")
        if data.get("all") is True:
            await state.revoke()
        elif isinstance(prefix, str) and re.fullmatch("[a-f0-9]{16}", prefix):
            await state.revoke(prefix)
        else:
            raise web.HTTPBadRequest()
        return web.json_response({"ok": True})

    async def issue(request, remember, form, *, telegram=None):
        sid, ttl = await state.create(
            current(request),
            remember,
            _client_rate_limit_key(request),
            request.headers.get("User-Agent", ""),
            telegram=telegram,
        )
        wants_json = "application/json" in request.headers.get("Accept", "").lower()
        response = (
            web.Response(status=303, headers={"Location": "/"})
            if (form and not wants_json)
            else web.json_response({"ok": True})
        )
        secure_req = _is_secure_request(request)
        response.set_cookie(
            COOKIE,
            sid,
            httponly=True,
            samesite="None" if (telegram is not None and secure_req) else "Strict",
            max_age=ttl,
            secure=secure_req,
        )
        return response

    async def logout(request):
        from .telegram_webapp import is_enabled as tg_webapp_enabled

        await state.revoke(current(request))
        response = web.json_response({"ok": True})
        secure_req = _is_secure_request(request)
        response.del_cookie(
            COOKIE,
            httponly=True,
            samesite="None" if (tg_webapp_enabled() and secure_req) else "Strict",
            secure=secure_req,
        )
        return response

    from .queue_bulk import Reviews
    reviews = Reviews()

    async def mutation(request):
        from bot.utils.operations_audit import actor_scope

        payload = await json_body(request)
        with actor_scope(request[ACTOR], request[ROLE]):
            return await dispatch_mutation(request, payload)

    async def dispatch_mutation(request, payload):
        for field in ("id","job_id","host","key_id","review","revision"):
            if field in payload:
                request[TARGET] = opaque(payload[field])
                break
        if request.path == "/api/ops/host_health/reset":
            from bot.utils.host_circuit_breaker import breaker

            host = payload.get("host")
            if not isinstance(host, str) or not host or len(host) > 253:
                raise web.HTTPBadRequest()
            return web.json_response({"ok": True, "reset": breaker.reset(host)})
        if (
            request.path == "/api/queue/configure" and "delivery_chat_id" in payload
            and request.get(ROLE) not in ("owner", "admin")
        ):
            raise web.HTTPForbidden()
        if (
            request.path == "/api/queue/resume"
            and (getattr(api._bot, "draining", False) or "maintenance" in getattr(api._bot, "paused", ()))
            and request.get(ROLE) != "owner"
        ):
            raise web.HTTPForbidden()
        if request.path == "/api/queue/bulk":
            info = request.get(RBAC_KEY) or {}
            actor = info.get("id") or ("owner" if request.headers.get("Authorization") else current(request))
            return web.json_response(await reviews.request(payload, actor, info.get("role","owner")))
        result = await api.change(request.path, payload)
        if request.path == "/api/queue/bulk_remove" and payload.get("dry_run") is False:
            from bot.utils.operations_audit import record

            removed = result.get("removed", 0)
            if removed:
                record("bulk_queue_edit", count=removed)
        return web.json_response(result)

    async def reconcile_delivery(request):
        from bot.workers.uploaders.receipts import reconcile_for_owner

        if request.get(ROLE) != "owner":
            raise web.HTTPForbidden()
        qid = request.match_info["qid"]
        request[TARGET] = opaque(qid)
        return web.json_response(await reconcile_for_owner(qid, await json_body(request), api.identity))

    async def restore(request):
        return web.json_response(await ops.restore_upload(request))

    async def read(request):
        payload = await api.snapshot(request.path, request.query)
        if request.path == "/api/ops":
            from bot.utils.operations_audit import snapshot

            payload = dict(payload, audit=list(audit.rows), operations_audit=snapshot())
        if request.path == "/api/settings":
            is_owner = owner_request(request)
            payload = dict(payload, config_backup=is_owner, source_access_owner=is_owner)
        if request.path == "/api/overview" and request.get(RBAC_KEY):
            payload = dict(payload, can_admin=request[RBAC_KEY]["role"] in ("admin","owner"))
        raw = getattr(payload, "serialized_bytes", None)
        if raw is not None:
            return web.Response(body=raw, content_type="application/json")
        return web.json_response(payload)

    def owner_request(request):
        return (request.get(RBAC_KEY) or {}).get("role", "owner") == "owner"

    async def source_access(request):
        if not owner_request(request):
            raise web.HTTPForbidden()
        from bot.utils.ytdlp_utils import source_access_status

        return web.json_response(await asyncio.to_thread(source_access_status))

    def _job_origin(record):
        from bot.utils.source_session_profile import canonical_https_origin

        try:
            source = record["job_entry"][2][4]
            if isinstance(source, (list, tuple)) and len(source) >= 2 and source[0] is True:
                return canonical_https_origin(str(source[1] or ""))
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        return None

    def _sanitized_source_reason(record):
        # Return the canonical static classification, never historical raw error text.
        from bot.utils.media_registry import classify_media_error

        raw_status = record.get("http_status")
        clean_status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
        classified = classify_media_error(str(record.get("reason") or ""), http_status=clean_status)
        if classified.get("category") == "failed":
            return "Source authorization required"
        return classified.get("summary") or "Source authorization required"

    def _source_display_name(origin):
        if not origin:
            return "Unsupported origin"
        try:
            from urllib.parse import urlsplit as _us

            host = (_us(origin).hostname or "").lower().removeprefix("www.")
            return host or "Unknown source"
        except ValueError:
            return "Unknown source"

    def _failed_jobs_snapshot(failed_list):
        import hashlib

        from bot.utils.source_session_manager import AUTH_META_KEYS
        from bot.workers.auto.transcode_retry import is_source_access_blocked

        rows = {}
        counts = {}
        rev_digest = hashlib.sha256()
        for item in failed_list or ():
            if not isinstance(item, dict):
                continue
            origin = _job_origin(item) or ""
            qmeta = item.get("queue_meta")
            auth_sig = (
                ",".join(f"{k}={qmeta.get(k)!r}" for k in AUTH_META_KEYS if k in qmeta)
                if isinstance(qmeta, dict)
                else ""
            )
            base_sig = (
                f"{item.get('queue_id')}|{item.get('timestamp')}|"
                f"{item.get('name')}|{item.get('reason')}|{item.get('err_type')}|{origin}"
            )
            occ = counts.get(base_sig, 0)
            counts[base_sig] = occ + 1
            tok = "fj-" + hashlib.sha256(f"{base_sig}|{occ}".encode()).hexdigest()[:16]
            rev_digest.update(f"{tok}:{id(item)}:{item.get('queue_id')}:{item.get('timestamp')}:{auth_sig}".encode())
            if is_source_access_blocked(item):
                rows[tok] = item
        return rows, rev_digest.hexdigest()[:16]

    def _resolve_blocked_source_row(
        job_id,
        *,
        store=None,
        held=None,
        q_rev=None,
        failed_rows=None,
        f_rev=None,
    ):
        from bot.config import _bot
        from bot.utils import quarantine_utils
        from bot.workers.auto.transcode_retry import is_source_access_blocked

        if store is not None and store not in ("quarantine", "failed_jobs"):
            return None, None, None, None
        if held is None:
            held = quarantine_utils.held_rows()
        if q_rev is None:
            q_rev = quarantine_utils.revision(held)
        if failed_rows is None or f_rev is None:
            failed_rows, f_rev = _failed_jobs_snapshot(getattr(_bot, "failed_jobs", None))

        q_match = held.get(job_id) if store in (None, "quarantine") else None
        if q_match is not None and not is_source_access_blocked(q_match.get("record") or {}):
            q_match = None
        f_match = failed_rows.get(job_id) if store in (None, "failed_jobs") else None
        if q_match is not None and f_match is not None:
            return None, None, None, None
        if q_match is not None:
            return "quarantine", q_match, q_match.get("record") or {}, q_rev
        if f_match is not None:
            return "failed_jobs", f_match, f_match, f_rev
        return None, None, None, None

    async def source_sessions_status(request):
        if not owner_request(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        from bot.config import _bot
        from bot.utils import quarantine_utils
        from bot.utils.batch_utils import retry_needs_batch_selection
        from bot.utils.source_session_manager import (
            STATUS_AUTH_REQUIRED,
            STATUS_AUTHORIZED,
            STATUS_LABELS,
            STATUS_POLICY_RESTRICTED,
            STATUS_UNAUTHORIZED_SOURCE,
            STATUS_UNSUPPORTED,
            SUPPORTED_METHOD,
            is_method_allowlisted,
            is_queue_meta_auth_required,
            source_sessions,
        )
        from bot.workers.auto.transcode import _deserialize_failed_job_record
        from bot.workers.auto.transcode_retry import (
            _failed_record_timestamp,
            is_login_eligible_for_auth_session,
            is_source_access_blocked,
        )

        def _build():
            held = quarantine_utils.held_rows()
            q_rev = quarantine_utils.revision(held)
            failed_rows, f_rev = _failed_jobs_snapshot(getattr(_bot, "failed_jobs", None))
            active_uids = {
                str(m.get("file_unique_id") or "").strip()
                for m in (getattr(_bot, "queue_meta", None) or {}).values()
                if isinstance(m, dict) and str(m.get("file_unique_id") or "").strip()
            }
            active_queue = getattr(_bot, "queue", None) or {}
            snap = source_sessions.status_snapshot(blocked_jobs=[])
            live_by_job = {
                (s.get("origin"), s.get("job_id")): s
                for s in (snap.get("active_sessions") or ())
                if s.get("status") == STATUS_AUTHORIZED
            }
            blocked_jobs = []
            origin_groups_map = {}

            def _append_job(token, store_name, rec, rev):
                origin = _job_origin(rec)
                login_eligible = is_login_eligible_for_auth_session(rec)
                allowlisted = bool(origin and login_eligible and is_method_allowlisted(origin))
                live_session = live_by_job.get((origin, token)) if origin else None
                if not origin:
                    state = STATUS_UNSUPPORTED
                    legacy_status = STATUS_UNAUTHORIZED_SOURCE
                    guidance_code = "native_export_upload"
                    guidance_text = "Non-HTTPS or unsupported origin. Use the source's native download/export feature and upload the file directly."
                elif not login_eligible:
                    state = STATUS_POLICY_RESTRICTED
                    legacy_status = STATUS_UNAUTHORIZED_SOURCE
                    guidance_code = "native_export_upload"
                    guidance_text = "This is not an ordinary login failure. Use the source's permitted native download or export; session import is unavailable."
                elif not allowlisted:
                    state = STATUS_POLICY_RESTRICTED
                    legacy_status = STATUS_UNAUTHORIZED_SOURCE
                    guidance_code = "allowlist_disabled" if not snap["enabled"] else "origin_not_allowlisted"
                    guidance_text = "Source authorization is disabled for this origin. Use the source's native download/export option and upload directly, or explicitly allowlist a supported method."
                elif live_session is not None:
                    state = STATUS_AUTHORIZED
                    legacy_status = STATUS_AUTHORIZED
                    guidance_code = "test_before_replay" if live_session.get("test_status") != "verified" else "ready_to_replay"
                    guidance_text = "Test connection with an authorized sample before replaying." if live_session.get("test_status") != "verified" else "Session verified. Ready for selective single-job replay."
                else:
                    state = STATUS_AUTH_REQUIRED
                    legacy_status = STATUS_AUTH_REQUIRED
                    guidance_code = "import_authorized_session"
                    guidance_text = "Import an exact-origin authorized session file (owner-only, ephemeral in-memory; never share cookies or passwords in chat/logs/GitHub)."

                blockers = []
                if not origin:
                    blockers.append("origin_unsupported")
                elif not allowlisted:
                    blockers.append("policy_restricted")
                try:
                    deser = _deserialize_failed_job_record(dict(rec))
                    qid = deser.get("queue_id")
                    entry = deser.get("job_entry")
                    qmeta = deser.get("queue_meta") or {}
                    uid = str(qmeta.get("file_unique_id") or "").strip() if isinstance(qmeta, dict) else ""
                    is_force_dup = isinstance(qmeta, dict) and qmeta.get("force_dup") is True
                    if qid is None or not isinstance(entry, (list, tuple)) or len(entry) < 3:
                        blockers.append("snapshot_unavailable")
                    elif retry_needs_batch_selection(qid, entry):
                        blockers.append("needs_batch_selection")
                    if qid is not None and qid in active_queue:
                        blockers.append("already_queued")
                    elif uid and uid in active_uids and not is_force_dup:
                        blockers.append("duplicate_uid")
                except Exception:  # noqa: BLE001
                    blockers.append("snapshot_unavailable")
                has_marker = is_queue_meta_auth_required(rec.get("queue_meta"))
                reason = _sanitized_source_reason(rec)
                src_name = _source_display_name(origin)
                ts_val = _failed_record_timestamp(rec.get("timestamp"))
                ts_int = int(ts_val) if ts_val is not None else None
                job_row = {
                    "id": token,
                    "store": store_name,
                    "name": str(rec.get("name") or "")[:120],
                    "source_name": src_name,
                    "origin": origin or "",
                    "revision": rev,
                    "status": legacy_status,
                    "status_label": STATUS_LABELS[legacy_status],
                    "state": state,
                    "state_label": STATUS_LABELS[state],
                    "allowlisted": allowlisted,
                    "login_eligible": login_eligible,
                    "sanitized_reason": reason,
                    "timestamp": ts_int,
                    "has_auth_marker": has_marker,
                    "guidance_code": guidance_code,
                    "guidance_text": guidance_text,
                    "eligibility": {
                        "eligible": not blockers,
                        "blockers": blockers,
                    },
                }
                blocked_jobs.append(job_row)
                group_key = origin or ""
                grp = origin_groups_map.get(group_key)
                if grp is None:
                    grp = {
                        "origin": group_key,
                        "source_name": src_name,
                        "state": state,
                        "state_label": STATUS_LABELS[state],
                        "blocked_count": 0,
                        "quarantine_count": 0,
                        "failed_jobs_count": 0,
                        "eligible_count": 0,
                        "sanitized_reason": reason,
                        "supported_methods": [SUPPORTED_METHOD] if allowlisted else [],
                        "guidance_code": guidance_code,
                        "guidance_text": guidance_text,
                    }
                    origin_groups_map[group_key] = grp
                grp["blocked_count"] += 1
                if store_name == "quarantine":
                    grp["quarantine_count"] += 1
                else:
                    grp["failed_jobs_count"] += 1
                if not blockers:
                    grp["eligible_count"] += 1
                if state == STATUS_AUTHORIZED:
                    grp["state"] = STATUS_AUTHORIZED
                    grp["state_label"] = STATUS_LABELS[STATUS_AUTHORIZED]

            for qtoken, row in held.items():
                rec = row.get("record") or {}
                if is_source_access_blocked(rec):
                    _append_job(qtoken, "quarantine", rec, q_rev)
            for ftoken, rec in failed_rows.items():
                _append_job(ftoken, "failed_jobs", rec, f_rev)

            snap["blocked_jobs"] = blocked_jobs
            snap["origin_groups"] = sorted(
                origin_groups_map.values(),
                key=lambda g: (-g["blocked_count"], g["origin"]),
            )
            snap["quarantine_revision"] = q_rev
            snap["failed_jobs_revision"] = f_rev
            return snap

        return web.json_response(await asyncio.to_thread(_build))

    async def source_sessions_create(request):
        if not owner_request(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        from bot.utils.source_session_manager import (
            DEFAULT_TTL_SECONDS,
            SUPPORTED_METHOD,
            SourceSessionError,
            source_sessions,
        )

        if request.content_type != "application/json":
            return web.json_response({"ok": False, "error": "invalid_request"}, status=415)
        try:
            raw = await request.clone(client_max_size=81920).text()
            data = json.loads(raw, parse_constant=_reject_non_finite_json)
        except Exception:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        allowed_keys = {"origin", "cookie_export", "ttl_seconds", "job_id", "method", "store"}
        if set(data) - allowed_keys:
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        job_id = data.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        job_id = job_id.strip()
        req_origin = data.get("origin")
        if not isinstance(req_origin, str) or not req_origin.strip():
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        req_store = data.get("store")
        if req_store is not None and (not isinstance(req_store, str) or req_store not in ("quarantine", "failed_jobs")):
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        request[TARGET] = job_id[:64]
        store_kind, _row_obj, rec, _rev = await asyncio.to_thread(
            _resolve_blocked_source_row, job_id, store=req_store
        )
        if store_kind is None or rec is None:
            return web.json_response({"ok": False, "error": "job_mismatch"}, status=409)
        from bot.utils.source_session_profile import canonical_https_origin
        from bot.workers.auto.transcode_retry import is_login_eligible_for_auth_session

        if not is_login_eligible_for_auth_session(rec):
            return web.json_response({"ok": False, "error": "unauthorized_source"}, status=403)
        job_origin = _job_origin(rec)
        if not job_origin or job_origin != canonical_https_origin(req_origin):
            return web.json_response({"ok": False, "error": "origin_mismatch"}, status=403)
        try:
            summary = source_sessions.create_session(
                origin=req_origin,
                cookie_export=data.get("cookie_export"),
                ttl_seconds=data.get("ttl_seconds", DEFAULT_TTL_SECONDS),
                job_id=job_id,
                method=data.get("method", SUPPORTED_METHOD),
                owner_actor=request.get(ACTOR, "owner"),
            )
        except SourceSessionError as exc:
            return web.json_response({"ok": False, "error": exc.code}, status=exc.http_status)
        summary["store"] = store_kind
        return web.json_response({"ok": True, "session": summary})

    async def source_sessions_renew(request):
        if not owner_request(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        from bot.utils.source_session_manager import (
            DEFAULT_TTL_SECONDS,
            SourceSessionError,
            source_sessions,
        )

        if request.content_type != "application/json":
            return web.json_response({"ok": False, "error": "invalid_request"}, status=415)
        try:
            raw = await request.clone(client_max_size=81920).text()
            data = json.loads(raw, parse_constant=_reject_non_finite_json)
        except Exception:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("session_id"), str)
            or set(data) - {"session_id", "cookie_export", "ttl_seconds"}
        ):
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        sid = data["session_id"].strip()
        request[TARGET] = f"session:{sid[:8]}"
        from bot.workers.auto.transcode_retry import is_login_eligible_for_auth_session

        try:
            existing = source_sessions.get_lease(sid)
            _store, _row, rec, _rev = await asyncio.to_thread(_resolve_blocked_source_row, existing.job_id)
            if rec is None or not is_login_eligible_for_auth_session(rec) or _job_origin(rec) != existing.origin:
                return web.json_response({"ok": False, "error": "unauthorized_source"}, status=403)
            summary = source_sessions.renew_session(
                sid,
                cookie_export=data.get("cookie_export"),
                ttl_seconds=data.get("ttl_seconds", DEFAULT_TTL_SECONDS),
                owner_actor=request.get(ACTOR, "owner"),
            )
        except SourceSessionError as exc:
            return web.json_response({"ok": False, "error": exc.code}, status=exc.http_status)
        return web.json_response({"ok": True, "session": summary})

    async def source_sessions_test(request):
        if not owner_request(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        import time as _time

        from bot.utils.source_session_manager import SourceSessionError, source_sessions
        from bot.utils.source_session_profile import canonical_https_origin
        from bot.utils.ytdlp_utils import extract_collection

        data = await json_body(request)
        session_id = data.get("session_id")
        sample_url = data.get("sample_url")
        if (
            not isinstance(session_id, str)
            or not isinstance(sample_url, str)
            or not sample_url.strip()
            or set(data) - {"session_id", "sample_url"}
        ):
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        sid = session_id.strip()
        request[TARGET] = f"session:{sid[:8]}"
        try:
            lease = source_sessions.get_lease(sid)
        except SourceSessionError as exc:
            return web.json_response({"ok": False, "error": exc.code}, status=exc.http_status)
        if lease.bound_queue_id is not None:
            return web.json_response({"ok": False, "error": "session_in_use"}, status=409)
        from bot.workers.auto.transcode_retry import is_login_eligible_for_auth_session

        _store, _row, rec, _rev = await asyncio.to_thread(_resolve_blocked_source_row, lease.job_id)
        if rec is None or not is_login_eligible_for_auth_session(rec) or _job_origin(rec) != lease.origin:
            return web.json_response({"ok": False, "error": "unauthorized_source"}, status=403)
        sample_clean = sample_url.strip()
        if canonical_https_origin(sample_clean) != lease.origin:
            return web.json_response({"ok": False, "error": "origin_mismatch"}, status=403)
        t0 = _time.monotonic()
        probe_status = "failed"
        ok = False
        try:
            result = await extract_collection(
                sample_clean,
                max_items=1,
                timeout=20.0,
                authorized_session=lease,
            )
            if not isinstance(result, dict) or type(result.get("selected")) is not int or result["selected"] != 1:
                raise RuntimeError("failed")
            if not lease.is_live() or lease.bound_queue_id is not None:
                raise SourceSessionError("session_revoked", http_status=403)
            ok = True
            probe_status = "verified"
        except (SourceSessionError, RuntimeError, ValueError, TimeoutError) as exc:
            code = getattr(exc, "code", None) or str(exc).strip().lower()
            probe_status = (
                code
                if code in ("auth_blocked", "session_expired", "session_revoked", "unsupported", "origin_mismatch")
                else "failed"
            )
        latency_ms = max(0, int((_time.monotonic() - t0) * 1000))
        lease.record_test_result(probe_status)
        return web.json_response(
            {
                "ok": ok,
                "status": probe_status,
                "latency_ms": latency_ms,
                "session": lease.summary(),
            }
        )

    async def source_sessions_revoke(request):
        if not owner_request(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        from bot.utils.source_session_manager import SourceSessionError, source_sessions

        data = await json_body(request)
        try:
            if data.get("all") is True:
                request[TARGET] = "all"
                count = source_sessions.revoke(all_sessions=True)
            else:
                sid = data.get("session_id")
                request[TARGET] = f"session:{sid.strip()[:8]}" if isinstance(sid, str) and sid.strip() else "-"
                count = source_sessions.revoke(sid)
        except SourceSessionError as exc:
            return web.json_response({"ok": False, "error": exc.code}, status=exc.http_status)
        return web.json_response({"ok": True, "revoked": count})

    async def source_sessions_replay(request):
        if not owner_request(request):
            return web.json_response({"ok": False, "error": "forbidden"}, status=403)
        import copy

        from bot import batch_lock, config_lock, queue_lock
        from bot.config import _bot
        from bot.utils import quarantine_utils
        from bot.utils.backup_utils import change_config_locked
        from bot.utils.batch_utils import retry_needs_batch_selection
        from bot.utils.db_utils import save2db
        from bot.utils.queue_utils import (
            QueueSnapshot,
            bump_queue_version,
            preserve_retry_after_unconfirmed_rollback,
        )
        from bot.utils.source_session_manager import (
            STATUS_AUTHORIZED,
            SourceSessionError,
            build_auth_required_marker,
            is_method_allowlisted,
            source_sessions,
            strip_forbidden_auth_meta_keys,
        )
        from bot.workers.auto.transcode import (
            _deserialize_failed_job_record,
            persist_failed_jobs,
        )
        from bot.workers.auto.transcode_retry import (
            is_login_eligible_for_auth_session,
            is_source_access_blocked,
        )
        from bot.workers.handlers.queue import (
            _insert_queue_item_with_priority,
            sync_active_queue_uids,
        )

        data = await json_body(request)
        target = data.get("id")
        session_id = data.get("session_id")
        expected_rev = data.get("revision")
        req_store = data.get("store")
        if (
            not isinstance(target, str)
            or not isinstance(session_id, str)
            or not isinstance(expected_rev, str)
            or not {"id", "session_id", "revision"}.issubset(data)
            or set(data) - {"id", "session_id", "revision", "store"}
            or (req_store is not None and (not isinstance(req_store, str) or req_store not in ("quarantine", "failed_jobs")))
        ):
            return web.json_response({"ok": False, "error": "invalid_request"}, status=400)
        request[TARGET] = target[:64]

        async with queue_lock, batch_lock, config_lock:
            held = quarantine_utils.held_rows()
            q_rev = quarantine_utils.revision(held)
            failed_rows, f_rev = _failed_jobs_snapshot(getattr(_bot, "failed_jobs", None))
            store_kind, row_obj, rec, current_rev = _resolve_blocked_source_row(
                target,
                store=req_store,
                held=held,
                q_rev=q_rev,
                failed_rows=failed_rows,
                f_rev=f_rev,
            )
            if store_kind is None or row_obj is None or rec is None or expected_rev != current_rev:
                return web.json_response({"ok": False, "error": "replay_unavailable"}, status=409)
            if not is_source_access_blocked(rec):
                return web.json_response({"ok": False, "error": "job_mismatch"}, status=409)
            if not is_login_eligible_for_auth_session(rec):
                return web.json_response({"ok": False, "error": "unauthorized_source"}, status=403)
            job_origin = _job_origin(rec)
            if not job_origin:
                return web.json_response({"ok": False, "error": "unauthorized_source"}, status=403)
            try:
                lease = source_sessions.get_lease(session_id)
            except SourceSessionError as exc:
                return web.json_response({"ok": False, "error": exc.code}, status=exc.http_status)
            if lease.job_id != target:
                return web.json_response({"ok": False, "error": "job_mismatch"}, status=403)
            if lease.origin != job_origin:
                return web.json_response({"ok": False, "error": "origin_mismatch"}, status=403)
            if not is_method_allowlisted(job_origin, lease.method):
                return web.json_response({"ok": False, "error": "unauthorized_source"}, status=403)

            item = _deserialize_failed_job_record(copy.deepcopy(rec))
            qid = item.get("queue_id")
            job_entry = item.get("job_entry")
            if (
                qid is None
                or not isinstance(job_entry, (list, tuple))
                or len(job_entry) < 3
                or retry_needs_batch_selection(qid, job_entry)
            ):
                return web.json_response({"ok": False, "error": "replay_unavailable"}, status=409)
            if qid in _bot.queue:
                return web.json_response({"ok": False, "error": "replay_unavailable"}, status=409)

            raw_qmeta = copy.deepcopy(item.get("queue_meta") or {})
            uid = str(raw_qmeta.get("file_unique_id") or "").strip() if isinstance(raw_qmeta, dict) else ""
            is_force_dup = isinstance(raw_qmeta, dict) and raw_qmeta.get("force_dup") is True
            if uid and not is_force_dup:
                for existing_qid in _bot.queue:
                    em = _bot.queue_meta.get(existing_qid)
                    if isinstance(em, dict) and str(em.get("file_unique_id") or "").strip() == uid:
                        return web.json_response({"ok": False, "error": "replay_unavailable"}, status=409)

            from bot.utils.web_subs import retry_metadata

            before = QueueSnapshot()
            meta = await asyncio.to_thread(retry_metadata, raw_qmeta)
            for stale_key in ("retry", "skip", "retry_crf", "target_size", "target_size_bytes"):
                meta.pop(stale_key, None)
            # Strip any accidental secret-bearing keys, then persist ONLY the non-secret
            # auth-required marker atomically with the queue record so crashes/restarts
            # or expired/revoked leases always fail closed and never fall back publicly.
            meta = strip_forbidden_auth_meta_keys(meta)
            meta.update(
                build_auth_required_marker(
                    origin=job_origin,
                    method=lease.method,
                    job_id=target,
                )
            )
            entry_copy = [job_entry[0], job_entry[1], copy.deepcopy(job_entry[2])]
            _bot.queue_meta[qid] = meta
            _insert_queue_item_with_priority(
                _bot.queue,
                qid,
                entry_copy,
                meta.get("priority", 1),
                _bot.queue_meta,
            )
            if not await before.persist(save2db):
                before.restore()
                return web.json_response({"ok": False, "error": "replay_unavailable"}, status=503)
            try:
                source_sessions.bind_queue_job(
                    session_id,
                    qid,
                    expected_job_id=target,
                    expected_origin=job_origin,
                )
            except SourceSessionError as exc:
                before.restore()
                if await asyncio.shield(save2db()) is False:
                    raise RuntimeError("Could not persist authorized replay rollback") from exc
                return web.json_response({"ok": False, "error": exc.code}, status=exc.http_status)
            if store_kind == "quarantine":
                updated = dict(_bot.quarantine)
                if updated.get(target) is row_obj:
                    updated[target] = dict(row_obj, held=False)
                try:
                    await change_config_locked("quarantine", quarantine_utils.commit, updated)
                except BaseException as exc:
                    source_sessions.release_queue_job(qid, consume=False)
                    if getattr(exc, "config_rollback_unconfirmed", False):
                        preserve_retry_after_unconfirmed_rollback()
                        if not isinstance(exc, Exception):
                            raise
                        return web.json_response({"ok": False, "error": "replay_settlement_unconfirmed"}, status=503)
                    before.restore()
                    if await asyncio.shield(save2db()) is False:
                        raise RuntimeError("Could not persist authorized replay rollback")
                    raise
            else:
                prev_failed = list(_bot.failed_jobs)
                _bot.failed_jobs[:] = [row for row in prev_failed if id(row) != id(row_obj)]
                try:
                    await change_config_locked("failed_jobs", persist_failed_jobs)
                except BaseException as exc:
                    _bot.failed_jobs[:] = prev_failed
                    source_sessions.release_queue_job(qid, consume=False)
                    if getattr(exc, "config_rollback_unconfirmed", False):
                        preserve_retry_after_unconfirmed_rollback()
                        if not isinstance(exc, Exception):
                            raise
                        return web.json_response({"ok": False, "error": "replay_settlement_unconfirmed"}, status=503)
                    before.restore()
                    if await asyncio.shield(save2db()) is False:
                        raise RuntimeError("Could not persist authorized replay rollback")
                    raise
                from bot.workers.auto import transcode as _tc_retry

                _tc_retry._job_attempts.pop(qid, None)
            sync_active_queue_uids()
            bump_queue_version()
        return web.json_response({"ok": True, "status": STATUS_AUTHORIZED, "store": store_kind, "requeued": 1})

    async def config_download(request):
        from bot.utils import config_backup

        if not owner_request(request):
            raise web.HTTPForbidden()
        data, excluded = await config_backup.export_config()
        return web.json_response(data, dumps=config_backup.compact_json, headers={
            "Content-Disposition": 'attachment; filename="enc-v2-config.json"',
            "X-Backup-Excluded": str(excluded),
            "Cache-Control": "no-store",
        })

    async def config_restore(request):
        from bot.utils import config_backup
        from bot.utils.operations_audit import actor_scope

        if not owner_request(request):
            raise web.HTTPForbidden()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        raw = await request.clone(client_max_size=config_backup.MAX_BYTES + 1024).read()
        try:
            data = config_backup.read_json(raw)
            if not isinstance(data, dict) or "backup" not in data or data.keys() - {"backup", "review"}:
                raise web.HTTPBadRequest()
            review = data.get("review")
            if "review" in data and (not isinstance(review, str) or not re.fullmatch("[0-9a-f]{64}", review)):
                raise web.HTTPBadRequest()
            with actor_scope(request[ACTOR], request[ROLE]):
                return web.json_response(await config_backup.restore_config(data["backup"], review))
        except config_backup.BackupConflict:
            raise web.HTTPConflict(reason="Configuration changed. Preview the import again.") from None

    async def backup_download(request):
        data, filename, warnings = await ops.build_gzip_backup_with_warnings()
        headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
        if warnings:
            headers["X-Backup-Warnings"] = str(len(warnings))
        return web.Response(
            body=data,
            content_type="application/gzip",
            headers=headers,
        )

    async def history_export(request):
        data, filename, count = await asyncio.to_thread(
            ops.history_export_csv, request.query
        )
        return web.Response(
            body=data,
            content_type="text/csv",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Export-Count": str(count),
            },
        )

    async def stream(request):
        from . import rbac as _rbac

        max_streams = int(request.app.get(MAX_SSE_STREAMS_KEY, MAX_SSE_STREAMS))
        if shutdown_event.is_set() or len(active_streams) >= max_streams:
            raise web.HTTPTooManyRequests()
        auth = request.headers.get("Authorization", "")
        rbac_info = request.get(RBAC_KEY)
        is_master_bearer = auth.startswith("Bearer ") and matches(auth[7:])
        is_bearer = is_master_bearer or (rbac_info is not None)
        sid = "" if is_bearer else current(request)

        def _auth_still_valid() -> bool:
            if is_master_bearer:
                return True
            if rbac_info is not None:
                return _rbac.is_enabled() and _rbac.is_key_active(rbac_info.get("id", ""))
            return state.valid(sid)

        close_ev = asyncio.Event()
        interval = max(0.05, float(request.app.get(SSE_INTERVAL_KEY, 2.0)))
        keepalive = max(0.2, float(request.app.get(SSE_KEEPALIVE_KEY, 15.0)))
        headers = {
            **_security_headers(),
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-store, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
        response = web.StreamResponse(status=200, headers=headers)
        try:
            active_streams[close_ev] = sid
            await response.prepare(request)
            last_ov_key = ""
            last_log_seq = 0
            last_ov_signal = time.monotonic()

            async def _send(event_name: str, payload) -> None:
                frame = f"event: {event_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
                await asyncio.wait_for(
                    response.write(frame.encode("utf-8")), timeout=5.0
                )

            admin = not rbac_info or rbac_info["role"] in ("admin", "owner")

            async def send_overview(data, frame):
                if admin:
                    await asyncio.wait_for(response.write(frame), timeout=5.0)
                else:
                    await _send("overview", dict(data, can_admin=False))

            ov, last_ov_key, ov_frame = await overview_sampler.read_bundle()
            await send_overview(ov, ov_frame)
            last_ov_signal = time.monotonic()
            init_logs, last_log_seq = ops.live_logs_since(0, limit=250) if admin else ([], 0)
            await _send(
                "logs", {"entries": init_logs, "seq": last_log_seq, "reset": True}
            )

            if request.query.get("once") == "1":
                return response

            while not shutdown_event.is_set() and not close_ev.is_set():
                if not _auth_still_valid():
                    break
                if request.transport is None or request.transport.is_closing():
                    break
                try:
                    await asyncio.wait_for(close_ev.wait(), timeout=interval)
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
                if not _auth_still_valid():
                    break
                ov, ov_key, ov_frame = await overview_sampler.read_bundle()
                if ov_key != last_ov_key:
                    last_ov_key = ov_key
                    await send_overview(ov, ov_frame)
                    last_ov_signal = time.monotonic()
                # The retained ring has 250 entries. Sending only the last 100
                # would silently skip available messages during a burst.
                new_logs, next_seq = ops.live_logs_since(last_log_seq, limit=250) if admin else ([], last_log_seq)
                if new_logs:
                    last_log_seq = next_seq
                    await _send(
                        "logs", {"entries": new_logs, "seq": next_seq, "reset": False}
                    )
                # A successful unchanged overview is still fresh telemetry.
                # Keep the proxy comment and deliver a small observable event,
                # even when unrelated log events arrive frequently.
                if time.monotonic() - last_ov_signal >= min(keepalive, 4.0):
                    heartbeat = json.dumps(
                        {"uptime_seconds": ov.get("uptime_seconds")},
                        separators=(",", ":"),
                    )
                    await asyncio.wait_for(
                        response.write(f": keepalive\n\nevent: heartbeat\ndata: {heartbeat}\n\n".encode()),
                        timeout=5.0,
                    )
                    last_ov_signal = time.monotonic()
        except (
            ConnectionResetError,
            BrokenPipeError,
            asyncio.CancelledError,
            TimeoutError,
            OSError,
        ):
            pass
        finally:
            active_streams.pop(close_ev, None)
            if not active_streams:
                media.prune_transient_caches(active_streams_count=0)
            if response.prepared:
                try:
                    await asyncio.wait_for(response.write_eof(), timeout=5.0)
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
        await overview_sampler.close()
        await state.close(app)
        budgets.rows.clear()
        audit.rows.clear()

    async def headers_on_prepare(request, response):
        for name, value in _security_headers().items():
            response.headers.setdefault(name, value)

    app = web.Application(middlewares=[security], client_max_size=32768)
    app.on_response_prepare.append(headers_on_prepare)
    app[KEY] = state
    app.on_startup.append(state.start)
    app.router.add_post("/login/request_code", request_code)
    app.router.add_post("/login/otp", login)
    app.router.add_post("/login/poll", poll)
    app.router.add_post("/api/auth/telegram", telegram_login)
    app.router.add_get("/api/auth/sessions", list_sessions)
    app.router.add_post("/api/auth/revoke", revoke)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(clear)
    app.router.add_get("/api/media/{kind:stream|thumb}/{history_id}", media.telegram)
    app.router.add_get("/api/encode/preview", media.preview)
    app.router.add_get("/api/encode/compare", media.compare)
    app.router.add_post("/api/queue/upload_aux", api.intake.upload_aux)
    app.router.add_post(r"/api/queue/{qid:[0-9a-f]{24}}/reconcile", reconcile_delivery)
    from .health import add_health_routes

    add_health_routes(app)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/api/settings/source-access", source_access)
    app.router.add_get("/api/settings/source-sessions", source_sessions_status)
    app.router.add_post("/api/settings/source-sessions/create", source_sessions_create)
    app.router.add_post("/api/settings/source-sessions/test", source_sessions_test)
    app.router.add_post("/api/settings/source-sessions/renew", source_sessions_renew)
    app.router.add_post("/api/settings/source-sessions/revoke", source_sessions_revoke)
    app.router.add_post("/api/settings/source-sessions/replay", source_sessions_replay)
    app.router.add_get("/api/settings/backup", config_download)
    app.router.add_post("/api/settings/restore", config_restore)
    app.router.add_post("/api/backup/restore", restore)
    app.router.add_get("/api/backup/download", backup_download)
    app.router.add_get("/api/history/export", history_export)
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

        async def asset(request, name=filename, kind=mime):
            body = await asyncio.to_thread((ROOT / name).read_bytes)
            if name in ("index.html", "login.html"):
                from .telegram_webapp import is_enabled

                sdk = b'<script src="https://telegram.org/js/telegram-web-app.js" defer></script>' if is_enabled() else b""
                body = body.replace(b"<!-- telegram-web-app -->", sdk)
            if name == "login.html" and not secret:
                body = re.sub(b"<details>.*?</details>", b"", body, flags=re.DOTALL)
            return web.Response(body=body, content_type=kind, charset="utf-8")

        app.router.add_get(url, asset)

    async def pwa_sw(request):
        body = await asyncio.to_thread((ROOT / "sw.js").read_bytes)
        return web.Response(
            body=body,
            content_type="application/javascript",
            charset="utf-8",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )

    app.router.add_get("/sw.js", pwa_sw)

    for icon_name in ("icon-192.png", "icon-512.png"):

        async def pwa_icon(request, name=icon_name):
            body = await asyncio.to_thread((ROOT / name).read_bytes)
            return web.Response(body=body, content_type="image/png")

        app.router.add_get("/" + icon_name, pwa_icon)

    async def js_module(request):
        rel = request.match_info["module_path"]
        if rel not in JS_MODULES:
            raise web.HTTPNotFound()
        target = (ROOT / "js" / rel).resolve()
        if not target.is_relative_to((ROOT / "js").resolve()):
            raise web.HTTPNotFound()
        body = await asyncio.to_thread(target.read_bytes)
        return web.Response(body=body, content_type="application/javascript", charset="utf-8")

    app.router.add_get("/js/{module_path:.*}", js_module)

    async def wrapped_png(request):
        from bot.utils.wrapped_report import (
            build_wrapped_stats,
            render_wrapped_card_png,
        )

        period = request.query.get("period", "weekly")
        stats = await asyncio.to_thread(build_wrapped_stats, period)
        if request.query.get("hide_filename") == "1" and isinstance(stats.get("top_saving"), dict):
            stats = {**stats, "top_saving": {**stats["top_saving"], "name": "File name hidden"}}
        png = await asyncio.to_thread(render_wrapped_card_png, stats)
        return web.Response(body=png, content_type="image/png")

    async def history_storyboard(request):
        import re as _re

        from bot.utils import history_utils, storyboard

        hid = request.match_info["history_id"]
        if not _re.fullmatch(r"[a-fA-F0-9_-]{4,64}", hid):
            raise web.HTTPBadRequest()
        if not storyboard.is_enabled():
            raise web.HTTPNotFound()
        def _is_known_history_id(target_id: str) -> bool:
            # Membership needs only a stable row view, not daily/lifetime
            # rollups. History appends newest last and typical requests
            # refer to recent results; avoid hashing older rows first.
            records = history_utils.history_records_snapshot()
            for rec in reversed(records):
                if not isinstance(rec, dict):
                    continue
                rid = str(rec.get("history_id") or "").strip() or media.history_id(rec)
                if rid == target_id:
                    return True
            return False

        jpeg = await asyncio.to_thread(storyboard.get_or_render_strip, hid, is_known=_is_known_history_id)
        return web.Response(body=jpeg, content_type="image/jpeg")

    app.router.add_get("/api/wrapped.png", wrapped_png)
    app.router.add_get("/api/history/storyboard/{history_id}", history_storyboard)
    app.router.add_post("/api/history/tags", mutation)

    for name in (
        "overview",
        "analytics",
        "webhooks",
        "alerts",
        "timelines",
        "adaptive",
        "workflows",
        "keys",
        "wrapped",
        "queue",
        "queue/inspect",
        "history",
        "history/tags",
        "presets",
        "autorules",
        "rss",
        "quarantine",
        "ops",
        "ops/host_health",
        "ops/memory",
        "settings",
    ):
        app.router.add_get("/api/" + name, read)
    for path in (
        "webhooks/save",
        "webhooks/test",
        "webhooks/delete",
        "alerts/save",
        "alerts/test",
        "alerts/delete",
        "timelines/replay",
        "adaptive/decide",
        "studio/plan",
        "workflows/save",
        "workflows/delete",
        "workflows/dry_run",
        "keys/create",
        "keys/revoke",
        "encode/pause",
        "encode/resume",
        "encode/cancel",
        "queue/probe_url",
        "queue/sort",
        "queue/dedup",
        "ops/host_health/reset",
        "ops/drain",
        "queue/bulk_remove",
        "queue/bulk",
        "queue/pause",
        "queue/pause_after_current",
        "queue/drain",
        "queue/resume",
        "queue/promote",
        "queue/move",
        "queue/preset",
        "queue/configure",
        "queue/remove",
        "queue/clear_idle",
        "queue/enqueue",
        "queue/enqueue_bulk",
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
        "ops/memory/reclaim",
        "ops/tracemalloc",
        "settings",
        "settings/profile",
        "settings/template-preview",
        "settings/workflow-profiles",
        "settings/nsfw-test",
    ):
        app.router.add_post("/api/" + path, mutation)
    return app
