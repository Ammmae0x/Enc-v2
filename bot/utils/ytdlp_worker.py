"""Isolated yt-dlp process. The parent authorizes URLs and TCP destinations over stdio."""

import contextlib
import http.client
import importlib.util
import ipaddress
import json
import os
import queue
import re
import ssl
import sys
import threading
import time
import traceback
import urllib.parse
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
            r"""(?i)(["'](?:(?:set-)?cookie|(?:proxy-)?authorization|x-(?:api-key|auth|access|session)(?:-[a-z0-9]+)*)["']\s*:\s*["'])([^"']*)(["'])"""
        ),
        r"\1[REDACTED]\3",
    ),
    (
        re.compile(
            r"(?i)\b((?:(?:set-)?cookie|(?:proxy-)?authorization|x-(?:api-key|auth|access|session)(?:-[a-z0-9]+)*)\s*:\s*)([^\r\n]+)"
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
        if sys.stdin.readline() != "ok\n":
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
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return (1, float(ts))
    ud = str(entry.get("upload_date") or "").strip()
    if len(ud) == 8 and ud.isdigit():
        return (1, float(int(ud)))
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
    r"^(?:https?://(?:[a-zA-Z0-9.-]+\.)?(pornhub(?:premium)?\.(?:com|net|org)))?/?view_video\.php\?([^#]*)",
    re.IGNORECASE,
)
_PORNHUB_VK_ID_RE = re.compile(r"^[A-Za-z0-9]{4,40}$")


def _canonicalize_pornhub_entry_url(raw_url):
    text = str(raw_url or "").strip()
    m = _PORNHUB_VK_URL_RE.match(text)
    if not m:
        return None
    raw_host = (m.group(1) or "pornhub.com").lower().removeprefix("www.")
    if "pornhubpremium." in raw_host:
        m_h = re.search(r"(pornhubpremium\.(?:com|net|org))$", raw_host)
        host = m_h.group(1) if m_h else "pornhubpremium.com"
    elif "pornhub." in raw_host:
        m_h = re.search(r"(pornhub\.(?:com|net|org))$", raw_host)
        host = m_h.group(1) if m_h else "pornhub.com"
    else:
        host = "pornhub.com"
    for key, val in urllib.parse.parse_qsl(m.group(2), keep_blank_values=False):
        if key.lower() == "viewkey":
            vk = val.strip()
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
    if isinstance(dur, bool) or not isinstance(dur, (int, float)) or dur <= 0:
        dur = None
    else:
        dur = float(dur)
    item = {
        "url": raw_url,
        "id": vid_str,
        "title": str(entry.get("title") or vid_str or "Untitled").strip()[:200],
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
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
        item["timestamp"] = float(ts)
    ud = str(entry.get("upload_date") or "").strip()
    if len(ud) == 8 and ud.isdigit():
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
    elif ssl.OPENSSL_VERSION_INFO >= (1, 1, 1) and not ssl.OPENSSL_VERSION.startswith("LibreSSL"):
        ctx.set_ciphers(
            "@SECLEVEL=2:ECDH+AESGCM:ECDH+CHACHA20:ECDH+AES:DHE+AES:!aNULL:!eNULL:!aDSS:!SHA1:!AESCCM"
        )
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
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

        def read(self, amt=None):
            if self._closed:
                return b""
            if amt == 0:
                return b""
            data = self._resp.read(amt)
            if not data or self._resp.isclosed():
                self._eof = True
                self._release(reuse=True)
            return data

        def readline(self, limit=-1):
            if self._closed:
                return b""
            data = self._resp.readline(limit)
            if not data or self._resp.isclosed():
                self._eof = True
                self._release(reuse=True)
            return data

        def readinto(self, b):
            if self._closed:
                return 0
            n = self._resp.readinto(b)
            if not n or self._resp.isclosed():
                self._eof = True
                self._release(reuse=True)
            return n

        def close(self):
            if self._returned:
                return
            reuse = self._eof or self._resp.isclosed() or self.status in (204, 304)
            self._release(reuse=reuse)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

    return _PooledHTTPResponse()


def _make_keepalive_http_handler(base_http_handler, create_connection, pool, *, no_alpn=False, legacy_ssl=False):
    """Build a yt-dlp HTTPHandler subclass reusing TCP+TLS sockets across fragments/chunks."""
    import urllib.error

    class _KeepAliveHTTPHandler(base_http_handler):
        def _pooled_open(self, conn_factory, req, scheme, *, context=None):
            if req.headers.get("Ytdl-socks-proxy"):
                return self.do_open(conn_factory, req, **({"context": context} if context else {}))
            host_port = req.host
            if not host_port:
                raise urllib.error.URLError("no host given")
            headers = dict(req.unredirected_hdrs)
            headers.update({k: v for k, v in req.headers.items() if k not in headers})
            headers = {k.title(): v for k, v in headers.items()}
            headers["Connection"] = "keep-alive"
            headers.setdefault("Host", host_port)
            parsed = urllib.parse.urlsplit(req.get_full_url())
            hostname = parsed.hostname or host_port
            port = parsed.port or (443 if scheme == "https" else 80)
            pool_key = (scheme, hostname.lower(), port, bool(no_alpn), bool(legacy_ssl))
            method = req.get_method()
            data = req.data
            can_retry = method in ("GET", "HEAD", "OPTIONS") and data is None

            for attempt in range(2):
                conn = pool.take(pool_key)
                reused = conn is not None
                if conn is None:
                    conn = conn_factory(host_port, timeout=req.timeout)
                    conn._create_connection = create_connection
                    if self._source_address is not None:
                        conn.source_address = (self._source_address, 0)
                try:
                    conn.request(
                        method,
                        req.selector,
                        body=data,
                        headers=headers,
                        encode_chunked=req.has_header("Transfer-encoding"),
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

                wrapped = _make_pooled_response(resp, conn, pool, pool_key, req.get_full_url())
                if method == "HEAD" or resp.status in (204, 304):
                    wrapped._eof = True
                return wrapped
            raise urllib.error.URLError("Keep-alive retry exhausted")

        def http_open(self, req):
            if req.headers.get("Ytdl-socks-proxy"):
                return super().http_open(req)
            return self._pooled_open(http.client.HTTPConnection, req, "http")

        def https_open(self, req):
            if req.headers.get("Ytdl-socks-proxy"):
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


def _make_no_alpn_urllib_rh(UrllibRH):
    """Wrap UrllibRH with keep-alive pooling and HTTP 410 retry without ALPN http/1.1."""
    if not (hasattr(UrllibRH, "_make_sslcontext") and hasattr(UrllibRH, "_send")):
        return UrllibRH
    try:
        from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    except ImportError:
        return UrllibRH

    real_urllib_rh = None
    with contextlib.suppress(ImportError):
        from yt_dlp.networking import _urllib as _ydl_urllib_mod

        real_urllib_rh = _ydl_urllib_mod.UrllibRH

    class _NoAlpnRetryUrllibRH(UrllibRH):
        RH_KEY = getattr(UrllibRH, "RH_KEY", "Urllib")
        RH_NAME = getattr(UrllibRH, "RH_NAME", "urllib")

        def __init__(self, *args, **kwargs):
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
            if getattr(self._tls, "build_no_alpn", False):
                return _build_no_alpn_ssl_context(
                    self, legacy_ssl_support=legacy_ssl_support
                )
            return super()._make_sslcontext(legacy_ssl_support=legacy_ssl_support)

        def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None, no_alpn=False):
            prev = getattr(self._tls, "build_no_alpn", False)
            self._tls.build_no_alpn = bool(no_alpn)
            try:
                has_proxy = isinstance(proxies, dict) and any(v for v in proxies.values())
                if real_urllib_rh is not None and issubclass(UrllibRH, real_urllib_rh) and not has_proxy:
                    import urllib.request

                    from yt_dlp.networking._helper import create_connection
                    from yt_dlp.networking._urllib import (
                        DataHandler,
                        FileHandler,
                        FTPHandler,
                        HTTPCookieProcessor,
                        HTTPDefaultErrorHandler,
                        HTTPErrorProcessor,
                        HTTPHandler,
                        ProxyHandler,
                        RedirectHandler,
                        UnknownHandler,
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
                        DataHandler(),
                        UnknownHandler(),
                        HTTPDefaultErrorHandler(),
                        FTPHandler(),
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

        def _get_instance(self, **kwargs):
            kwargs["no_alpn"] = bool(getattr(self._tls, "no_alpn", False))
            with self._state_lock:
                return super()._get_instance(**kwargs)

        def _send(self, request):
            url = str(getattr(request, "url", "") or "")
            is_https = url.lower().startswith("https://")
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
            method = str(getattr(request, "method", "GET") or "GET").upper()
            can_retry = (
                is_https
                and method in ("GET", "HEAD", "OPTIONS")
                and getattr(request, "data", None) is None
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

    url = str(info.get("url") or "")
    if not url.lower().startswith(("http://", "https://")):
        return None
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
        if getattr(err, "status", None) in (429, 503):
            ra_s = 1.5
            if resp is not None and hasattr(resp, "headers"):
                ra_raw = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
                if ra_raw is not None:
                    try:
                        parsed_ra = float(str(ra_raw).strip())
                        if parsed_ra > 0 and parsed_ra == parsed_ra and parsed_ra != float("inf"):
                            ra_s = parsed_ra
                    except ValueError:
                        pass
            ydl._last_ranged_throttled = True
            time.sleep(min(5.0, max(0.0, ra_s)))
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
        if ctype.startswith(("text/html", "application/xhtml+xml")):
            raise ValueError("Server returned an HTML/challenge page instead of a playable video")
        if getattr(probe, "status", None) != 206:
            return None
        parsed_range = _parse_content_range_total(probe.headers.get("Content-Range"))
        if parsed_range is None:
            return None
        start_b, end_b, total = parsed_range
        if start_b != 0 or end_b != 0 or total < threshold_bytes:
            return None
        final_url = str(getattr(probe, "url", None) or url)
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

    fd = os.open(tmp_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    succeeded = False
    try:
        def _worker():
            while not abort_event.is_set():
                try:
                    start, end = work_q.get_nowait()
                except queue.Empty:
                    return
                pos = start
                for attempt in range(4):
                    if abort_event.is_set():
                        return
                    hdrs = {**req_headers, "Range": f"bytes={pos}-{end}"}
                    resp = None
                    try:
                        resp = ydl.urlopen(Request(final_url, headers=hdrs))
                        if getattr(resp, "status", None) in (429, 503):
                            ra = resp.headers.get("Retry-After")
                            if ra and str(ra).strip().isdigit():
                                val = float(ra)
                                with state_lock:
                                    retry_after[0] = val if retry_after[0] is None else max(retry_after[0], val)
                            throttled_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        if getattr(resp, "status", None) != 206:
                            fallback_event.set()
                            abort_event.set()
                            return
                        cr = _parse_content_range_total(resp.headers.get("Content-Range"))
                        if cr is None or cr[0] != pos or cr[2] != total:
                            fallback_event.set()
                            abort_event.set()
                            return
                        while pos <= end and not abort_event.is_set():
                            want = min(buffer_size, end - pos + 1)
                            data = resp.read(want)
                            if not data:
                                break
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
                        if abort_event.is_set():
                            return
                        if pos > end:
                            break
                        if attempt >= 3:
                            fallback_event.set()
                            abort_event.set()
                            return
                    except PermissionError as exc:
                        _record_fatal(exc)
                        return
                    except YdlHTTPError as err:
                        err_resp = getattr(err, "response", None)
                        ra = None
                        if err_resp is not None:
                            ra = err_resp.headers.get("Retry-After") if hasattr(err_resp, "headers") else None
                            with contextlib.suppress(OSError, ValueError):
                                err_resp.close()
                        status = getattr(err, "status", None)
                        if status in (429, 503):
                            if ra and str(ra).strip().isdigit():
                                val = float(ra)
                                with state_lock:
                                    retry_after[0] = val if retry_after[0] is None else max(retry_after[0], val)
                            throttled_event.set()
                            fallback_event.set()
                            abort_event.set()
                            return
                        if status in (416, 403, 405, 501):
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


def _make_guarded_cls(RedirectHandler, UrllibRH, YoutubeDL, *, height_cap, mode, source_cover=False):
    if not getattr(RedirectHandler.redirect_request, "_enc_guarded", False):
        redirect = RedirectHandler.redirect_request

        def checked_redirect(self, req, fp, code, msg, headers, newurl):
            try:
                authorize(urllib.parse.urljoin(req.full_url, newurl))
            except BaseException:
                if fp is not None:
                    with contextlib.suppress(OSError, ValueError):
                        fp.close()
                raise
            return redirect(self, req, fp, code, msg, headers, newurl)

        checked_redirect._enc_guarded = True
        RedirectHandler.redirect_request = checked_redirect

    safe_urllib_rh = _make_no_alpn_urllib_rh(UrllibRH)
    filehost_mod = _load_filehost_extractors()
    pornhub_mod = _load_pornhub_extractor()
    adapters_mod = _load_engine_adapters()

    class GuardedDL(YoutubeDL):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.recorded_meta = {}
            self.recorded_formats = []
            self.deferred_merge_files = []
            self._range_connections = 1
            self._range_threshold_bytes = 8 * 1024 * 1024
            self._range_reserve = 0
            self._range_buffer_size = _DEFAULT_BUFFER_SIZE
            self._last_ranged_throttled = False
            self._download_mode = ""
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
            authorize(req if isinstance(req, str) else req.url)
            return super().urlopen(req)

        def dl(self, name, info, subtitle=False, test=False):
            self._last_ranged_throttled = False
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
                    if self._last_ranged_throttled and "http_chunk_size" in self.params:
                        # Avoid hammering a 429/503 host with extra Range requests in HttpFD fallback.
                        self._download_mode = "http-single-throttled"
                        saved_chunk = self.params.pop("http_chunk_size")
                        try:
                            return super().dl(name, info, subtitle, test)
                        finally:
                            self.params["http_chunk_size"] = saved_chunk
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
                        "vcodec": str(f.get("vcodec") or "none"),
                        "acodec": str(f.get("acodec") or "none"),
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
            self.recorded_meta = {
                "id": str(info.get("id") or ""),
                "extractor": str(
                    info.get("extractor") or info.get("extractor_key") or ""
                ),
                "title": str(info.get("title") or "")[:200],
                "uploader": str(
                    info.get("uploader") or info.get("channel") or ""
                )[:120],
                "duration": float(info["duration"])
                if isinstance(info.get("duration"), (int, float))
                and not isinstance(info.get("duration"), bool)
                and info["duration"] > 0
                else None,
                "height": int(
                    info.get("height")
                    or max(
                        (int(f.get("height") or 0) for f in self.recorded_formats),
                        default=0,
                    )
                ),
            }
            if source_cover:
                self.recorded_meta["source_cover_urls"] = _source_cover_urls(info)
            return super().process_info(info)

    return GuardedDL


def _base_ydl_opts(config):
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
        "retries": 5,
        "fragment_retries": 5,
        "file_access_retries": 3,
        "retry_sleep_functions": {
            "http": _exp_sleep,
            "fragment": _exp_sleep,
            "extractor": _exp_sleep,
        },
        "enable_file_urls": False,
        "js_runtimes": {},
        "buffersize": buf_size,
        "noresizebuffer": True,
    }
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

    def __init__(self):
        self.last_error = ""

    def debug(self, msg):
        return

    def warning(self, msg):
        return

    def error(self, msg):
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


def _run_extract(GuardedDL, config):
    from yt_dlp.utils import DownloadError, UnsupportedError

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

    err_logger = _ErrorCaptureLogger()
    opts = _base_ydl_opts(config)
    opts.update(
        {
            "extract_flat": "in_playlist",
            "skip_download": True,
            "noplaylist": False,
            "ignoreerrors": "only_download",
            "playlistend": fetch_cap + 1,
            "retries": 3,
            "logger": err_logger,
        }
    )
    target_url = _normalize_url_scheme(config["url"])
    if registry_mod is not None:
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
            info = _try_generic_kvs_fallback(ydl, target_url, trigger_exc=ext_exc)
            if info is None:
                raise
        if not isinstance(info, dict):
            info = _try_generic_kvs_fallback(ydl, target_url, last_error=err_logger.last_error)
    if not isinstance(info, dict):
        payload = {"code": "failed", "message": "No metadata returned for URL"}
        if err_logger.last_error:
            payload["detail"] = err_logger.last_error
        emit_event("error", payload)
        sys.exit(1)

    fallback_extractor = str(
        info.get("extractor") or info.get("extractor_key") or info.get("ie_key") or ""
    )
    fallback_uploader = str(info.get("uploader") or info.get("channel") or "")
    collection_title = str(info.get("title") or "").strip()[:200]

    registry_mod = _load_media_registry()

    def _entry_dedup_keys(item):
        keys = set()
        ext_raw = str(item.get("extractor") or "").strip().lower()
        ext_k = registry_mod.canonical_extractor_name(ext_raw) if registry_mod is not None else ext_raw
        vid_k = str(item.get("id") or "").strip()
        if ext_k and vid_k:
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


def _run_download(GuardedDL, config):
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

    opts = _base_ydl_opts(config)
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
            "format_sort": ["res", "fps", "vcodec:h264:h265:hevc:vp9:av01", "hdr:12", "ext:mp4:m4a:mkv"],
            "noplaylist": True,
            "playlistend": 1,
            "concurrent_fragment_downloads": concurrent,
            "http_chunk_size": http_chunk_size,
            "hls_prefer_native": True,
            "fixup": "never",
            "outtmpl": "media.%(ext)s",
            "progress_hooks": [progress_hook],
            "skip_unavailable_fragments": False,
        }
    )

    target_url = _normalize_url_scheme(config["url"])
    registry_mod = _load_media_registry()
    if registry_mod is not None:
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
        try:
            code = ydl.download([target_url])
        except (UnsupportedError, DownloadError) as dl_exc:
            if height_cap is not None and "requested format is not available" in str(dl_exc).lower():
                # Retry once with width cap so portrait videos (e.g. 720x1280 under 720) succeed.
                portrait_opts = dict(opts)
                portrait_opts["format"] = f"bestvideo*[width<={height_cap}]+bestaudio/best[width<={height_cap}]"
                with GuardedDL(portrait_opts) as ydl_p:
                    active_ydl[0] = ydl_p
                    ydl_p._range_connections = range_conns
                    ydl_p._range_threshold_bytes = range_thresh
                    ydl_p._range_reserve = reserve
                    ydl_p._range_buffer_size = portrait_opts["buffersize"]
                    code = ydl_p.download([target_url])
                    ydl = ydl_p
            else:
                fallback_info = _try_generic_kvs_fallback(ydl, target_url, trigger_exc=dl_exc)
                if fallback_info is None:
                    raise
                ydl.process_ie_result(fallback_info, download=True)
                code = 0
        if code:
            emit_event(
                "error",
                {"code": "failed", "message": f"yt-dlp exited with status {code}"},
            )
            sys.exit(1)
        recorded_meta = ydl.recorded_meta
        recorded_formats = ydl.recorded_formats
        dl_mode = str(getattr(ydl, "_download_mode", "") or "yt-dlp")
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
                emit_event(
                    "error",
                    {
                        "code": "failed",
                        "message": "Server returned an HTML/challenge page instead of a playable video",
                    },
                )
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
    emit_event("result", {"files": files, "download_mode": dl_mode, **recorded_meta})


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
    try:
        config = json.loads(sys.stdin.readline())
        _append_extra_sys_path(config.get("extra_sys_path"))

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
        GuardedDL = _make_guarded_cls(
            RedirectHandler, UrllibRH, YoutubeDL, height_cap=height_cap, mode=mode,
            source_cover=config.get("source_cover") is True,
        )
        try:
            if mode == "extract":
                _run_extract(GuardedDL, config)
            else:
                _run_download(GuardedDL, config)
        except UnsupportedError:
            emit_event(
                "error",
                {"code": "unsupported", "message": "URL is not supported by yt-dlp"},
            )
            sys.exit(1)
        except DownloadError as exc:
            msg = str(exc)
            low = msg.lower()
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
            info = getattr(exc, "exc_info", None)
            cause = (info[1] if isinstance(info, tuple) and len(info) > 1 else None) or exc.__cause__
            status = getattr(cause, "status", None) or getattr(cause, "code", None)
            if type(status) is int and 100 <= status <= 599:
                payload["http_status"] = status
            resp_obj = getattr(cause, "response", None)
            resp_hdrs = getattr(resp_obj, "headers", None) if resp_obj is not None else getattr(cause, "headers", None)
            if resp_hdrs is not None and hasattr(resp_hdrs, "get"):
                ra_raw = resp_hdrs.get("Retry-After") or resp_hdrs.get("retry-after")
                if ra_raw is not None:
                    ra_txt = str(ra_raw).strip()
                    if ra_txt and len(ra_txt) <= 64 and "\r" not in ra_txt and "\n" not in ra_txt:
                        payload["retry_after"] = ra_txt
            detail = _sanitize_detail(msg, max_len=300)
            if detail:
                payload["detail"] = detail
            emit_event("error", payload)
            sys.exit(1)
        except PermissionError:
            emit_event(
                "error",
                {"code": "auth", "message": "Destination blocked by SSRF guard"},
            )
            sys.exit(1)
        except ValueError as exc:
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
                    {"code": "disk", "message": "Insufficient disk headroom"},
                )
            else:
                detail = _sanitize_detail(f"{type(exc).__name__}: {exc}", max_len=300)
                emit_event(
                    "error",
                    {"code": "failed", "message": "yt-dlp network or I/O error", "detail": detail},
                )
            sys.exit(1)
    except Exception as exc:  # noqa: BLE001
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


if __name__ == "__main__":
    main()
