"""Isolated yt-dlp process. The parent authorizes URLs and TCP destinations over stdio."""

import contextlib
import http.client
import importlib.util
import ipaddress
import json
import math
import os
import queue
import re
import ssl
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

_channel = threading.Lock()
_PROGRESS_INTERVAL = 0.4
_MAX_NO_ALPN_HOSTS = 128
_RANGE_CHUNK_SIZE = 4 * 1024 * 1024
_DEFAULT_BUFFER_SIZE = 262144
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SCRUB_PATTERNS = (
    (
        re.compile(
            r"""(?i)(["'](?:(?:set-)?cookie|(?:proxy-)?authorization|x-(?:api-key|auth|access|session|csrf-token|xsrf-token|website-token)(?:-[a-z0-9]+)*)["']\s*:\s*["'])([^"']*)(["'])"""
        ),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)\b((?:(?:set-)?cookie|(?:proxy-)?authorization|x-(?:api-key|auth|access|session|csrf-token|xsrf-token|website-token)(?:-[a-z0-9]+)*)\s*:\s*)([^\r\n]+)"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{4,}"), r"\1[REDACTED]"),
    (re.compile(r"\b\d{6,14}:[A-Za-z0-9_-]{20,}\b"), "[REDACTED_BOT_TOKEN]"),
    (
        re.compile(
            r"(?i)(?<![a-z0-9_])((?:account[_-]?token|api[_-]?key|access[_-]?token|auth(?:[_-]?token)?|token|secret|password|passwd|session(?:id)?|cookie|sig(?:nature)?|ex|x-amz-signature|x-amz-security-token)\s*[=:]\s*)([^&\s;\"',]+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)(--cookies(?:-from-browser)?)(?:\s*=\s*|\s+)(?!-)([^\s\"']+)"
        ),
        r"\1 [REDACTED]",
    ),
    (re.compile(r"(?i)(https?://[^:\s/@]+:)([^@\s/]+)(@)"), r"\1[REDACTED]\3"),
)
_PROFILE_IE_MARKERS = (
    "user",
    "channel",
    "pagedvideolist",
    "pornstar",
    "model",
    "profile",
    "tab",
    "creator",
    "uploader",
)


def _sanitize_detail(text, *, max_len=300):
    cleaned = _ANSI_ESCAPE_RE.sub("", str(text or ""))
    if not cleaned:
        return ""
    for pat, repl in _SCRUB_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


_active_auth_guard = None


def _send(payload, *, blocking=True):
    line = json.dumps(payload, separators=(",", ":"))
    if not _channel.acquire(blocking=blocking):
        return False
    try:
        print(line, flush=True)
        return True
    finally:
        _channel.release()


def authorize(url):
    with _channel:
        print(json.dumps({"type": "auth", "url": url}), flush=True)
        reply = sys.stdin.readline()
        if reply != "ok\n":
            guard = _active_auth_guard
            if guard is not None:
                guard.mark_revoked()
            raise PermissionError("Destination blocked")


def emit_event(event_type, payload, *, blocking=True):
    return _send({"type": event_type, **payload}, blocking=blocking)


def audit(event, args):
    if event == "socket.connect":
        address = args[1]
        if not isinstance(address, tuple):
            raise PermissionError("Unsupported connection")
        address = ipaddress.ip_address(address[0])
        authorize(
            f"https://[{address}]/" if address.version == 6 else f"https://{address}/"
        )
    elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):
        raise PermissionError("External media helpers disabled")


def _exp_sleep(n):
    try:
        attempt = max(0, int(n) - 1)
    except (TypeError, ValueError):
        attempt = 0
    return min(20.0, float(1 << min(attempt, 5)))


def _effective_short_edge(obj):
    """Return portrait-aware short-edge dimension (`min(w, h)` when both > 0, else `height`)."""
    if not isinstance(obj, dict):
        return 0
    raw_w = obj.get("width") or 0
    raw_h = obj.get("height") or 0
    try:
        w = int(raw_w) if not isinstance(raw_w, bool) else 0
    except (TypeError, ValueError):
        w = 0
    try:
        h = int(raw_h) if not isinstance(raw_h, bool) else 0
    except (TypeError, ValueError):
        h = 0
    if w > 0 and h > 0:
        return min(w, h)
    return h


def _build_format_selector(height):
    if height is None or str(height).strip().lower() in ("", "best", "max", "uncapped", "0"):
        return "bestvideo*+bestaudio/best"
    text = str(height).strip().lower()
    if text.endswith("p") and text[:-1].isdigit():
        text = text[:-1]
    try:
        h = int(text)
    except (TypeError, ValueError):
        return "bestvideo*+bestaudio/best"
    if h <= 0:
        return "bestvideo*+bestaudio/best"
    return f"bestvideo*[height<={h}]+bestaudio/best[height<={h}]/best[height<=?{h}]"


def _classify_kind(info, entry_count):
    ie_hint = " ".join(
        str(info.get(k) or "").lower()
        for k in ("extractor", "extractor_key", "ie_key")
    )
    info_type = str(info.get("_type") or "").lower()
    if any(marker in ie_hint for marker in _PROFILE_IE_MARKERS) and "playlist" not in ie_hint:
        return "profile"
    if info_type in ("playlist", "multi_video") or entry_count > 1:
        return "playlist"
    return "single"


def _entry_sort_key(entry):
    ts = entry.get("timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts) and ts > 0:
        return (1, float(ts))
    ud = str(entry.get("upload_date") or "").strip()
    if len(ud) == 8 and ud.isascii() and ud.isdigit():
        try:
            dt = datetime.strptime(ud, "%Y%m%d").replace(tzinfo=UTC)
            return (1, dt.timestamp())
        except ValueError:
            return (0, 0.0)
    return (0, 0.0)


def _normalize_url_scheme(raw_url):
    """Lowercase only the HTTP(S) scheme prefix while preserving path/query casing and padding."""
    text = str(raw_url or "").strip()
    if "://" not in text:
        return text
    scheme, rest = text.split("://", 1)
    low_scheme = scheme.lower()
    if low_scheme in ("http", "https"):
        return f"{low_scheme}://{rest}"
    return text


_PORNHUB_VK_URL_RE = re.compile(
    r"^(?:https?://(?:[a-zA-Z0-9.-]+\.)?(pornhub(?:premium)?\.(?:com|net|org)))?/?(?:view_video\.php|video/show)\?([^#]*)",
    re.IGNORECASE,
)
_PORNHUB_EMBED_URL_RE = re.compile(
    r"^(?:https?://(?:[a-zA-Z0-9.-]+\.)?(pornhub(?:premium)?\.(?:com|net|org)))?/embed/([A-Za-z0-9]{4,40})/?(?:\?[^#]*)?(?:#.*)?$",
    re.IGNORECASE,
)
_PORNHUB_VK_ID_RE = re.compile(r"^[A-Za-z0-9]{4,40}$")


def _pornhub_canonical_host(raw_host: str | None) -> str:
    cleaned = (raw_host or "pornhub.com").lower().removeprefix("www.")
    if "pornhubpremium." in cleaned:
        m_h = re.search(r"(pornhubpremium\.(?:com|net|org))$", cleaned)
        return m_h.group(1) if m_h else "pornhubpremium.com"
    if "pornhub." in cleaned:
        m_h = re.search(r"(pornhub\.(?:com|net|org))$", cleaned)
        return m_h.group(1) if m_h else "pornhub.com"
    return "pornhub.com"


def _canonicalize_pornhub_entry_url(raw_url):
    text = str(raw_url or "").strip()
    m = _PORNHUB_VK_URL_RE.match(text)
    if m:
        host = _pornhub_canonical_host(m.group(1))
        for key, val in urllib.parse.parse_qsl(m.group(2), keep_blank_values=False):
            if key.lower() == "viewkey":
                vk = val.strip()
                if _PORNHUB_VK_ID_RE.match(vk):
                    return f"https://www.{host}/view_video.php?viewkey={vk}", vk
        return None
    m_emb = _PORNHUB_EMBED_URL_RE.match(text)
    if m_emb:
        host = _pornhub_canonical_host(m_emb.group(1))
        vk = m_emb.group(2).strip()
        if _PORNHUB_VK_ID_RE.match(vk):
            return f"https://www.{host}/view_video.php?viewkey={vk}", vk
    return None


def _normalize_entry(entry, fallback_extractor="", fallback_uploader=""):
    if not isinstance(entry, dict):
        return None
    entry_type = str(entry.get("_type") or "").lower()
    is_flat_entry = entry_type in ("url", "url_transparent")
    if is_flat_entry:
        raw_url = str(entry.get("url") or entry.get("webpage_url") or "").strip()
    else:
        # Full video dicts put expiring signed CDN manifests in `url`; prefer canonical page URL.
        raw_url = str(
            entry.get("webpage_url")
            or entry.get("original_url")
            or entry.get("url")
            or ""
        ).strip()
    raw_url = _normalize_url_scheme(raw_url)
    vid = entry.get("id")
    if isinstance(vid, bool) or isinstance(vid, (dict, list, tuple, set)):
        vid_str = ""
    elif isinstance(vid, float) and not math.isfinite(vid):
        vid_str = ""
    else:
        vid_str = str(vid).strip() if vid is not None else ""
    extractor = str(
        entry.get("extractor")
        or entry.get("extractor_key")
        or entry.get("ie_key")
        or fallback_extractor
        or ""
    ).strip()

    ph_canon = _canonicalize_pornhub_entry_url(raw_url)
    if ph_canon is not None:
        raw_url, vk = ph_canon
        if not vid_str:
            vid_str = vk
        if not extractor or "pornhub" in extractor.lower():
            extractor = "PornHub"
    elif not raw_url and "pornhub" in extractor.lower() and _PORNHUB_VK_ID_RE.match(vid_str):
        raw_url = f"https://www.pornhub.com/view_video.php?viewkey={vid_str}"
        extractor = "PornHub"

    if not raw_url:
        return None
    dur = entry.get("duration")
    if isinstance(dur, bool) or not isinstance(dur, (int, float)) or not math.isfinite(dur) or dur <= 0:
        dur = None
    else:
        dur = float(dur)
    raw_title = entry.get("title")
    title_str = raw_title.strip() if isinstance(raw_title, str) else ""
    item = {
        "url": raw_url,
        "id": vid_str,
        "title": (title_str or vid_str or "Untitled")[:200],
        "duration": dur,
        "uploader": str(
            entry.get("uploader")
            or entry.get("channel")
            or fallback_uploader
            or ""
        ).strip()[:120],
        "extractor": extractor[:80],
    }
    ts = entry.get("timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts) and ts > 0:
        item["timestamp"] = float(ts)
    ud = str(entry.get("upload_date") or "").strip()
    if len(ud) == 8 and ud.isascii() and ud.isdigit():
        item["upload_date"] = ud
    return item


def _build_no_alpn_ssl_context(handler, *, legacy_ssl_support=None):
    """Build a strict TLS context omitting ALPN (avoids edge WAF HTTP 410 rejections on http/1.1 ALPN)."""
    verify = bool(getattr(handler, "verify", True))
    legacy = (
        legacy_ssl_support
        if legacy_ssl_support is not None
        else getattr(handler, "legacy_ssl_support", False)
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = verify
    ctx.verify_mode = ssl.CERT_REQUIRED if verify else ssl.CERT_NONE
    if verify:
        try:
            from yt_dlp.networking._helper import ssl_load_certs

            ssl_load_certs(ctx, use_certifi=not getattr(handler, "prefer_system_certs", False))
        except (ImportError, AttributeError):
            ctx.load_default_certs()
    if legacy:
        ctx.options |= 4  # SSL_OP_LEGACY_SERVER_CONNECT
        ctx.set_ciphers("DEFAULT")
    elif hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        if ssl.OPENSSL_VERSION_INFO >= (1, 1, 1) and not ssl.OPENSSL_VERSION.startswith("LibreSSL"):
            ctx.set_ciphers(
                "@SECLEVEL=2:ECDH+AESGCM:ECDH+CHACHA20:ECDH+AES:DHE+AES:!aNULL:!eNULL:!aDSS:!SHA1:!AESCCM"
            )
    client_cert = getattr(handler, "_client_cert", None) or {}
    if client_cert.get("client_certificate"):
        ctx.load_cert_chain(
            client_cert["client_certificate"],
            keyfile=client_cert.get("client_certificate_key"),
            password=client_cert.get("client_certificate_password"),
        )
    return ctx


def _load_filehost_extractors():
    """Load sibling filehost_extractors.py safely under `python3 -I` isolated mode."""
    mod_path = Path(__file__).with_name("filehost_extractors.py")
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("filehost_extractors", str(mod_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_pornhub_extractor():
    """Load sibling pornhub_extractor.py safely under `python3 -I` isolated mode."""
    mod_path = Path(__file__).with_name("pornhub_extractor.py")
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("pornhub_extractor", str(mod_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_media_registry():
    """Load sibling pure-stdlib media_registry.py safely under `python3 -I` isolated mode."""
    existing = sys.modules.get("media_registry")
    if existing is not None:
        return existing
    mod_path = Path(__file__).with_name("media_registry.py")
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("media_registry", str(mod_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["media_registry"] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop("media_registry", None)
        raise
    return mod


def _load_engine_adapters():
    """Load sibling engine_adapters.py safely under `python3 -I` isolated mode."""
    existing = sys.modules.get("engine_adapters")
    if existing is not None:
        return existing
    mod_path = Path(__file__).with_name("engine_adapters.py")
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("engine_adapters", str(mod_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["engine_adapters"] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop("engine_adapters", None)
        raise
    return mod


def _load_source_session_profile():
    """Load sibling pure-stdlib source_session_profile.py safely under `python3 -I`."""
    existing = sys.modules.get("source_session_profile")
    if existing is not None:
        return existing
    mod_path = Path(__file__).with_name("source_session_profile.py")
    if not mod_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("source_session_profile", str(mod_path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["source_session_profile"] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop("source_session_profile", None)
        raise
    return mod


_SENSITIVE_HEADER_PREFIXES = (
    "x-api-key",
    "x-auth",
    "x-access",
    "x-session",
    "x-csrf",
    "x-xsrf",
    "x-forwarded",
    "ytdl-socks-proxy",
)
_SENSITIVE_HEADERS = frozenset(
    {
        "cookie",
        "cookie2",
        "authorization",
        "proxy-authorization",
        "referer",
        "origin",
    }
)


def _is_sensitive_header_name(name):
    low = str(name or "").strip().lower()
    return low in _SENSITIVE_HEADERS or low.startswith(_SENSITIVE_HEADER_PREFIXES)


class _InertCookieJar:
    """No-op cookie jar that never stores, exposes, or writes cookies."""

    filename = None

    def extract_cookies(self, response, request):
        return

    def add_cookie_header(self, request):
        return

    def set_cookie(self, cookie):
        return

    def set_cookie_if_ok(self, cookie, request):
        return

    def get_cookies_for_url(self, url):
        return []

    def clear(self, domain=None, path=None, name=None):
        return

    def clear_session_cookies(self):
        return

    def save(self, filename=None, ignore_discard=False, ignore_expires=False):
        return

    def load(self, filename=None, ignore_discard=False, ignore_expires=False):
        return

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0


_ALLOWED_AUTH_METHODS = frozenset({"GET", "HEAD"})


class _AuthorizedTransportGuard:
    """Enforces exact-origin, live, non-revoked cookie projection at final dispatch."""

    def __init__(self, profile, profile_mod, *, now_wall=None, now_mono=None):
        self._profile = profile
        self._profile_mod = profile_mod
        self._origin_host = profile.host
        self._origin = f"https://{self._origin_host}"
        nw = time.time() if now_wall is None else float(now_wall)
        nm = time.monotonic() if now_mono is None else float(now_mono)
        remaining = max(0.0, float(profile.expires_at) - nw)
        self._created_mono = nm
        self._expires_mono = nm + remaining
        self._revoked = threading.Event()

    @property
    def origin_host(self):
        return self._origin_host

    @property
    def origin(self):
        return self._origin

    def mark_revoked(self):
        self._revoked.set()
        self._profile = None

    def is_revoked(self):
        return self._revoked.is_set()

    def is_live(self, *, now_wall=None, now_mono=None):
        import math

        if self._revoked.is_set() or self._profile is None:
            return False
        nw = time.time() if now_wall is None else float(now_wall)
        nm = time.monotonic() if now_mono is None else float(now_mono)
        if not (math.isfinite(nw) and math.isfinite(nm)):
            return False
        if nm < self._created_mono or nm >= self._expires_mono:
            return False
        return self._profile.is_live(now=nw)

    def _check_live_or_raise(self, *, now_wall=None, now_mono=None):
        if self._revoked.is_set():
            raise PermissionError("session_revoked")
        if not self.is_live(now_wall=now_wall, now_mono=now_mono):
            raise PermissionError("session_expired")

    def validate_request(self, req):
        """Allow only safe read-only GET/HEAD requests with no request body."""
        if getattr(req, "proxies", None):
            raise PermissionError("unauthorized_source")
        if getattr(req, "data", None) is not None:
            raise PermissionError("unauthorized_source")
        if hasattr(req, "get_method"):
            method = str(req.get_method() or "").strip().upper()
        else:
            raw_method = getattr(req, "method", None)
            method = str(raw_method).strip().upper() if raw_method else "GET"
        if method not in _ALLOWED_AUTH_METHODS:
            raise PermissionError("unauthorized_source")
        hdrs = {}
        for attr in ("unredirected_hdrs", "headers"):
            val = getattr(req, attr, None)
            if isinstance(val, dict) or hasattr(val, "items"):
                hdrs.update(val.items())
        for k, v in hdrs.items():
            low = str(k or "").strip().lower()
            if low == "transfer-encoding":
                raise PermissionError("unauthorized_source")
            if low == "content-length" and str(v or "").strip() not in ("", "0"):
                raise PermissionError("unauthorized_source")
        return method

    def canonical_origin(self, url):
        return self._profile_mod.canonical_https_origin(url)

    def is_exact_origin(self, url):
        return self.canonical_origin(url) == self._origin

    def filter_redirect_headers(self, incoming_headers, *, same_origin):
        """Strip Cookie/Proxy-Auth always, and all sensitive/origin headers cross-origin."""
        clean = {}
        for k, v in (incoming_headers or {}).items():
            low = str(k or "").strip().lower()
            if low in ("cookie", "cookie2", "proxy-authorization", "ytdl-socks-proxy"):
                continue
            if not same_origin and _is_sensitive_header_name(low):
                continue
            if low == "range":
                valid_range = self._profile_mod.parse_byte_range_header(v)
                if valid_range is not None:
                    clean["Range"] = valid_range
                continue
            if not same_origin:
                continue
            if low in ("accept-encoding",):
                clean["Accept-Encoding"] = "identity"
        return clean

    def project_headers(
        self,
        url,
        incoming_headers,
        *,
        host_header,
        connection_value,
        now_wall=None,
        now_mono=None,
    ):
        """Rebuild outbound request headers from scratch at final socket dispatch."""
        nw = time.time() if now_wall is None else float(now_wall)
        nm = time.monotonic() if now_mono is None else float(now_mono)
        self._check_live_or_raise(now_wall=nw, now_mono=nm)
        parsed = urllib.parse.urlsplit(str(url or ""))
        if parsed.scheme.lower() != "https":
            raise PermissionError("unauthorized_source")
        out = {
            "Host": host_header,
            "Connection": connection_value,
            "Accept-Encoding": "identity",
        }
        # Only a strictly validated byte Range is carried over from incoming headers.
        for k, v in (incoming_headers or {}).items():
            if str(k or "").strip().lower() == "range":
                valid_range = self._profile_mod.parse_byte_range_header(v)
                if valid_range is not None:
                    out["Range"] = valid_range
                break
        if self.is_exact_origin(url):
            cookie_val = self._profile.cookie_header_for(url, now=nw)
            if cookie_val:
                out["Cookie"] = cookie_val
        return out


class _KeepAlivePool:
    """Bounded per-thread HTTP/HTTPS keep-alive connection pool with clean teardown."""

    def __init__(self, *, max_per_thread=8, idle_timeout=30.0):
        self._tls = threading.local()
        self._all_lock = threading.Lock()
        self._all_conns = set()
        self._closed = False
        self._max_per_thread = max_per_thread
        self._idle_timeout = idle_timeout

    def _bucket(self):
        bucket = getattr(self._tls, "idle", None)
        if bucket is None:
            bucket = {}
            self._tls.idle = bucket
        return bucket

    def take(self, key):
        with self._all_lock:
            if self._closed:
                return None
        bucket = self._bucket()
        now = time.monotonic()
        entries = bucket.get(key)
        while entries:
            conn, ts = entries.pop()
            with self._all_lock:
                self._all_conns.discard(conn)
            if now - ts <= self._idle_timeout and getattr(conn, "sock", None) is not None:
                return conn
            with contextlib.suppress(OSError):
                conn.close()
        return None

    def put(self, key, conn):
        if getattr(conn, "sock", None) is None:
            with contextlib.suppress(OSError):
                conn.close()
            return
        with self._all_lock:
            if self._closed:
                closed = True
            else:
                closed = False
        if closed:
            with contextlib.suppress(OSError):
                conn.close()
            return
        bucket = self._bucket()
        if sum(len(v) for v in bucket.values()) >= self._max_per_thread:
            with contextlib.suppress(OSError):
                conn.close()
            return
        bucket.setdefault(key, []).append((conn, time.monotonic()))
        with self._all_lock:
            if self._closed:
                self._all_conns.discard(conn)
                late_close = True
            else:
                self._all_conns.add(conn)
                late_close = False
        if late_close:
            with contextlib.suppress(OSError):
                conn.close()

    def close_all(self):
        with self._all_lock:
            self._closed = True
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            with contextlib.suppress(OSError):
                conn.close()


def _make_pooled_response(resp, conn, pool, pool_key, url):
    """Wrap http.client.HTTPResponse in an addinfourl subclass so UrllibRH accepts HTTPError.fp."""
    import urllib.response

    class _PooledHTTPResponse(urllib.response.addinfourl):
        def __init__(self):
            super().__init__(resp, resp.headers, url, resp.status)
            self._resp = resp
            self._conn = conn
            self._pool = pool
            self._pool_key = pool_key
            self._returned = False
            self._eof = False
            self._closed = False
            self.reason = resp.reason
            self.msg = resp.reason

        @property
        def closed(self):
            return self._closed

        def readable(self):
            return True

        def _release(self, *, reuse):
            if self._returned:
                return
            self._returned = True
            self._closed = True
            if hasattr(self, "_closer"):
                self._closer.close_called = True
            pooled_conn = self._conn
            self._conn = None
            with contextlib.suppress(OSError):
                self._resp.close()
            if pooled_conn is None:
                return
            if (
                reuse
                and not getattr(self._resp, "will_close", True)
                and getattr(pooled_conn, "sock", None) is not None
            ):
                self._pool.put(self._pool_key, pooled_conn)
            else:
                with contextlib.suppress(OSError):
                    pooled_conn.close()

        def _is_truncated(self):
            rem = getattr(self._resp, "length", None)
            if type(rem) is int and rem > 0:
                return True
            if getattr(self._resp, "chunked", False) and not self._eof:
                cl = getattr(self._resp, "chunk_left", None)
                if type(cl) is int and cl > 0:
                    return True
            return False

        def read(self, amt=None):
            if self._closed:
                return b""
            if amt == 0:
                return b""
            data = self._resp.read(amt)
            if not data or self._resp.isclosed():
                truncated = self._is_truncated()
                self._eof = not truncated
                self._release(reuse=not truncated)
            return data

        def readline(self, limit=-1):
            if self._closed or limit == 0:
                return b""
            data = self._resp.readline(limit)
            if not data or self._resp.isclosed():
                truncated = self._is_truncated()
                self._eof = not truncated
                self._release(reuse=not truncated)
            return data

        def readinto(self, b):
            if self._closed:
                return 0
            # A zero-byte request is not an EOF observation. In particular,
            # HTTPResponse.readinto on an empty buffer can close its own
            # socket file before the wrapper has consumed any payload.
            with memoryview(b) as view:
                if view.nbytes == 0 and not view.readonly:
                    return 0
            n = self._resp.readinto(b)
            if not n or self._resp.isclosed():
                truncated = self._is_truncated()
                self._eof = not truncated
                self._release(reuse=not truncated)
            return n

        def close(self):
            if self._returned:
                return
            reuse = (self._eof or self.status in (204, 304)) and not self._is_truncated()
            self._release(reuse=reuse)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

    return _PooledHTTPResponse()


def _make_auth_redirect_handler(base_redirect_handler, auth_guard):
    """Build an isolated RedirectHandler subclass enforcing source-authorized rules."""
    from urllib.request import Request as _UrllibRequest

    class _AuthorizedRedirectHandler(base_redirect_handler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            joined = urllib.parse.urljoin(req.full_url, newurl)
            try:
                auth_guard._check_live_or_raise()
                method = auth_guard.validate_request(req)
                authorize(joined)
                parsed = urllib.parse.urlsplit(joined)
                if parsed.scheme.lower() != "https":
                    raise PermissionError("unauthorized_source")
            except BaseException:
                if fp is not None:
                    with contextlib.suppress(OSError, ValueError):
                        fp.close()
                raise
            same_origin = auth_guard.is_exact_origin(joined)
            combined_hdrs = dict(getattr(req, "unredirected_hdrs", {}) or {})
            combined_hdrs.update(dict(getattr(req, "headers", {}) or {}))
            clean_hdrs = auth_guard.filter_redirect_headers(
                combined_hdrs, same_origin=same_origin
            )
            clean_req = _UrllibRequest(
                joined,
                data=None,
                headers=clean_hdrs,
                origin_req_host=getattr(req, "origin_req_host", None),
                unverifiable=True,
                method=method,
            )
            # Call base RedirectHandler with already-scrubbed Request; never forward raw headers or bodies.
            redirected = super().redirect_request(clean_req, fp, code, msg, headers, joined)
            if redirected is not None:
                auth_guard.validate_request(redirected)
            return redirected

    return _AuthorizedRedirectHandler


def _make_keepalive_http_handler(
    base_http_handler,
    create_connection,
    pool,
    *,
    no_alpn=False,
    legacy_ssl=False,
    auth_guard=None,
):
    """Build a yt-dlp HTTPHandler subclass reusing TCP+TLS sockets across fragments/chunks."""
    import urllib.error

    class _KeepAliveHTTPHandler(base_http_handler):
        def _collect_headers(self, req):
            merged = {}
            for k, v in (getattr(req, "unredirected_hdrs", None) or {}).items():
                merged[str(k).title()] = v
            for k, v in (getattr(req, "headers", None) or {}).items():
                tk = str(k).title()
                if tk not in merged:
                    merged[tk] = v
            return merged

        def do_open(self, http_class, req, **http_conn_args):
            if auth_guard is None:
                return super().do_open(http_class, req, **http_conn_args)
            if req.headers.get("Ytdl-socks-proxy") or getattr(req, "_tunnel_host", None):
                raise PermissionError("unauthorized_source")
            method = auth_guard.validate_request(req)
            full_url = req.get_full_url()
            host_port = req.host
            if not host_port:
                raise urllib.error.URLError("no host given")
            raw_headers = self._collect_headers(req)
            headers = auth_guard.project_headers(
                full_url,
                raw_headers,
                host_header=host_port,
                connection_value="close",
            )
            req_timeout = getattr(req, "timeout", None)
            if req_timeout is None:
                import socket as _socket

                req_timeout = _socket._GLOBAL_DEFAULT_TIMEOUT
            conn = http_class(host_port, timeout=req_timeout, **http_conn_args)
            conn._create_connection = create_connection
            if self._source_address is not None:
                conn.source_address = (self._source_address, 0)
            conn.set_debuglevel(self._debuglevel)
            try:
                auth_guard._check_live_or_raise()
                conn.request(
                    method,
                    req.selector,
                    body=None,
                    headers=headers,
                    encode_chunked=False,
                )
                resp = conn.getresponse()
            except BaseException:
                with contextlib.suppress(OSError):
                    conn.close()
                raise
            if getattr(conn, "sock", None) is not None:
                with contextlib.suppress(OSError):
                    conn.sock.close()
                conn.sock = None
            resp.url = full_url
            resp.msg = resp.reason
            return resp

        def _pooled_open(self, conn_factory, req, scheme, *, context=None):
            auth_method = None
            if auth_guard is not None:
                if req.headers.get("Ytdl-socks-proxy") or getattr(req, "_tunnel_host", None):
                    raise PermissionError("unauthorized_source")
                if scheme != "https":
                    raise PermissionError("unauthorized_source")
                auth_method = auth_guard.validate_request(req)
            elif req.headers.get("Ytdl-socks-proxy"):
                return self.do_open(conn_factory, req, **({"context": context} if context else {}))
            host_port = req.host
            if not host_port:
                raise urllib.error.URLError("no host given")
            full_url = req.get_full_url()
            raw_headers = self._collect_headers(req)
            if auth_guard is not None:
                headers = auth_guard.project_headers(
                    full_url,
                    raw_headers,
                    host_header=host_port,
                    connection_value="keep-alive",
                )
            else:
                headers = raw_headers
                headers["Connection"] = "keep-alive"
                headers["Host"] = host_port
            parsed = urllib.parse.urlsplit(full_url)
            hostname = parsed.hostname or host_port
            port = parsed.port or (443 if scheme == "https" else 80)
            pool_key = (scheme, hostname.lower(), port, bool(no_alpn), bool(legacy_ssl))
            method = auth_method if auth_guard is not None else req.get_method()
            data = None if auth_guard is not None else req.data
            encode_chunked = False if auth_guard is not None else req.has_header("Transfer-encoding")
            can_retry = method in ("GET", "HEAD", "OPTIONS") and data is None

            for attempt in range(2):
                if auth_guard is not None:
                    headers = auth_guard.project_headers(
                        full_url,
                        raw_headers,
                        host_header=host_port,
                        connection_value="keep-alive",
                    )
                conn = pool.take(pool_key)
                reused = conn is not None
                if conn is None:
                    conn = conn_factory(host_port, timeout=req.timeout)
                    conn._create_connection = create_connection
                    if self._source_address is not None:
                        conn.source_address = (self._source_address, 0)
                try:
                    if auth_guard is not None:
                        auth_guard._check_live_or_raise()
                    conn.request(
                        method,
                        req.selector,
                        body=data,
                        headers=headers,
                        encode_chunked=encode_chunked,
                    )
                    resp = conn.getresponse()
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    ConnectionResetError,
                    BrokenPipeError,
                ) as exc:
                    with contextlib.suppress(OSError):
                        conn.close()
                    if reused and can_retry and attempt == 0:
                        continue
                    raise urllib.error.URLError(exc) from exc
                except PermissionError:
                    with contextlib.suppress(OSError):
                        conn.close()
                    raise
                except OSError as exc:
                    with contextlib.suppress(OSError):
                        conn.close()
                    if isinstance(exc, PermissionError):
                        raise
                    raise urllib.error.URLError(exc) from exc
                except http.client.HTTPException as exc:
                    with contextlib.suppress(OSError):
                        conn.close()
                    raise urllib.error.URLError(exc) from exc

                wrapped = _make_pooled_response(resp, conn, pool, pool_key, full_url)
                if method == "HEAD" or resp.status in (204, 304):
                    wrapped._eof = True
                return wrapped
            raise urllib.error.URLError("Keep-alive retry exhausted")

        def http_open(self, req):
            if auth_guard is not None:
                raise PermissionError("unauthorized_source")
            if req.headers.get("Ytdl-socks-proxy"):
                return super().http_open(req)
            return self._pooled_open(http.client.HTTPConnection, req, "http")

        def https_open(self, req):
            if req.headers.get("Ytdl-socks-proxy"):
                if auth_guard is not None:
                    raise PermissionError("unauthorized_source")
                return super().https_open(req)
            ctx = self._context
            return self._pooled_open(
                lambda h, timeout=None: http.client.HTTPSConnection(h, timeout=timeout, context=ctx),
                req,
                "https",
                context=ctx,
            )

    return _KeepAliveHTTPHandler


def _parse_content_range_total(header_val):
    """Extract total byte length from `Content-Range: bytes <start>-<end>/<total>`."""
    m = re.match(r"^bytes\s+(\d{1,18})-(\d{1,18})/(\d{1,18})$", str(header_val or "").strip(), re.IGNORECASE)
    if not m:
        return None
    start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if total <= 0 or end < start or end >= total:
        return None
    return start, end, total


def _make_no_alpn_urllib_rh(UrllibRH, *, auth_guard=None):
    """Wrap UrllibRH with keep-alive pooling and HTTP 410 retry without ALPN http/1.1."""
    if not (hasattr(UrllibRH, "_make_sslcontext") and hasattr(UrllibRH, "_send")):
        if auth_guard is not None:
            raise PermissionError("unauthorized_source")
        return UrllibRH
    try:
        from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    except ImportError:
        if auth_guard is not None:
            raise PermissionError("unauthorized_source") from None
        return UrllibRH

    real_urllib_rh = None
    with contextlib.suppress(ImportError):
        from yt_dlp.networking import _urllib as _ydl_urllib_mod

        real_urllib_rh = _ydl_urllib_mod.UrllibRH

    class _NoAlpnRetryUrllibRH(UrllibRH):
        RH_KEY = getattr(UrllibRH, "RH_KEY", "Urllib")
        RH_NAME = getattr(UrllibRH, "RH_NAME", "urllib")

        def __init__(self, *args, **kwargs):
            if auth_guard is not None:
                kwargs["verify"] = True
                kwargs["legacy_ssl_support"] = False
                kwargs["enable_file_urls"] = False
                kwargs["proxies"] = {}
                kwargs["headers"] = {}
                kwargs["cookiejar"] = _InertCookieJar()
            super().__init__(*args, **kwargs)
            self._tls = threading.local()
            self._state_lock = threading.Lock()
            self._no_alpn_hosts = {}
            self._conn_pool = _KeepAlivePool()

        def _host_needs_no_alpn(self, host):
            if not host:
                return False
            with self._state_lock:
                return host in self._no_alpn_hosts

        def _remember_no_alpn_host(self, host):
            if not host:
                return
            with self._state_lock:
                if host in self._no_alpn_hosts:
                    return
                if len(self._no_alpn_hosts) >= _MAX_NO_ALPN_HOSTS:
                    oldest = next(iter(self._no_alpn_hosts))
                    self._no_alpn_hosts.pop(oldest, None)
                self._no_alpn_hosts[host] = True

        def _make_sslcontext(self, legacy_ssl_support=None):
            if auth_guard is not None:
                self.verify = True
                self.legacy_ssl_support = False
                legacy_ssl_support = False
            if getattr(self._tls, "build_no_alpn", False):
                return _build_no_alpn_ssl_context(
                    self, legacy_ssl_support=legacy_ssl_support
                )
            ctx = super()._make_sslcontext(legacy_ssl_support=legacy_ssl_support)
            if auth_guard is not None:
                ctx.check_hostname = True
                ctx.verify_mode = ssl.CERT_REQUIRED
                if hasattr(ssl, "TLSVersion"):
                    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            return ctx

        def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None, no_alpn=False):
            prev = getattr(self._tls, "build_no_alpn", False)
            self._tls.build_no_alpn = bool(no_alpn)
            try:
                has_proxy = isinstance(proxies, dict) and any(v for v in proxies.values())
                if auth_guard is not None:
                    if has_proxy:
                        raise PermissionError("unauthorized_source")
                    if real_urllib_rh is None or not issubclass(UrllibRH, real_urllib_rh):
                        raise PermissionError("unauthorized_source")
                    import urllib.request

                    from yt_dlp.networking._helper import create_connection
                    from yt_dlp.networking._urllib import (
                        HTTPDefaultErrorHandler,
                        HTTPErrorProcessor,
                        HTTPHandler,
                        RedirectHandler,
                    )

                    ka_cls = _make_keepalive_http_handler(
                        HTTPHandler,
                        create_connection,
                        self._conn_pool,
                        no_alpn=no_alpn,
                        legacy_ssl=False,
                        auth_guard=auth_guard,
                    )
                    auth_redir_cls = _make_auth_redirect_handler(RedirectHandler, auth_guard)
                    opener = urllib.request.OpenerDirector()
                    # Omit HTTPCookieProcessor, ProxyHandler, DataHandler, FTPHandler,
                    # FileHandler, and UnknownHandler in source-authorized mode.
                    handlers = [
                        ka_cls(
                            debuglevel=0,
                            context=self._make_sslcontext(legacy_ssl_support=False),
                            source_address=self.source_address,
                        ),
                        HTTPDefaultErrorHandler(),
                        HTTPErrorProcessor(),
                        auth_redir_cls(),
                    ]
                    for handler in handlers:
                        opener.add_handler(handler)
                    opener.addheaders = []
                    return opener
                if real_urllib_rh is not None and issubclass(UrllibRH, real_urllib_rh) and not has_proxy:
                    import urllib.request

                    from yt_dlp.networking._helper import create_connection
                    from yt_dlp.networking._urllib import (
                        FileHandler,
                        HTTPCookieProcessor,
                        HTTPDefaultErrorHandler,
                        HTTPErrorProcessor,
                        HTTPHandler,
                        ProxyHandler,
                        RedirectHandler,
                    )

                    ka_cls = _make_keepalive_http_handler(
                        HTTPHandler,
                        create_connection,
                        self._conn_pool,
                        no_alpn=no_alpn,
                        legacy_ssl=bool(legacy_ssl_support),
                    )
                    opener = urllib.request.OpenerDirector()
                    handlers = [
                        ProxyHandler(proxies),
                        ka_cls(
                            debuglevel=int(bool(self.verbose)),
                            context=self._make_sslcontext(legacy_ssl_support=legacy_ssl_support),
                            source_address=self.source_address,
                        ),
                        HTTPCookieProcessor(cookiejar),
                        HTTPDefaultErrorHandler(),
                        HTTPErrorProcessor(),
                        RedirectHandler(),
                    ]
                    if self.enable_file_urls:
                        handlers.append(FileHandler())
                    for handler in handlers:
                        opener.add_handler(handler)
                    opener.addheaders = []
                    return opener
                return super()._create_instance(
                    proxies=proxies,
                    cookiejar=cookiejar,
                    legacy_ssl_support=legacy_ssl_support,
                )
            finally:
                self._tls.build_no_alpn = prev

        def _clear_instances(self):
            self._conn_pool.close_all()
            if hasattr(super(), "_clear_instances"):
                super()._clear_instances()

        def close(self):
            self._clear_instances()
            if hasattr(super(), "close"):
                super().close()

        def _get_cookiejar(self, request):
            if auth_guard is not None:
                return _InertCookieJar()
            return super()._get_cookiejar(request)

        def _get_instance(self, **kwargs):
            kwargs["no_alpn"] = bool(getattr(self._tls, "no_alpn", False))
            if auth_guard is not None:
                kwargs["proxies"] = {}
                kwargs["cookiejar"] = _InertCookieJar()
                kwargs["legacy_ssl_support"] = False
            with self._state_lock:
                return super()._get_instance(**kwargs)

        def _send(self, request):
            url = str(getattr(request, "url", "") or "")
            is_https = url.lower().startswith("https://")
            if auth_guard is not None:
                auth_guard._check_live_or_raise()
                if not is_https:
                    raise PermissionError("unauthorized_source")
                req_proxies = getattr(request, "proxies", None)
                if isinstance(req_proxies, dict) and any(v for v in req_proxies.values()):
                    raise PermissionError("unauthorized_source")
                if getattr(request, "extensions", None):
                    request.extensions.pop("legacy_ssl", None)
                    request.extensions.pop("cookiejar", None)
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
            method = str(getattr(request, "method", "GET") or "GET").upper()
            can_retry = (
                is_https
                and method in ("GET", "HEAD", "OPTIONS")
                and getattr(request, "data", None) is None
                and auth_guard is None
            )
            if is_https and self._host_needs_no_alpn(host):
                prev = getattr(self._tls, "no_alpn", False)
                self._tls.no_alpn = True
                try:
                    return super()._send(request)
                finally:
                    self._tls.no_alpn = prev
            try:
                return super()._send(request)
            except YdlHTTPError as err:
                if not can_retry or getattr(err, "status", None) != 410:
                    raise
                resp = getattr(err, "response", None)
                if resp is not None:
                    with contextlib.suppress(OSError, ValueError):
                        resp.close()
                prev = getattr(self._tls, "no_alpn", False)
                self._tls.no_alpn = True
                try:
                    res = super()._send(request)
                except YdlHTTPError as retry_err:
                    if getattr(retry_err, "status", None) != 410:
                        self._remember_no_alpn_host(host)
                    raise
                else:
                    self._remember_no_alpn_host(host)
                    return res
                finally:
                    self._tls.no_alpn = prev

    return _NoAlpnRetryUrllibRH


def _unwrap_permission_error(exc):
    """Return an underlying PermissionError wrapped by yt-dlp/urllib exceptions, if any."""
    seen = set()
    cur = exc
    for _ in range(6):
        if cur is None or id(cur) in seen:
            return None
        seen.add(id(cur))
        if isinstance(cur, PermissionError):
            return cur
        nxt = getattr(cur, "cause", None) or getattr(cur, "reason", None) or cur.__cause__ or cur.__context__
        cur = nxt if isinstance(nxt, BaseException) else None
    return None


def _parse_retry_after_header(headers, *, max_s=3600.0):
    if not headers:
        return None
    raw = None
    if hasattr(headers, "get"):
        raw = headers.get("Retry-After")
        if raw is None:
            raw = headers.get("retry-after")
    if raw is None and hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                raw = v
                break
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        secs = float(text)
    except ValueError:
        import datetime
        import email.utils

        try:
            dt = email.utils.parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.UTC)
            secs = dt.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    if secs != secs or secs in (float("inf"), float("-inf")) or secs <= 0.0:
        return None
    return min(max_s, secs)


def _same_url_origin(url_a: str, url_b: str) -> bool:
    pa = urllib.parse.urlsplit(str(url_a or ""))
    pb = urllib.parse.urlsplit(str(url_b or ""))
    default_a = 443 if pa.scheme.lower() == "https" else 80
    default_b = 443 if pb.scheme.lower() == "https" else 80
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and (pa.hostname or "").lower() == (pb.hostname or "").lower()
        and (pa.port or default_a) == (pb.port or default_b)
    )


_PUBLIC_CROSS_ORIGIN_STRIP_EXACT = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "cookie2",
        "referer",
        "origin",
        "host",
        "connection",
        "content-length",
        "transfer-encoding",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "upgrade",
        "x-api-key",
        "x-csrf-token",
        "x-xsrf-token",
        "x-website-token",
    }
)
_PUBLIC_CROSS_ORIGIN_STRIP_PREFIXES = ("x-auth-", "x-access-", "x-session-", "x-csrf-", "x-xsrf-")
# Explicit source integration only: a guessed last-two-label public suffix
# is not a trustworthy same-site boundary (e.g. unrelated hosted tenants).
_PUBLIC_REFERER_SITE_ROOTS = frozenset({"freepornvideos.xxx"})
_SIGNED_URL_SIG_KEYS = frozenset(
    {
        "x-amz-signature",
        "signature",
        "sig",
        "hash",
        "token",
        "hmac",
        "md5",
        "st",
        "h",
        "s",
        "key-pair-id",
        "policy",
    }
)
_SIGNED_URL_EXP_KEYS = frozenset({"expires", "exp", "validto", "e", "ttl_exp"})


def _is_same_site_https_redirect(source_url: str, target_url: str) -> bool:
    """Only explicitly reviewed public source-site roots may retain an origin Referer."""
    try:
        pa = urllib.parse.urlsplit(str(source_url or ""))
        pb = urllib.parse.urlsplit(str(target_url or ""))
        if pa.scheme.lower() != "https" or pb.scheme.lower() != "https":
            return False
        if pa.port not in (None, 443) or pb.port not in (None, 443):
            return False
        if any(x is not None for x in (pa.username, pa.password, pb.username, pb.password)):
            return False
        sa, sb = (p.hostname or "" for p in (pa, pb))
        return any((sa == root or sa.endswith("." + root)) and (sb == root or sb.endswith("." + root))
                   for root in _PUBLIC_REFERER_SITE_ROOTS)
    except ValueError:
        return False


def _strip_public_cross_origin_headers(headers: dict) -> dict:
    out = {}
    for k, v in (headers or {}).items():
        kl = str(k or "").strip().lower()
        if not kl or kl in _PUBLIC_CROSS_ORIGIN_STRIP_EXACT or kl.startswith(_PUBLIC_CROSS_ORIGIN_STRIP_PREFIXES):
            continue
        out[k] = v
    return out


def _prepare_public_redirect_headers(headers: dict, source_url: str, target_url: str) -> dict:
    """Strip sensitive/Host/hop-by-hop headers cross-origin; allow origin-only Referer on same-site HTTPS."""
    cleaned = _strip_public_cross_origin_headers(headers)
    referer = next((v for k, v in (headers or {}).items() if str(k).lower() == "referer"), "")
    try:
        ref_str = str(referer)
        valid_referer = _same_url_origin(source_url, ref_str) or _is_same_site_https_redirect(
            ref_str, source_url
        )
    except ValueError:
        valid_referer = False
    if _is_same_site_https_redirect(source_url, target_url) and valid_referer:
        src_host = (urllib.parse.urlsplit(str(source_url or "")).hostname or "").lower()
        if src_host:
            cleaned["Referer"] = f"https://{src_host}/"
    return cleaned


def _reject_non_video_content_type(ctype: str) -> None:
    ct = str(ctype or "").lower().split(";", 1)[0].strip()
    if ct.startswith(("text/html", "application/xhtml+xml")):
        raise ValueError("Server returned an HTML/challenge page instead of a playable video")
    if ct.startswith("image/"):
        raise ValueError("Server returned an image or non-video payload instead of a playable video")
    if ct in ("application/json", "text/plain", "text/xml", "application/xml") or ct.endswith("+json"):
        raise ValueError("Server returned a JSON/text error payload instead of a playable video")


def _reject_non_video_magic_bytes(head: bytes) -> None:
    if not head:
        return
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")) or (
        len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    ):
        raise ValueError("Server returned an image or non-video payload instead of a playable video")
    stripped = head.lstrip()[:512].lower()
    if stripped.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<script", b"<?xml", b"<error", b"<svg")):
        raise ValueError("Server returned an HTML/challenge page instead of a playable video")
    # Plain-text challenge banners must begin the payload. Searching inside
    # arbitrary binary bytes falsely rejects valid MP4 free/metadata boxes.
    if stripped.startswith((b"just a moment", b"attention required")):
        raise ValueError("Server returned an HTML/challenge page instead of a playable video")
    if stripped.startswith(b"{") and any(
        tok in stripped for tok in (b'"error"', b'"message"', b'"status"', b'"detail"')
    ):
        raise ValueError("Server returned a JSON/text error payload instead of a playable video")


def _signed_url_is_expired(url: str, *, now_wall: float | None = None) -> bool:
    """Return True only when a signed URL carries a signature param AND a verified past expiry timestamp."""
    if not url or "?" not in url:
        return False
    now = time.time() if now_wall is None else float(now_wall)
    parsed = urllib.parse.urlsplit(str(url))
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    if not pairs:
        return False
    params = {k.strip().lower(): v.strip() for k, v in pairs if k and k.strip()}
    if not (set(params) & _SIGNED_URL_SIG_KEYS):
        return False
    amz_date = params.get("x-amz-date", "")
    amz_exp = params.get("x-amz-expires", "")
    if amz_date and amz_exp.isdigit():
        try:
            from datetime import UTC, datetime

            dt = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            exp_s = int(amz_exp)
            if 0 < exp_s <= 31_536_000 and (dt.timestamp() + exp_s) < now:
                return True
        except (ValueError, OverflowError):
            pass
    for key in _SIGNED_URL_EXP_KEYS:
        raw_val = params.get(key, "")
        if raw_val.isdigit():
            ts = int(raw_val)
            if 1_000_000_000 <= ts <= 4_102_444_800 and ts < now:
                return True
    return False


def _inspect_http_403_evidence(
    exc: BaseException,
    *,
    media_url: str = "",
    now_wall: float | None = None,
    range_probe: bool = False,
) -> str:
    """Inspect bounded HTTP 403 response evidence; never trust a pre-redirect media_url."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    resp_obj = None
    for _ in range(6):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        cached = getattr(cur, "enc_http_403_evidence", None)
        if isinstance(cached, str):
            return cached
        cand_resp = getattr(cur, "response", None)
        cand_status = getattr(cur, "status", None)
        if cand_status is None and cand_resp is not None:
            cand_status = getattr(cand_resp, "status", None)
        if cand_resp is not None and cand_status == 403:
            resp_obj = cand_resp
            break
        info = getattr(cur, "exc_info", None)
        nxt = (
            (info[1] if isinstance(info, tuple) and len(info) > 1 else None)
            or getattr(cur, "cause", None)
            or cur.__cause__
            or cur.__context__
        )
        cur = nxt if isinstance(nxt, BaseException) else None

    body_low = ""
    cf_mitigated = ""
    accept_ranges = ""
    failed_url = ""
    if resp_obj is not None:
        try:
            failed_url = str(getattr(resp_obj, "url", "") or "")
            hdrs = getattr(resp_obj, "headers", None)
            if hdrs is not None and hasattr(hdrs, "get"):
                cf_mitigated = str(hdrs.get("cf-mitigated") or hdrs.get("CF-Mitigated") or "").strip().lower()
                accept_ranges = str(hdrs.get("Accept-Ranges") or hdrs.get("accept-ranges") or "").strip().lower()
            elif hdrs is not None and hasattr(hdrs, "items"):
                for hk, hv in hdrs.items():
                    hkl = str(hk).lower()
                    if hkl == "cf-mitigated":
                        cf_mitigated = str(hv or "").strip().lower()
                    elif hkl == "accept-ranges":
                        accept_ranges = str(hv or "").strip().lower()
                    if cf_mitigated and accept_ranges:
                        break
            read_fn = getattr(resp_obj, "read", None)
            if callable(read_fn):
                raw_chunk = read_fn(4096)
                if isinstance(raw_chunk, (bytes, bytearray)):
                    body_low = bytes(raw_chunk[:4096]).decode("utf-8", errors="ignore").lower()
        except Exception:  # optional bounded evidence, never masks original HTTP error
            body_low = ""
        finally:
            close_fn = getattr(resp_obj, "close", None)
            if callable(close_fn):
                with contextlib.suppress(OSError, ValueError):
                    close_fn()

    if cf_mitigated == "challenge" or any(
        tok in body_low
        for tok in ("cf-challenge", "just a moment", "attention required", "verify you are human", "turnstile")
    ):
        return "http_403_challenge"
    if "nosuchkey" in body_low:
        return "http_403_nosuchkey"
    if any(
        tok in body_low
        for tok in ("session expired", "session has expired", "auth token expired", "oauth token expired")
    ):
        return "http_403_session_expired"
    if any(
        tok in body_low
        for tok in (
            "request has expired",
            "signature expired",
            "expired signature",
            "signature has expired",
            "presigned url expired",
            "url signature expired",
        )
    ):
        return "http_403_signed_url_expired"
    # A stale pre-redirect URL is not evidence about the actual denied request.
    if failed_url and _signed_url_is_expired(failed_url, now_wall=now_wall):
        return "http_403_signed_url_expired"
    if range_probe and accept_ranges == "none" and body_low.strip() in (
        "range requests are not supported", "range requests not supported", "range not supported",
    ):
        return "http_403_range_unsupported"
    return ""


def _download_ranged_http(
    ydl,
    name,
    info,
    *,
    range_connections,
    threshold_bytes,
    buffer_size,
    reserve,
    chunk_size=_RANGE_CHUNK_SIZE,
):
    """Download a large direct HTTP(S) file using bounded parallel byte-range workers writing via os.pwrite.

    Returns (True, True) on success, or None to fall back gracefully to single-stream HttpFD.
    Raises PermissionError immediately on SSRF blocks and OSError on low disk headroom.
    """
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    from yt_dlp.networking.exceptions import IncompleteRead, TransportError
    from yt_dlp.utils import DownloadError

    def range_denial(err):
        # The provider must explicitly describe unsupported Range semantics.
        # A generic 403, a challenge or an auth denial is terminal; no second GET.
        hint = _inspect_http_403_evidence(err, range_probe=True) if auth_guard is None else ""
        if auth_guard is not None:
            resp = getattr(err, "response", None)
            if resp is not None:
                with contextlib.suppress(OSError, ValueError):
                    resp.close()
        err.enc_http_403_evidence = hint
        if hint == "http_403_range_unsupported":
            return None
        return DownloadError("HTTP Error 403: Forbidden", exc_info=(type(err), err, None))

    url = str(info.get("url") or "")
    if not url.lower().startswith(("http://", "https://")):
        return None
    auth_guard = getattr(ydl, "_auth_guard", None)
    if auth_guard is not None:
        auth_guard._check_live_or_raise()
        req_headers = {}
    else:
        req_headers = dict(info.get("http_headers") or {})
        if info.get("http_headers") is None and hasattr(ydl, "_calc_headers"):
            req_headers = dict(ydl._calc_headers(info))

    probe_headers = {**req_headers, "Range": "bytes=0-0"}
    try:
        probe = ydl.urlopen(Request(url, headers=probe_headers))
    except PermissionError:
        raise
    except YdlHTTPError as err:
        resp = getattr(err, "response", None)
        status = getattr(err, "status", None)
        if status in (429, 503):
            ra_parsed = _parse_retry_after_header(getattr(resp, "headers", None) if resp is not None else None)
            if ra_parsed is not None and ra_parsed > 15.0:
                if resp is not None:
                    with contextlib.suppress(OSError, ValueError):
                        resp.close()
                reason = "Too Many Requests" if status == 429 else "Service Unavailable"
                raise DownloadError(f"HTTP Error {status}: {reason}", exc_info=(type(err), err, None)) from err
            ra_s = ra_parsed if ra_parsed is not None else 1.5
            ydl._last_ranged_throttled = True
            time.sleep(min(5.0, max(0.0, ra_s)))
        elif status == 403:
            denial = range_denial(err)
            if denial is not None:
                raise denial from err
            ydl._last_ranged_rejected = True
            return None
        elif status in (405, 416, 501):
            ydl._last_ranged_rejected = True
        if resp is not None:
            with contextlib.suppress(OSError, ValueError):
                resp.close()
        return None
    except (OSError, http.client.HTTPException, TransportError) as exc:
        perm = _unwrap_permission_error(exc)
        if perm is not None:
            raise perm from exc
        return None

    try:
        ctype = str(probe.headers.get("Content-Type") or "").lower()
        _reject_non_video_content_type(ctype)
        if getattr(probe, "status", None) != 206:
            return None
        probe_ce = str(probe.headers.get("Content-Encoding") or "").strip().lower()
        if probe_ce and probe_ce != "identity":
            return None
        probe_etag = str(probe.headers.get("ETag") or "").strip()
        probe_lm = str(probe.headers.get("Last-Modified") or "").strip()
        strong_probe_etag = bool(probe_etag and not probe_etag.startswith("W/"))
        if_range = probe_etag if strong_probe_etag else probe_lm
        parsed_range = _parse_content_range_total(probe.headers.get("Content-Range"))
        if parsed_range is None:
            return None
        start_b, end_b, total = parsed_range
        if start_b != 0 or end_b != 0 or total < threshold_bytes:
            return None
        final_url = str(getattr(probe, "url", None) or url)
        if auth_guard is None and not _same_url_origin(url, final_url):
            req_headers = _prepare_public_redirect_headers(req_headers, url, final_url)
        # Drain the 1-byte probe body so the keep-alive socket returns cleanly to the pool.
        with contextlib.suppress(OSError, TransportError):
            probe.read(64)
    finally:
        with contextlib.suppress(OSError, ValueError):
            probe.close()

    disk = os.statvfs(".")
    if disk.f_bavail * disk.f_frsize <= reserve + max(1 << 20, total):
        raise OSError("Insufficient disk headroom")

    parent_dir = os.path.dirname(name)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = f"{name}.part"
    num_workers = min(range_connections, max(2, (total + chunk_size - 1) // chunk_size))
    slice_size = max(chunk_size, (total + num_workers - 1) // num_workers)
    work_q = queue.Queue()
    offset = 0
    while offset < total:
        end = min(total - 1, offset + slice_size - 1)
        work_q.put((offset, end))
        offset = end + 1

    state_lock = threading.Lock()
    hook_lock = threading.Lock()
    bytes_written = [0]
    last_disk_check = [0]
    last_emitted = [0]
    retry_after = [None]
    t0 = time.monotonic()
    abort_event = threading.Event()
    fallback_event = threading.Event()
    throttled_event = threading.Event()
    rejected_event = threading.Event()
    fatal_error = [None]
    hooks = list(getattr(ydl, "_progress_hooks", ()))

    def _emit_hooks(payload, done_now=None):
        with hook_lock:
            if done_now is not None:
                if done_now < last_emitted[0]:
                    return
                last_emitted[0] = done_now
            for hook in hooks:
                hook(payload)

    def _record_fatal(exc):
        with state_lock:
            if fatal_error[0] is None:
                fatal_error[0] = exc
        abort_event.set()

    fd = os.open(tmp_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    succeeded = False
    try:
        def _worker():
            while not abort_event.is_set():
                try:
                    start, end = work_q.get_nowait()
                except queue.Empty:
                    return
                pos = start
                head_buf = bytearray()
                head_checked = start != 0
                for attempt in range(4):
                    if abort_event.is_set():
                        return
                    if auth_guard is not None:
                        try:
                            auth_guard._check_live_or_raise()
                        except PermissionError as exc:
                            _record_fatal(exc)
                            return
                    hdrs = {**req_headers, "Range": f"bytes={pos}-{end}"}
                    if if_range:
                        hdrs["If-Range"] = if_range
                    resp = None
                    try:
                        resp = ydl.urlopen(Request(final_url, headers=hdrs))
                        if getattr(resp, "status", None) in (429, 503):
                            r_status = getattr(resp, "status", None)
                            val = _parse_retry_after_header(getattr(resp, "headers", None))
                            if val is not None and val > 15.0:
                                err_obj = YdlHTTPError(resp)
                                reason = "Too Many Requests" if r_status == 429 else "Service Unavailable"
                                _record_fatal(
                                    DownloadError(
                                        f"HTTP Error {r_status}: {reason}",
                                        exc_info=(type(err_obj), err_obj, None),
                                    )
                                )
                                return
                            if val is not None:
                                with state_lock:
                                    retry_after[0] = val if retry_after[0] is None else max(retry_after[0], val)
                            throttled_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        if getattr(resp, "status", None) != 206:
                            rejected_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        _reject_non_video_content_type(str(resp.headers.get("Content-Type") or ""))
                        slice_ce = str(resp.headers.get("Content-Encoding") or "").strip().lower()
                        slice_etag = str(resp.headers.get("ETag") or "").strip()
                        slice_lm = str(resp.headers.get("Last-Modified") or "").strip()
                        if (
                            (slice_ce and slice_ce != "identity")
                            # A server can return 206 even when it ignores If-Range.
                            # If the probe supplied the chosen validator, every
                            # slice must independently echo it before assembly.
                            or (strong_probe_etag and slice_etag != probe_etag)
                            or (not strong_probe_etag and probe_lm and slice_lm != probe_lm)
                            # Weak tags cannot prove byte equality but an explicit
                            # discrepancy still rejects the split download.
                            or (probe_etag and slice_etag and slice_etag != probe_etag)
                        ):
                            rejected_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        cr = _parse_content_range_total(resp.headers.get("Content-Range"))
                        if cr is None or cr[0] != pos or cr[1] < pos or cr[1] > end or cr[2] != total:
                            rejected_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        slice_end = cr[1]
                        while pos <= slice_end and not abort_event.is_set():
                            want = min(buffer_size, slice_end - pos + 1)
                            data = resp.read(want)
                            if not data:
                                break
                            if not head_checked:
                                need = 512 - len(head_buf)
                                if need > 0:
                                    head_buf.extend(data[:need])
                                _reject_non_video_magic_bytes(bytes(head_buf))
                                if len(head_buf) >= 512:
                                    head_checked = True
                            mv = memoryview(data)
                            w_off = 0
                            while w_off < len(mv):
                                n = os.pwrite(fd, mv[w_off:], pos + w_off)
                                if n <= 0:
                                    raise OSError("Short write to download file")
                                w_off += n
                            pos += w_off
                            with state_lock:
                                bytes_written[0] += w_off
                                done_now = bytes_written[0]
                                need_disk_check = (done_now - last_disk_check[0]) >= (4 << 20)
                                if need_disk_check:
                                    last_disk_check[0] = done_now
                            if need_disk_check:
                                st = os.statvfs(".")
                                rem = max(0, total - done_now)
                                if st.f_bavail * st.f_frsize <= reserve + max(1 << 20, rem):
                                    raise OSError("Insufficient disk headroom")
                            elapsed = max(0.001, time.monotonic() - t0)
                            speed = done_now / elapsed
                            eta = int(max(0, total - done_now) / speed) if speed > 0 else None
                            _emit_hooks(
                                {
                                    "status": "downloading",
                                    "filename": name,
                                    "tmpfilename": tmp_path,
                                    "downloaded_bytes": done_now,
                                    "total_bytes": total,
                                    "speed": speed,
                                    "eta": eta,
                                    "download_mode": f"ranged-{num_workers}",
                                    "info_dict": info,
                                },
                                done_now=done_now,
                            )
                        if not head_checked and head_buf:
                            _reject_non_video_magic_bytes(bytes(head_buf))
                            head_checked = True
                        if abort_event.is_set():
                            return
                        if pos > end:
                            break
                        if attempt >= 3:
                            fallback_event.set()
                            abort_event.set()
                            return
                    except (PermissionError, ValueError) as exc:
                        _record_fatal(exc)
                        return
                    except YdlHTTPError as err:
                        if getattr(err, "status", None) == 403:
                            denial = range_denial(err)
                            if denial is not None:
                                _record_fatal(denial)
                                return
                            rejected_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        err_resp = getattr(err, "response", None)
                        err_hdrs = None
                        if err_resp is not None:
                            err_hdrs = getattr(err_resp, "headers", None)
                            with contextlib.suppress(OSError, ValueError):
                                err_resp.close()
                        status = getattr(err, "status", None)
                        if status in (429, 503):
                            val = _parse_retry_after_header(err_hdrs)
                            if val is not None and val > 15.0:
                                reason = "Too Many Requests" if status == 429 else "Service Unavailable"
                                _record_fatal(
                                    DownloadError(
                                        f"HTTP Error {status}: {reason}",
                                        exc_info=(type(err), err, None),
                                    )
                                )
                                return
                            if val is not None:
                                with state_lock:
                                    retry_after[0] = val if retry_after[0] is None else max(retry_after[0], val)
                            throttled_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        if status in (401, 404, 410):
                            reason = getattr(err, "reason", None) or "Error"
                            _record_fatal(
                                DownloadError(
                                    f"HTTP Error {status}: {reason}",
                                    exc_info=(type(err), err, None),
                                )
                            )
                            return
                        if status in (416, 405, 501):
                            rejected_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        if attempt >= 3:
                            fallback_event.set()
                            abort_event.set()
                            return
                        abort_event.wait(_exp_sleep(attempt + 1))
                    except OSError as exc:
                        if "Insufficient disk headroom" in str(exc):
                            _record_fatal(exc)
                            return
                        if attempt >= 3:
                            fallback_event.set()
                            abort_event.set()
                            return
                        abort_event.wait(_exp_sleep(attempt + 1))
                    except (http.client.HTTPException, IncompleteRead, TransportError) as exc:
                        perm = _unwrap_permission_error(exc)
                        if perm is not None:
                            _record_fatal(perm)
                            return
                        if attempt >= 3:
                            fallback_event.set()
                            abort_event.set()
                            return
                        abort_event.wait(_exp_sleep(attempt + 1))
                    finally:
                        if resp is not None:
                            with contextlib.suppress(OSError, ValueError):
                                resp.close()

        threads = [
            threading.Thread(target=_worker, name=f"yt-range-{idx}", daemon=True)
            for idx in range(num_workers)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        if fatal_error[0] is not None:
            raise fatal_error[0]
        if (
            not fallback_event.is_set()
            and bytes_written[0] == total
            and os.fstat(fd).st_size == total
            and os.path.isfile(tmp_path)
        ):
            succeeded = True
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
        if not succeeded:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)

    if not succeeded:
        if throttled_event.is_set():
            ydl._last_ranged_throttled = True
            wait_s = retry_after[0] if retry_after[0] is not None else 1.5
            if wait_s > 0:
                time.sleep(min(5.0, wait_s))
        if rejected_event.is_set():
            ydl._last_ranged_rejected = True
        return None

    os.replace(tmp_path, name)
    ydl._download_mode = f"ranged-{num_workers}"
    elapsed = max(0.001, time.monotonic() - t0)
    _emit_hooks(
        {
            "status": "finished",
            "filename": name,
            "downloaded_bytes": total,
            "total_bytes": total,
            "speed": total / elapsed,
            "eta": 0,
            "download_mode": f"ranged-{num_workers}",
            "info_dict": info,
        }
    )
    return True, True


def _source_cover_urls(info):
    def pixels(thumb):
        width, height = thumb.get("width"), thumb.get("height")
        return width * height if type(width) is int and type(height) is int and width > 0 and height > 0 else 0

    thumbnails = [thumb for thumb in (info.get("thumbnails") or ()) if isinstance(thumb, dict)]
    # yt-dlp orders thumbnails from least to most preferred if sizes are unknown.
    urls = [thumb.get("url") for thumb in sorted(reversed(thumbnails), key=pixels, reverse=True)]
    urls.insert(0 if not any(map(pixels, thumbnails)) else len(urls), info.get("thumbnail"))
    return list(dict.fromkeys(url for url in urls if isinstance(url, str)
                              and len(url) <= 4096 and url.startswith(("http://", "https://"))))[:3]


def _make_guarded_cls(
    RedirectHandler,
    UrllibRH,
    YoutubeDL,
    *,
    height_cap,
    mode,
    source_cover=False,
    auth_guard=None,
):
    if not getattr(RedirectHandler.redirect_request, "_enc_guarded", False):
        redirect = RedirectHandler.redirect_request

        def checked_redirect(self, req, fp, code, msg, headers, newurl):
            joined = urllib.parse.urljoin(req.full_url, newurl)
            guard = _active_auth_guard
            method = None
            try:
                if guard is not None:
                    guard._check_live_or_raise()
                    method = guard.validate_request(req)
                authorize(joined)
                if guard is not None and urllib.parse.urlsplit(joined).scheme.lower() != "https":
                    raise PermissionError("unauthorized_source")
            except BaseException:
                if fp is not None:
                    with contextlib.suppress(OSError, ValueError):
                        fp.close()
                raise
            if guard is not None:
                from urllib.request import Request as _UrllibRequest

                same_origin = guard.is_exact_origin(joined)
                combined_hdrs = dict(getattr(req, "unredirected_hdrs", {}) or {})
                combined_hdrs.update(dict(getattr(req, "headers", {}) or {}))
                clean_hdrs = guard.filter_redirect_headers(
                    combined_hdrs, same_origin=same_origin
                )
                req = _UrllibRequest(
                    joined,
                    data=None,
                    headers=clean_hdrs,
                    origin_req_host=getattr(req, "origin_req_host", None),
                    unverifiable=True,
                    method=method,
                )
                newurl = joined
            elif not _same_url_origin(req.full_url, joined):
                from urllib.request import Request as _UrllibRequest

                combined_hdrs = dict(getattr(req, "unredirected_hdrs", {}) or {})
                combined_hdrs.update(dict(getattr(req, "headers", {}) or {}))
                clean_hdrs = _prepare_public_redirect_headers(
                    combined_hdrs, req.full_url, joined
                )
                req = _UrllibRequest(
                    joined,
                    data=getattr(req, "data", None),
                    headers=clean_hdrs,
                    origin_req_host=getattr(req, "origin_req_host", None),
                    unverifiable=getattr(req, "unverifiable", False),
                    method=getattr(req, "get_method", lambda: "GET")(),
                )
                newurl = joined
            redirected = redirect(self, req, fp, code, msg, headers, newurl)
            if guard is not None and redirected is not None:
                guard.validate_request(redirected)
            return redirected

        checked_redirect._enc_guarded = True
        RedirectHandler.redirect_request = checked_redirect

    safe_urllib_rh = (
        _make_no_alpn_urllib_rh(UrllibRH, auth_guard=auth_guard)
        if auth_guard is not None
        else _make_no_alpn_urllib_rh(UrllibRH)
    )
    if auth_guard is not None:
        filehost_mod = pornhub_mod = adapters_mod = None
        source_cover = False
    else:
        filehost_mod = _load_filehost_extractors()
        pornhub_mod = _load_pornhub_extractor()
        adapters_mod = _load_engine_adapters()

    class GuardedDL(YoutubeDL):
        def __init__(self, *args, **kwargs):
            if auth_guard is not None and args and isinstance(args[0], dict):
                sanitized_opts = dict(args[0])
                sanitized_opts.pop("cookiefile", None)
                sanitized_opts.pop("cookiesfrombrowser", None)
                sanitized_opts["http_headers"] = {}
                sanitized_opts["nocheckcertificate"] = False
                sanitized_opts["legacyserverconnect"] = False
                sanitized_opts["proxy"] = ""
                sanitized_opts["enable_file_urls"] = False
                args = (sanitized_opts, *args[1:])
            super().__init__(*args, **kwargs)
            self.recorded_meta = {}
            self.recorded_formats = []
            self.deferred_merge_files = []
            self._range_connections = 1
            self._range_threshold_bytes = 8 * 1024 * 1024
            self._range_reserve = 0
            self._range_buffer_size = _DEFAULT_BUFFER_SIZE
            self._last_ranged_throttled = False
            self._last_ranged_rejected = False
            self._download_mode = ""
            self._auth_guard = auth_guard
            if auth_guard is not None:
                self.cookiejar = _InertCookieJar()
                self.params["http_headers"] = {}
                self.params["cookiefile"] = None
                self.params["nocheckcertificate"] = False
                self.params["proxy"] = ""
            if filehost_mod is not None and hasattr(filehost_mod, "register_filehost_extractors"):
                filehost_mod.register_filehost_extractors(self)
            if pornhub_mod is not None and hasattr(pornhub_mod, "register_pornhub_extractor"):
                pornhub_mod.register_pornhub_extractor(self)
            if adapters_mod is not None and hasattr(adapters_mod, "register_engine_adapters"):
                adapters_mod.register_engine_adapters(self)

        def save_cookies(self):
            # Never mutate or rewrite the user's cookies file from the sandbox.
            return

        def build_request_director(self, handlers, preferences=None):
            return super().build_request_director([safe_urllib_rh], preferences)

        def urlopen(self, req):
            target = req if isinstance(req, str) else req.url
            if auth_guard is not None:
                auth_guard._check_live_or_raise()
                if not isinstance(req, str):
                    auth_guard.validate_request(req)
                if urllib.parse.urlsplit(str(target or "")).scheme.lower() != "https":
                    raise PermissionError("unauthorized_source")
            authorize(target)
            return super().urlopen(req)

        def dl(self, name, info, subtitle=False, test=False):
            self._last_ranged_throttled = False
            self._last_ranged_rejected = False
            if mode == "download" and (
                info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming")
            ):
                raise ValueError("Live streams are not supported")
            if (
                mode == "download"
                and not subtitle
                and not test
                and name != "-"
                and self._range_connections > 1
                and not info.get("requested_formats")
            ):
                proto = str(info.get("protocol") or "").lower()
                ext = str(info.get("ext") or "").lower()
                if proto in ("", "http", "https") and ext not in ("m3u8", "m3u8_native", "mpd"):
                    info_copy = self._copy_infodict(info) if hasattr(self, "_copy_infodict") else dict(info)
                    step_conns = [self._range_connections]
                    cur_c = self._range_connections
                    while cur_c > 2:
                        nxt_c = max(2, cur_c // 2)
                        if nxt_c not in step_conns:
                            step_conns.append(nxt_c)
                        cur_c = nxt_c
                    for conns in step_conns:
                        self._last_ranged_throttled = False
                        self._last_ranged_rejected = False
                        res = _download_ranged_http(
                            self,
                            name,
                            info_copy,
                            range_connections=conns,
                            threshold_bytes=self._range_threshold_bytes,
                            buffer_size=self._range_buffer_size,
                            reserve=self._range_reserve,
                        )
                        if res is not None:
                            return res
                        if not self._last_ranged_throttled:
                            break
                    if (self._last_ranged_throttled or self._last_ranged_rejected) and "http_chunk_size" in self.params:
                        # Avoid repeating throttled or rejected Range: requests in HttpFD fallback.
                        self._download_mode = (
                            "http-single-throttled" if self._last_ranged_throttled else "http-single-no-range"
                        )
                        saved_chunk = self.params.pop("http_chunk_size")
                        try:
                            return super().dl(name, info, subtitle, test)
                        finally:
                            self.params["http_chunk_size"] = saved_chunk
                    if self._last_ranged_rejected:
                        self._download_mode = "http-single-no-range"
            if not self._download_mode:
                proto = str(info.get("protocol") or "").lower()
                self._download_mode = "hls-native" if proto.startswith("m3u8") else "http-stream"
            return super().dl(name, info, subtitle, test)

        def process_info(self, info):
            if mode == "extract":
                return super().process_info(info)
            if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
                raise ValueError("Live streams are not supported")
            req_formats = info.get("requested_formats")
            if isinstance(req_formats, (list, tuple)) and req_formats:
                for fmt in req_formats:
                    if not isinstance(fmt, dict):
                        continue
                    if fmt.get("is_live") or fmt.get("live_status") in ("is_live", "is_upcoming"):
                        raise ValueError("Live streams are not supported")
                    f_edge = _effective_short_edge(fmt)
                    if height_cap is not None and f_edge > height_cap:
                        raise ValueError("Stream exceeds intake limits")
                    f_url = fmt.get("url")
                    if f_url:
                        authorize(f_url)
                self.recorded_formats = [
                    {
                        "format_id": str(f.get("format_id") or ""),
                        "ext": str(f.get("ext") or ""),
                        "vcodec": str(f.get("vcodec") or ""),
                        "acodec": str(f.get("acodec") or ""),
                        "protocol": str(f.get("protocol") or ""),
                        "height": int(f.get("height") or 0),
                    }
                    for f in req_formats
                    if isinstance(f, dict)
                ]
            else:
                if height_cap is not None and _effective_short_edge(info) > height_cap:
                    raise ValueError("Stream exceeds intake limits")
                if info.get("url"):
                    authorize(info["url"])
                self.recorded_formats = [
                    {
                        "format_id": str(info.get("format_id") or ""),
                        "ext": str(info.get("ext") or ""),
                        "vcodec": str(info.get("vcodec") or ""),
                        "acodec": str(info.get("acodec") or ""),
                        "protocol": str(info.get("protocol") or ""),
                        "height": int(info.get("height") or 0),
                    }
                ]
            if info.get("manifest_url"):
                authorize(info["manifest_url"])
            eff_duration = (
                float(info["duration"])
                if isinstance(info.get("duration"), (int, float))
                and not isinstance(info.get("duration"), bool)
                and info["duration"] > 0
                else None
            )
            eff_height = int(
                info.get("height")
                or max(
                    (int(f.get("height") or 0) for f in self.recorded_formats),
                    default=0,
                )
            )
            if auth_guard is not None:
                # Never return titles, uploaders, extractor IDs, or cover URLs in authorized mode.
                self.recorded_meta = {
                    "duration": eff_duration,
                    "height": eff_height,
                }
            else:
                ext_id = _sanitize_extractor_id(
                    info.get("extractor") or info.get("extractor_key") or ""
                )
                if ext_id:
                    _worker_telemetry["extractor"] = ext_id
                self.recorded_meta = {
                    "id": str(info.get("id") or ""),
                    "extractor": str(
                        info.get("extractor") or info.get("extractor_key") or ""
                    ),
                    "title": str(info.get("title") or "")[:200],
                    "uploader": str(
                        info.get("uploader") or info.get("channel") or ""
                    )[:120],
                    "duration": eff_duration,
                    "height": eff_height,
                }
                if source_cover:
                    self.recorded_meta["source_cover_urls"] = _source_cover_urls(info)
            if _worker_telemetry.get("resolve_done_ts") is None:
                _worker_telemetry["resolve_done_ts"] = time.monotonic()
            return super().process_info(info)

    return GuardedDL


_WORKER_EXTRACTOR_PREFIX_RE = re.compile(
    r"^\s*(?:error:\s*)?\[([a-z0-9:._-]{1,48})\]\s+",
    re.IGNORECASE,
)
_worker_telemetry: dict = {
    "dl_start_ts": None,
    "resolve_done_ts": None,
    "dl_end_ts": None,
    "extractor": "",
    "last_error": "",
}


def _reset_worker_telemetry():
    """Every logical download starts with its own stage/error witnesses."""
    _worker_telemetry.update(
        dl_start_ts=None, resolve_done_ts=None, dl_end_ts=None,
        extractor="", last_error="",
    )


def _sanitize_extractor_id(raw):
    text = str(raw or "").strip().lower()
    if not text or "://" in text or "?" in text or "&" in text or "/" in text or "@" in text:
        return ""
    cleaned = re.sub(r"[^a-z0-9:._-]+", "_", text).strip("_")
    return cleaned[:48]


def _extract_error_extractor_id(text):
    match = _WORKER_EXTRACTOR_PREFIX_RE.match(str(text or ""))
    return _sanitize_extractor_id(match.group(1)) if match else ""


def _build_worker_stage_timings():
    start_ts = _worker_telemetry.get("dl_start_ts")
    if start_ts is None:
        return {}
    resolve_ts = _worker_telemetry.get("resolve_done_ts")
    end_ts = _worker_telemetry.get("dl_end_ts")
    if end_ts is None:
        end_ts = time.monotonic()
    timings = {}
    if resolve_ts is not None and resolve_ts >= start_ts:
        timings["resolve_ms"] = round((resolve_ts - start_ts) * 1000.0, 1)
        if end_ts >= resolve_ts:
            timings["download_ms"] = round((end_ts - resolve_ts) * 1000.0, 1)
    elif resolve_ts is None and end_ts >= start_ts:
        # No process_info witness: all observed work is resolution. Do
        # not report transfer latency for a download that never started.
        timings["resolve_ms"] = round((end_ts - start_ts) * 1000.0, 1)
    return timings


def _base_ydl_opts(config, *, authorized_mode=False):
    raw_buf = config.get("buffer_size")
    try:
        buf_size = int(raw_buf) if raw_buf not in (None, "") else _DEFAULT_BUFFER_SIZE
    except (TypeError, ValueError):
        buf_size = _DEFAULT_BUFFER_SIZE
    buf_size = max(65536, min(1048576, buf_size))
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "cachedir": False,
        "proxy": "",
        "socket_timeout": 20,
        "retries": 0 if authorized_mode else 5,
        "fragment_retries": 0 if authorized_mode else 5,
        "file_access_retries": 0 if authorized_mode else 3,
        "extractor_retries": 0 if authorized_mode else 3,
        "retry_sleep_functions": {
            "http": _exp_sleep,
            "fragment": _exp_sleep,
            "extractor": _exp_sleep,
        },
        "enable_file_urls": False,
        "js_runtimes": {},
        "buffersize": buf_size,
        "noresizebuffer": True,
        "nocheckcertificate": False,
        "legacyserverconnect": False,
    }
    if not authorized_mode:
        cookies_file = config.get("cookies_file")
        if isinstance(cookies_file, str) and cookies_file:
            opts["cookiefile"] = cookies_file
        headers = config.get("headers")
        if isinstance(headers, dict) and headers:
            opts["http_headers"] = {
                str(k): str(v) for k, v in headers.items() if k and v is not None
            }
    return opts


def _install_parent_deferred_merger():
    """Allow yt-dlp to download split DASH streams (`bv*+ba`) without spawning ffmpeg in the sandbox.

    The isolated worker blocks `subprocess.Popen` via `sys.addaudithook(audit)`. Pointing
    `ffmpeg_location` at a nonexistent `.no-ffmpeg` path makes yt-dlp abort DASH merges before
    downloading a single byte. Instead, keep FFmpegFD/FFmpegPostProcessor disabled (zero
    subprocesses) while providing a deferred merger PP that preserves split stream files for the
    parent process's lossless `_merge_streams()` muxer.
    """
    import importlib

    import yt_dlp.postprocessor.ffmpeg as ffmpeg_pp_mod
    from yt_dlp.postprocessor.ffmpeg import FFmpegMergerPP, FFmpegPostProcessor

    ydl_mod = importlib.import_module("yt_dlp.YoutubeDL")

    def _no_sandbox_ffmpeg(self):
        return {}

    FFmpegPostProcessor._determine_executables = _no_sandbox_ffmpeg

    class _ParentDeferredMergerPP(FFmpegMergerPP):
        @property
        def available(self):
            return True

        def can_merge(self):
            return True

        def run(self, info):
            files = list(info.get("__files_to_merge") or ())
            if files:
                to_move = info.setdefault("__files_to_move", {})
                for path in files:
                    to_move.setdefault(path, None)
                if self._downloader is not None:
                    recorded = getattr(self._downloader, "deferred_merge_files", None)
                    if isinstance(recorded, list):
                        req_fmts = info.get("requested_formats") or ()
                        for idx, path in enumerate(files):
                            fmt = (
                                req_fmts[idx]
                                if idx < len(req_fmts) and isinstance(req_fmts[idx], dict)
                                else {}
                            )
                            recorded.append((path, dict(fmt)))
            # Return empty delete list so split video/audio streams stay on disk for parent merge.
            return [], info

    ydl_mod.FFmpegMergerPP = _ParentDeferredMergerPP
    ffmpeg_pp_mod.FFmpegMergerPP = _ParentDeferredMergerPP
    return _ParentDeferredMergerPP


class _ErrorCaptureLogger:
    """Capture the last sanitized yt-dlp error while forwarding error lines to stderr."""

    def __init__(self, *, suppress_output=False):
        self.last_error = ""
        self._suppress_output = bool(suppress_output)

    def debug(self, msg):
        return

    def warning(self, msg):
        return

    def error(self, msg):
        if self._suppress_output:
            return
        text = str(msg or "")
        if text:
            self.last_error = _sanitize_detail(text, max_len=300)
            with contextlib.suppress(OSError):
                sys.stderr.write(text + "\n")
                sys.stderr.flush()


def _try_generic_kvs_fallback(ydl, target_url, *, trigger_exc=None, last_error=""):
    """Run safe post-failure generic KVS/HTML5 fallback after built-in extractors and GenericIE miss."""
    from yt_dlp.utils import DownloadError, ExtractorError

    adapters_mod = _load_engine_adapters()
    if adapters_mod is None or not hasattr(adapters_mod, "extract_generic_kvs_html5"):
        return None
    if trigger_exc is not None:
        if not adapters_mod.is_generic_fallback_eligible(trigger_exc):
            return None
    else:
        probe_msg = last_error or "no playable videos found"
        if not adapters_mod.is_generic_fallback_eligible(probe_msg):
            return None
    try:
        return adapters_mod.extract_generic_kvs_html5(ydl, target_url)
    except PermissionError:
        raise
    except ExtractorError as fb_exc:
        fb_low = str(fb_exc).lower()
        if any(
            k in fb_low
            for k in (
                "cloudflare/js challenge",
                "maximum allowed html size",
                "did not return an html page",
            )
        ):
            raise DownloadError(str(fb_exc)) from fb_exc
        return None


def _run_extract(GuardedDL, config, *, auth_guard=None):
    from yt_dlp.utils import DownloadError, UnsupportedError

    authorized_mode = auth_guard is not None
    registry_mod = _load_media_registry()
    max_cap = registry_mod.MAX_PLAYLIST_ITEMS_LIMIT if registry_mod is not None else 50_000
    raw_max = config.get("max_items")
    if raw_max is None or (isinstance(raw_max, str) and raw_max.strip().lower() in ("", "all")):
        max_items = max_cap
    else:
        max_items = max(1, min(max_cap, int(raw_max)))
    start = config.get("start")
    end = config.get("end")
    order = str(config.get("order") or "as-listed").lower()
    if start is not None:
        start = max(1, int(start))
    if end is not None:
        end = max(1, int(end))

    if order == "as-listed":
        fetch_cap = min(max_cap, end if end is not None else ((start - 1 + max_items) if start else max_items))
    else:
        fetch_cap = max_cap

    err_logger = _ErrorCaptureLogger(suppress_output=authorized_mode)
    opts = _base_ydl_opts(config, authorized_mode=authorized_mode)
    opts.update(
        {
            "extract_flat": "in_playlist",
            "skip_download": True,
            "noplaylist": False,
            "ignoreerrors": "only_download",
            "playlistend": fetch_cap + 1,
            "retries": 0 if authorized_mode else 3,
            "logger": err_logger,
        }
    )
    target_url = _normalize_url_scheme(config["url"])
    if not authorized_mode and registry_mod is not None:
        policy = registry_mod.get_host_policy(target_url)
        hdrs = dict(opts.get("http_headers") or {})
        if policy.referer and "Referer" not in hdrs:
            hdrs["Referer"] = policy.referer
        if policy.origin and "Origin" not in hdrs:
            hdrs["Origin"] = policy.origin
        if hdrs:
            opts["http_headers"] = hdrs
    with GuardedDL(opts) as ydl:
        try:
            info = ydl.extract_info(target_url, download=False)
        except (UnsupportedError, DownloadError) as ext_exc:
            if authorized_mode:
                raise
            info = _try_generic_kvs_fallback(ydl, target_url, trigger_exc=ext_exc)
            if info is None:
                raise
        if not isinstance(info, dict) and not authorized_mode:
            info = _try_generic_kvs_fallback(ydl, target_url, last_error=err_logger.last_error)
    if not isinstance(info, dict):
        payload = {"code": "failed", "message": "failed" if authorized_mode else "No metadata returned for URL"}
        if not authorized_mode and err_logger.last_error:
            payload["detail"] = err_logger.last_error
        emit_event("error", payload)
        sys.exit(1)

    fallback_extractor = str(
        info.get("extractor") or info.get("extractor_key") or info.get("ie_key") or ""
    )
    fallback_uploader = str(info.get("uploader") or info.get("channel") or "")
    collection_title = str(info.get("title") or "").strip()[:200]

    registry_mod = _load_media_registry()

    multi_site_extractors = frozenset(
        {"generic", "html5", "kvs", "kvs:html5", "generic_kvs", "chibisafe", "chibisafe:album"}
    )

    def _entry_dedup_keys(item):
        keys = set()
        ext_raw = str(item.get("extractor") or "").strip().lower()
        ext_k = registry_mod.canonical_extractor_name(ext_raw) if registry_mod is not None else ext_raw
        vid_k = str(item.get("id") or "").strip()
        if ext_k and ext_k not in multi_site_extractors and vid_k:
            keys.add(f"id:{ext_k}:{vid_k}")
        raw_u = str(item.get("url") or "").strip()
        if raw_u:
            if registry_mod is not None:
                uk = registry_mod.dedup_url_key(raw_u)
                if uk:
                    keys.add(uk)
            else:
                keys.add(f"url:{raw_u}")
        return keys

    raw_entries = info.get("entries")
    entries = []
    seen_keys = set()
    truncated = False
    if raw_entries is not None:
        # Stream with a bounded scan cap so cross-page duplicates never hide unique items
        # or blow worker memory on huge profiles.
        max_scan = min(150100, fetch_cap * 3 + 100)
        for scanned, raw in enumerate(raw_entries, 1):
            item = _normalize_entry(
                raw,
                fallback_extractor=fallback_extractor,
                fallback_uploader=fallback_uploader,
            )
            if item is not None:
                dks = _entry_dedup_keys(item)
                if not (dks & seen_keys):
                    if len(entries) >= fetch_cap:
                        truncated = True
                        break
                    seen_keys.update(dks)
                    entries.append(item)
            if scanned >= max_scan:
                truncated = True
                break
    else:
        single = _normalize_entry(
            info,
            fallback_extractor=fallback_extractor,
            fallback_uploader=fallback_uploader,
        )
        if single is not None:
            entries.append(single)

    kind = _classify_kind(info, len(entries))
    if kind == "single" and not entries:
        payload = {"code": "failed", "message": "No playable videos found at URL"}
        if err_logger.last_error:
            payload["detail"] = err_logger.last_error
        emit_event("error", payload)
        sys.exit(1)

    if order == "newest":
        if any(_entry_sort_key(e)[0] for e in entries):
            entries.sort(key=_entry_sort_key, reverse=True)
    elif order == "oldest":
        if any(_entry_sort_key(e)[0] for e in entries):
            entries.sort(key=_entry_sort_key)
        else:
            entries.reverse()

    total_discovered = len(entries)
    s_idx = (start - 1) if start else 0
    e_idx = end if end is not None else len(entries)
    selected = entries[s_idx:e_idx]
    if end is not None and len(entries) >= end and order == "as-listed":
        truncated = False
    if len(selected) > max_items:
        truncated = True
        selected = selected[:max_items]
    remaining = {"start": s_idx + len(selected) + 1, "end": end} if truncated else None

    if authorized_mode:
        emit_event(
            "result",
            {
                "kind": kind,
                "title": "",
                "uploader": "",
                "extractor": "",
                "total_discovered": total_discovered,
                "truncated": truncated,
                "remaining": None,
                "items": [],
            },
        )
        return
    if len(selected) > 500 or len(json.dumps(selected).encode("utf-8")) > 1024 * 1024:
        batch = []
        batch_bytes = 0
        for item in selected:
            item_bytes = len(json.dumps(item).encode("utf-8")) + 2
            if item_bytes > 1024 * 1024:
                raise ValueError("Collection entry exceeds worker message limit")
            if batch and (len(batch) >= 500 or batch_bytes + item_bytes > 1024 * 1024):
                emit_event("items", {"items": batch})
                batch = []
                batch_bytes = 0
            batch.append(item)
            batch_bytes += item_bytes
        if batch:
            emit_event("items", {"items": batch})
        selected = []
    emit_event(
        "result",
        {
            "kind": kind,
            "title": collection_title,
            "uploader": fallback_uploader[:120],
            "extractor": fallback_extractor[:80],
            "total_discovered": total_discovered,
            "truncated": truncated,
            "remaining": remaining,
            "items": selected,
        },
    )


def _run_download(GuardedDL, config, *, auth_guard=None):
    # Normal CLI workers handle one download, but this function is also
    # invoked independently by diagnostics and test harnesses. Never reuse
    # a previous attempt's process_info timestamp or extractor/error fields.
    _reset_worker_telemetry()
    authorized_mode = auth_guard is not None
    raw_height = config.get("height", "best")
    height_cap = (
        None
        if raw_height in (None, "", "best", 0, "0")
        else int(raw_height)
    )
    reserve = int(config.get("reserve") or 0)
    concurrent = max(1, min(12, int(config.get("concurrent_fragments") or 6)))

    state_lock = threading.Lock()
    stream_bytes = {}
    stream_totals = {}
    stream_exact_totals = {}
    finished_files = []
    last_emit = [0.0]
    last_disk_check = [-1]
    last_disk_total = [0]
    active_ydl = [None]

    def _record_file(path, info_dict):
        if not path or not isinstance(path, str):
            return
        fields = {
            "vcodec": str(info_dict.get("vcodec") or ""),
            "acodec": str(info_dict.get("acodec") or ""),
            "protocol": str(info_dict.get("protocol") or ""),
            "ext": str(info_dict.get("ext") or ""),
            "format_id": str(info_dict.get("format_id") or ""),
        }
        for existing in finished_files:
            if existing["path"] == path:
                # Backfill missing stream metadata when deferred_merge_files runs after progress_hook.
                for key, val in fields.items():
                    if not existing.get(key) and val:
                        existing[key] = val
                return
        finished_files.append({"path": path, **fields})

    def progress_hook(progress):
        status = progress.get("status")
        filename = str(progress.get("filename") or progress.get("tmpfilename") or "")
        downloaded = int(progress.get("downloaded_bytes") or 0)
        raw_exact = progress.get("total_bytes")
        raw_est = progress.get("total_bytes_estimate")
        exact_total = (
            int(raw_exact)
            if isinstance(raw_exact, (int, float)) and not isinstance(raw_exact, bool) and raw_exact > 0
            else 0
        )
        est_total = (
            int(raw_est)
            if isinstance(raw_est, (int, float)) and not isinstance(raw_est, bool) and raw_est > 0
            else 0
        )
        total = exact_total or est_total

        with state_lock:
            need_disk_check = (
                last_disk_check[0] < 0
                or status == "finished"
                or (downloaded - last_disk_check[0]) >= (4 << 20)
                or downloaded < last_disk_check[0]
                or total > last_disk_total[0] + (4 << 20)
            )
            if need_disk_check:
                last_disk_check[0] = downloaded
                last_disk_total[0] = max(last_disk_total[0], total)

        if need_disk_check:
            disk = os.statvfs(".")
            remaining = max(0, total - downloaded)
            if disk.f_bavail * disk.f_frsize <= reserve + max(1 << 20, remaining):
                raise OSError("Insufficient disk headroom")

        with state_lock:
            if filename:
                stream_bytes[filename] = max(stream_bytes.get(filename, 0), downloaded)
                if status == "finished":
                    # Snap finished stream total to actual byte count rather than keeping inflated HLS spikes.
                    stream_exact_totals[filename] = stream_bytes[filename]
                    stream_totals[filename] = stream_bytes[filename]
                elif exact_total > 0:
                    stream_exact_totals[filename] = max(exact_total, stream_bytes[filename])
                    stream_totals[filename] = stream_exact_totals[filename]
                elif est_total > 0 and filename not in stream_exact_totals:
                    stream_totals[filename] = max(est_total, stream_bytes[filename])
            if status == "finished" and progress.get("filename"):
                _record_file(
                    progress["filename"],
                    progress.get("info_dict") or {},
                )
            agg_downloaded = sum(stream_bytes.values()) if stream_bytes else downloaded
            agg_total = sum(stream_totals.values()) if stream_totals else total
            now = time.monotonic()
            force = status == "finished"
            if not force and now - last_emit[0] < _PROGRESS_INTERVAL:
                return
            last_emit[0] = now

        speed = progress.get("speed")
        if isinstance(speed, bool) or not isinstance(speed, (int, float)) or speed <= 0:
            speed = None
        eta = progress.get("eta")
        if isinstance(eta, bool) or not isinstance(eta, (int, float)) or eta < 0:
            eta = None
        frag_idx = progress.get("fragment_index")
        frag_cnt = progress.get("fragment_count")
        emit_event(
            "progress",
            {
                "status": str(status or "downloading"),
                "downloaded_bytes": agg_downloaded,
                "total_bytes": agg_total if agg_total > 0 else None,
                "speed": float(speed) if speed is not None else None,
                "eta": int(eta) if eta is not None else None,
                "fragment_index": int(frag_idx)
                if isinstance(frag_idx, (int, float)) and not isinstance(frag_idx, bool)
                else None,
                "fragment_count": int(frag_cnt)
                if isinstance(frag_cnt, (int, float)) and not isinstance(frag_cnt, bool)
                else None,
                "filename": os.path.basename(filename) if filename else None,
                "download_mode": str(
                    progress.get("download_mode")
                    or getattr(active_ydl[0], "_download_mode", "")
                    or ""
                ),
            },
            blocking=force,
        )

    err_logger = _ErrorCaptureLogger(suppress_output=authorized_mode)
    opts = _base_ydl_opts(config, authorized_mode=authorized_mode)
    raw_chunk = config.get("http_chunk_size")
    try:
        http_chunk_size = int(raw_chunk) if raw_chunk not in (None, "") else 10 * 1024 * 1024
    except (TypeError, ValueError):
        http_chunk_size = 10 * 1024 * 1024
    http_chunk_size = max(1 << 20, min(64 << 20, http_chunk_size))

    raw_range_conns = config.get("range_connections")
    try:
        range_conns = int(raw_range_conns) if raw_range_conns not in (None, "") else min(4, concurrent)
    except (TypeError, ValueError):
        range_conns = min(4, concurrent)
    range_conns = max(1, min(8, range_conns))

    raw_thresh = config.get("range_threshold_bytes")
    try:
        range_thresh = int(raw_thresh) if raw_thresh not in (None, "") else 8 * 1024 * 1024
    except (TypeError, ValueError):
        range_thresh = 8 * 1024 * 1024
    range_thresh = max(1 << 20, min(256 << 20, range_thresh))

    opts.update(
        {
            "format": _build_format_selector(height_cap),
            "format_sort": ["res", "fps", "vcodec:h264", "hdr:12", "ext:mp4:m4a"],
            "noplaylist": True,
            "playlistend": 1,
            "concurrent_fragment_downloads": concurrent,
            "http_chunk_size": http_chunk_size,
            "external_downloader": {"m3u8": "native"},
            "fixup": "never",
            "outtmpl": "media.%(ext)s",
            "progress_hooks": [progress_hook],
            "skip_unavailable_fragments": False,
            "logger": err_logger,
        }
    )

    target_url = _normalize_url_scheme(config["url"])
    registry_mod = _load_media_registry()
    if not authorized_mode and registry_mod is not None:
        policy = registry_mod.get_host_policy(target_url)
        hdrs = dict(opts.get("http_headers") or {})
        if policy.referer and "Referer" not in hdrs:
            hdrs["Referer"] = policy.referer
        if policy.origin and "Origin" not in hdrs:
            hdrs["Origin"] = policy.origin
        if hdrs:
            opts["http_headers"] = hdrs
    with GuardedDL(opts) as ydl:
        from yt_dlp.utils import DownloadError, UnsupportedError

        active_ydl[0] = ydl
        ydl._range_connections = range_conns
        ydl._range_threshold_bytes = range_thresh
        ydl._range_reserve = reserve
        ydl._range_buffer_size = opts["buffersize"]
        _worker_telemetry["dl_start_ts"] = time.monotonic()
        try:
            code = ydl.download([target_url])
        except (UnsupportedError, DownloadError) as dl_exc:
            if (
                not authorized_mode
                and height_cap is not None
                and "requested format is not available" in str(dl_exc).lower()
            ):
                # Retry once with width cap so portrait videos (e.g. 720x1280 under 720) succeed.
                portrait_opts = dict(opts)
                portrait_opts["format"] = (
                    f"bestvideo*[width<={height_cap}]+bestaudio"
                    f"/best[width<={height_cap}]/best[width<=?{height_cap}]"
                )
                with GuardedDL(portrait_opts) as ydl_p:
                    active_ydl[0] = ydl_p
                    ydl_p._range_connections = range_conns
                    ydl_p._range_threshold_bytes = range_thresh
                    ydl_p._range_reserve = reserve
                    ydl_p._range_buffer_size = portrait_opts["buffersize"]
                    try:
                        code = ydl_p.download([target_url])
                    except (UnsupportedError, DownloadError):
                        if not authorized_mode and err_logger.last_error:
                            _worker_telemetry["last_error"] = err_logger.last_error
                        _worker_telemetry["dl_end_ts"] = time.monotonic()
                        raise
                    ydl = ydl_p
            elif authorized_mode:
                _worker_telemetry["dl_end_ts"] = time.monotonic()
                raise
            else:
                fallback_info = _try_generic_kvs_fallback(ydl, target_url, trigger_exc=dl_exc)
                if fallback_info is None:
                    if err_logger.last_error:
                        _worker_telemetry["last_error"] = err_logger.last_error
                    _worker_telemetry["dl_end_ts"] = time.monotonic()
                    raise
                try:
                    ydl.process_ie_result(fallback_info, download=True)
                except (UnsupportedError, DownloadError):
                    if err_logger.last_error:
                        _worker_telemetry["last_error"] = err_logger.last_error
                    _worker_telemetry["dl_end_ts"] = time.monotonic()
                    raise
                code = 0
        _worker_telemetry["dl_end_ts"] = time.monotonic()
        if code:
            err_payload = {
                "code": "failed",
                "message": "failed" if authorized_mode else f"yt-dlp exited with status {code}",
            }
            if not authorized_mode:
                if err_logger.last_error:
                    err_payload["detail"] = err_logger.last_error
                if _worker_telemetry.get("extractor"):
                    err_payload["extractor"] = _worker_telemetry["extractor"]
                err_payload["stage"] = (
                    "resolve" if _worker_telemetry.get("resolve_done_ts") is None else "download"
                )
                stage_timings = _build_worker_stage_timings()
                if stage_timings:
                    err_payload["stage_timings"] = stage_timings
            emit_event("error", err_payload)
            sys.exit(1)
        recorded_meta = ydl.recorded_meta
        recorded_formats = ydl.recorded_formats
        dl_mode = "authorized" if authorized_mode else str(getattr(ydl, "_download_mode", "") or "yt-dlp")
        for d_path, d_fmt in getattr(ydl, "deferred_merge_files", ()):
            _record_file(d_path, d_fmt)

    # Prefer recorded finished files; fall back to existing media* files in cwd.
    files = []
    seen = set()
    cwd_real = os.path.realpath(".")
    for entry in finished_files:
        rel = entry["path"]
        real = os.path.realpath(rel)
        if not (real == cwd_real or real.startswith(cwd_real + os.sep)):
            continue
        if real in seen or not os.path.isfile(real):
            continue
        seen.add(real)
        files.append({**entry, "path": os.path.relpath(real, cwd_real)})

    if not files:
        for name in sorted(os.listdir(".")):
            if name.startswith("media") and not name.endswith((".part", ".ytdl")):
                full = os.path.realpath(name)
                if os.path.isfile(full) and full not in seen:
                    seen.add(full)
                    files.append({"path": name, "vcodec": "", "acodec": "", "protocol": ""})

    if registry_mod is not None:
        for item in files:
            try:
                with open(item["path"], "rb") as fh:
                    head = fh.read(512)
            except OSError:
                continue
            if registry_mod.looks_like_html_or_error_page(head):
                if authorized_mode:
                    emit_event("error", {"code": "auth_blocked", "message": "auth_blocked"})
                else:
                    html_payload = {
                        "code": "failed",
                        "message": "Server returned an HTML/challenge page instead of a playable video",
                        "stage": "verify",
                    }
                    if _worker_telemetry.get("extractor"):
                        html_payload["extractor"] = _worker_telemetry["extractor"]
                    html_timings = _build_worker_stage_timings()
                    if html_timings:
                        html_payload["stage_timings"] = html_timings
                    emit_event("error", html_payload)
                sys.exit(1)

    # Order video streams before audio streams for deterministic parent-side muxing.
    fmt_by_id = {f.get("format_id"): f for f in recorded_formats if f.get("format_id")}
    for item in files:
        if (not item.get("vcodec") or not item.get("acodec")) and item.get("format_id") in fmt_by_id:
            src = fmt_by_id[item["format_id"]]
            item["vcodec"] = item.get("vcodec") or src.get("vcodec", "")
            item["acodec"] = item.get("acodec") or src.get("acodec", "")
            item["protocol"] = item.get("protocol") or src.get("protocol", "")

    def _stream_order(item):
        vc = str(item.get("vcodec") or "").lower()
        ac = str(item.get("acodec") or "").lower()
        has_v = vc not in ("", "none")
        has_a = ac not in ("", "none")
        if has_v and has_a:
            return 0
        if has_v:
            return 1
        if has_a:
            return 2
        return 3

    files.sort(key=_stream_order)
    res_payload = {"files": files, "download_mode": dl_mode, **recorded_meta}
    if not authorized_mode:
        stage_timings = _build_worker_stage_timings()
        if stage_timings:
            res_payload["stage_timings"] = stage_timings
    emit_event("result", res_payload)


def _append_extra_sys_path(paths):
    """Append verified absolute site-packages dirs (never cwd/relative paths) to sys.path."""
    if not isinstance(paths, (list, tuple)):
        return
    cwd_real = os.path.realpath(os.getcwd())
    existing = {os.path.realpath(p) for p in sys.path if isinstance(p, str) and p}
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip() or not os.path.isabs(raw):
            continue
        if not os.path.isdir(raw):
            continue
        real = os.path.realpath(raw)
        if real == cwd_real or real.startswith(cwd_real + os.sep):
            continue
        if real in existing or raw in sys.path:
            continue
        sys.path.append(raw)
        existing.add(real)


def main():
    global _active_auth_guard
    authorized_mode = False
    _reset_worker_telemetry()
    try:
        config = json.loads(sys.stdin.readline())
        raw_auth = config.pop("authorized_source_profile", None)
        _append_extra_sys_path(config.get("extra_sys_path"))

        auth_guard = None
        if raw_auth is not None:
            authorized_mode = True
            # Never inherit global cookies or headers alongside an authorized session.
            config.pop("cookies_file", None)
            config.pop("headers", None)
            config["source_cover"] = False
            profile_mod = _load_source_session_profile()
            if profile_mod is None:
                if isinstance(raw_auth, dict):
                    raw_auth.clear()
                emit_event("error", {"code": "unauthorized_source", "message": "unauthorized_source"})
                sys.exit(1)
            try:
                now_wall = time.time()
                profile = profile_mod.load_ephemeral_payload(raw_auth, now=now_wall)
            except Exception:  # noqa: BLE001
                emit_event("error", {"code": "session_expired", "message": "session_expired"})
                sys.exit(1)
            finally:
                if isinstance(raw_auth, dict):
                    raw_auth.clear()
                del raw_auth
            target_origin = profile_mod.canonical_https_origin(str(config.get("url") or ""))
            if target_origin != f"https://{profile.host}":
                emit_event("error", {"code": "origin_mismatch", "message": "origin_mismatch"})
                sys.exit(1)
            auth_guard = _AuthorizedTransportGuard(profile, profile_mod, now_wall=now_wall)
            _active_auth_guard = auth_guard

        from yt_dlp import YoutubeDL
        from yt_dlp.networking._urllib import RedirectHandler, UrllibRH
        from yt_dlp.utils import DownloadError, UnsupportedError

        mode = str(config.get("mode") or "download").lower()
        raw_height = config.get("height", "best")
        height_cap = (
            None
            if raw_height in (None, "", "best", 0, "0")
            else int(raw_height)
        )
        _install_parent_deferred_merger()
        sys.addaudithook(audit)
        guard_kw = {"auth_guard": auth_guard} if authorized_mode else {}
        GuardedDL = _make_guarded_cls(
            RedirectHandler,
            UrllibRH,
            YoutubeDL,
            height_cap=height_cap,
            mode=mode,
            source_cover=(False if authorized_mode else config.get("source_cover") is True),
            **guard_kw,
        )
        try:
            if mode == "extract":
                _run_extract(GuardedDL, config, **guard_kw)
            else:
                _run_download(GuardedDL, config, **guard_kw)
        except UnsupportedError:
            emit_event(
                "error",
                {"code": "unsupported", "message": "unsupported" if authorized_mode else "URL is not supported by yt-dlp"},
            )
            sys.exit(1)
        except DownloadError as exc:
            msg = str(exc)
            low = msg.lower()
            if authorized_mode:
                perm = _unwrap_permission_error(exc)
                perm_code = str(perm or "").strip().lower()
                if perm_code in ("session_expired", "session_revoked", "unauthorized_source", "origin_mismatch"):
                    code = perm_code
                elif "unsupported url" in low:
                    code = "unsupported"
                elif "live stream" in low:
                    code = "live"
                elif "intake limits" in low:
                    code = "height"
                elif "disk headroom" in low:
                    code = "disk"
                elif "destination blocked" in low or perm is not None:
                    code = "auth"
                else:
                    code = "failed"
                emit_event("error", {"code": code, "message": code})
                sys.exit(1)
            code = (
                "unsupported"
                if "unsupported url" in low
                else "live"
                if "live stream" in low
                else "height"
                if "intake limits" in low
                else "disk"
                if "disk headroom" in low
                else "auth"
                if "destination blocked" in low
                else "failed"
            )
            safe_msg = {
                "unsupported": "URL is not supported by yt-dlp",
                "live": "Live streams are not supported",
                "height": "Stream exceeds requested quality cap",
                "disk": "Insufficient disk headroom",
                "auth": "Destination blocked by SSRF guard",
                "failed": "yt-dlp failed to fetch media",
            }[code]
            payload = {"code": code, "message": safe_msg}
            cur_exc: BaseException | None = exc
            seen_ids: set[int] = set()
            found_status = None
            found_ra = None
            found_phase = ""
            found_hint = ""
            found_exc_class = ""
            for _ in range(6):
                if cur_exc is None or id(cur_exc) in seen_ids:
                    break
                seen_ids.add(id(cur_exc))
                cname = type(cur_exc).__name__
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", cname, re.ASCII):
                    if not found_exc_class or cname != "DownloadError":
                        found_exc_class = cname
                if not found_phase:
                    raw_ph = str(getattr(cur_exc, "enc_phase", "") or "").strip().lower()
                    if raw_ph in (
                        "preflight",
                        "page_fetch",
                        "redirect_check",
                        "metadata_missing",
                        "json_layout",
                        "no_formats",
                        "format_select",
                        "media_probe",
                        "media_transfer",
                        "manifest_fetch",
                        "merge",
                        "verify",
                    ):
                        found_phase = raw_ph
                if not found_hint:
                    raw_hint = str(getattr(cur_exc, "enc_evidence_hint", "") or "").strip().lower()
                    if raw_hint and re.fullmatch(r"[a-z0-9_]{1,48}", raw_hint, re.ASCII):
                        found_hint = raw_hint
                if found_status is None:
                    st = getattr(cur_exc, "http_status", None)
                    if type(st) is not int:
                        st = getattr(cur_exc, "status", None)
                    if type(st) is not int and (
                        hasattr(cur_exc, "response")
                        or hasattr(cur_exc, "headers")
                        or "httperror" in cname.lower()
                    ):
                        st = getattr(cur_exc, "code", None)
                    if type(st) is int and 100 <= st <= 599:
                        found_status = st
                if found_ra is None:
                    resp_obj = getattr(cur_exc, "response", None)
                    resp_hdrs = (
                        getattr(resp_obj, "headers", None)
                        if resp_obj is not None
                        else getattr(cur_exc, "headers", None)
                    )
                    if resp_hdrs is not None:
                        ra_raw = None
                        if hasattr(resp_hdrs, "get"):
                            ra_raw = resp_hdrs.get("Retry-After") or resp_hdrs.get("retry-after")
                        if ra_raw is None and hasattr(resp_hdrs, "items"):
                            for hk, hv in resp_hdrs.items():
                                if str(hk).lower() == "retry-after":
                                    ra_raw = hv
                                    break
                        if ra_raw is not None:
                            ra_txt = str(ra_raw).strip()
                            if ra_txt and len(ra_txt) <= 64 and "\r" not in ra_txt and "\n" not in ra_txt:
                                found_ra = ra_txt
                info = getattr(cur_exc, "exc_info", None)
                nxt = (
                    (info[1] if isinstance(info, tuple) and len(info) > 1 else None)
                    or getattr(cur_exc, "cause", None)
                    or cur_exc.__cause__
                    or cur_exc.__context__
                )
                cur_exc = nxt if isinstance(nxt, BaseException) else None
            if found_status is not None:
                payload["http_status"] = found_status
            if found_ra is not None:
                payload["retry_after"] = found_ra
            detail = _sanitize_detail(msg, max_len=300)
            captured_detail = str(_worker_telemetry.get("last_error") or "").strip()
            detail_low = detail.lower()
            is_generic_wrapper = (
                not detail
                or detail_low in ("failed", "error", "unknown error", "downloaderror")
                or detail_low.startswith("yt-dlp exited with status")
            )
            if captured_detail and is_generic_wrapper:
                detail = captured_detail
            if detail:
                payload["detail"] = detail
            ext_label = (
                _worker_telemetry.get("extractor")
                or _extract_error_extractor_id(detail)
                or _extract_error_extractor_id(msg)
            )
            if ext_label:
                payload["extractor"] = ext_label
            stage_label = "resolve" if _worker_telemetry.get("resolve_done_ts") is None else "download"
            payload["stage"] = stage_label
            if not found_phase:
                if stage_label == "resolve":
                    if found_status is not None:
                        found_phase = "page_fetch"
                    elif "redirection detected" in low:
                        found_phase = "redirect_check"
                    elif "requested format" in low or "format not found" in low:
                        found_phase = "format_select"
                    elif "no video formats" in low or "no formats found" in low:
                        found_phase = "no_formats"
                    elif "flashvars" in low or "json" in low:
                        found_phase = "json_layout"
                    elif "unable to extract" in low:
                        found_phase = "metadata_missing"
                    else:
                        found_phase = "page_fetch"
                else:
                    found_phase = (
                        "manifest_fetch"
                        if any(k in low for k in ("m3u8", "mpd", "manifest"))
                        else "media_transfer"
                    )
            if found_phase:
                payload["phase"] = found_phase
            if found_exc_class:
                payload["exc_class"] = found_exc_class
            if found_hint:
                payload["evidence_hint"] = found_hint
            if found_status == 403:
                hint_403 = _inspect_http_403_evidence(exc)
                if hint_403:
                    payload["evidence_hint"] = hint_403
            stage_timings = _build_worker_stage_timings()
            if stage_timings:
                payload["stage_timings"] = stage_timings
            emit_event("error", payload)
            sys.exit(1)
        except PermissionError as exc:
            if authorized_mode:
                pcode = str(exc or "").strip().lower()
                if pcode not in ("session_expired", "session_revoked", "unauthorized_source", "origin_mismatch"):
                    pcode = "auth"
                emit_event("error", {"code": pcode, "message": pcode})
            else:
                emit_event(
                    "error",
                    {"code": "auth", "message": "Destination blocked by SSRF guard"},
                )
            sys.exit(1)
        except ValueError as exc:
            if authorized_mode:
                low = str(exc or "").lower()
                code = "live" if "live" in low else "height" if "limit" in low else "failed"
                emit_event("error", {"code": code, "message": code})
                sys.exit(1)
            text = _sanitize_detail(str(exc), max_len=300)
            code = "live" if "live" in text.lower() else "height" if "limit" in text.lower() else "failed"
            payload = {
                "code": code,
                "message": (text[:160] or "Invalid media or request parameter"),
            }
            if text:
                payload["detail"] = text
            emit_event("error", payload)
            sys.exit(1)
        except OSError as exc:
            import errno as _errno

            is_disk = exc.errno in (_errno.ENOSPC, _errno.EDQUOT) or "disk headroom" in str(exc).lower()
            if is_disk:
                emit_event(
                    "error",
                    {"code": "disk", "message": "disk" if authorized_mode else "Insufficient disk headroom"},
                )
            elif authorized_mode:
                emit_event("error", {"code": "failed", "message": "failed"})
            else:
                detail = _sanitize_detail(f"{type(exc).__name__}: {exc}", max_len=300)
                emit_event(
                    "error",
                    {"code": "failed", "message": "yt-dlp network or I/O error", "detail": detail},
                )
            sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        if authorized_mode:
            with contextlib.suppress(OSError, ValueError, TypeError):
                emit_event("error", {"code": "failed", "message": "failed"})
            sys.exit(1)
        detail = _sanitize_detail(f"{type(exc).__name__}: {exc}", max_len=300)
        with contextlib.suppress(OSError, ValueError, TypeError):
            emit_event(
                "error",
                {
                    "code": "failed",
                    "message": "yt-dlp worker crashed",
                    "detail": detail,
                },
            )
        with contextlib.suppress(OSError):
            traceback.print_exc(file=sys.stderr)
        sys.exit(1)
    finally:
        if _active_auth_guard is not None:
            _active_auth_guard.mark_revoked()
            _active_auth_guard = None


if __name__ == "__main__":
    main()
