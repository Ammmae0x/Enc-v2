"""Isolated yt-dlp process. The parent authorizes URLs and TCP destinations over stdio."""

import contextlib
import ipaddress
import itertools
import json
import os
import re
import ssl
import sys
import threading
import time
import traceback
import urllib.parse

_channel = threading.Lock()
_PROGRESS_INTERVAL = 0.4
_MAX_NO_ALPN_HOSTS = 128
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
            r"(?i)(?<![a-z0-9_])((?:api[_-]?key|access[_-]?token|auth(?:[_-]?token)?|token|secret|password|passwd|session(?:id)?|cookie|sig(?:nature)?|x-amz-signature|x-amz-security-token)\s*[=:]\s*)([^&\s;\"',]+)"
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


def _build_format_selector(height):
    if height is None or height == "best":
        return "bestvideo*+bestaudio/best"
    h = int(height)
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
    if not raw_url:
        return None
    extractor = str(
        entry.get("extractor")
        or entry.get("extractor_key")
        or entry.get("ie_key")
        or fallback_extractor
        or ""
    ).strip()
    vid = entry.get("id")
    vid_str = str(vid).strip() if vid is not None else ""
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


def _make_no_alpn_urllib_rh(UrllibRH):
    """Wrap UrllibRH to retry HTTPS HTTP 410 rejections once without ALPN http/1.1."""
    if not (hasattr(UrllibRH, "_make_sslcontext") and hasattr(UrllibRH, "_send")):
        return UrllibRH
    try:
        from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
    except ImportError:
        return UrllibRH

    class _NoAlpnRetryUrllibRH(UrllibRH):
        RH_KEY = getattr(UrllibRH, "RH_KEY", "Urllib")
        RH_NAME = getattr(UrllibRH, "RH_NAME", "urllib")

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._tls = threading.local()
            self._state_lock = threading.Lock()
            self._no_alpn_hosts = {}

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
                return super()._create_instance(
                    proxies=proxies,
                    cookiejar=cookiejar,
                    legacy_ssl_support=legacy_ssl_support,
                )
            finally:
                self._tls.build_no_alpn = prev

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


def _make_guarded_cls(RedirectHandler, UrllibRH, YoutubeDL, *, height_cap, mode):
    if not getattr(RedirectHandler.redirect_request, "_enc_guarded", False):
        redirect = RedirectHandler.redirect_request

        def checked_redirect(self, req, fp, code, msg, headers, newurl):
            authorize(urllib.parse.urljoin(req.full_url, newurl))
            return redirect(self, req, fp, code, msg, headers, newurl)

        checked_redirect._enc_guarded = True
        RedirectHandler.redirect_request = checked_redirect

    safe_urllib_rh = _make_no_alpn_urllib_rh(UrllibRH)

    class GuardedDL(YoutubeDL):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.recorded_meta = {}
            self.recorded_formats = []
            self.deferred_merge_files = []

        def save_cookies(self):
            # Never mutate or rewrite the user's cookies file from the sandbox.
            return

        def build_request_director(self, handlers, preferences=None):
            return super().build_request_director([safe_urllib_rh], preferences)

        def urlopen(self, req):
            authorize(req if isinstance(req, str) else req.url)
            return super().urlopen(req)

        def process_info(self, info):
            if mode == "extract":
                return super().process_info(info)
            if info.get("is_live"):
                raise ValueError("Live streams are not supported")
            req_formats = info.get("requested_formats")
            if isinstance(req_formats, (list, tuple)) and req_formats:
                for fmt in req_formats:
                    if not isinstance(fmt, dict):
                        continue
                    f_height = fmt.get("height") or 0
                    if height_cap is not None and f_height > height_cap:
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
                if height_cap is not None and (info.get("height") or 0) > height_cap:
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
            return super().process_info(info)

    return GuardedDL


def _base_ydl_opts(config):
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
        "buffersize": 65536,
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


def _run_extract(GuardedDL, config):
    max_items = max(1, min(500, int(config.get("max_items") or 50)))
    start = config.get("start")
    end = config.get("end")
    order = str(config.get("order") or "as-listed").lower()
    if start is not None:
        start = max(1, int(start))
    if end is not None:
        end = max(1, int(end))

    if order == "as-listed":
        fetch_cap = min(500, end if end is not None else ((start - 1 + max_items) if start else max_items))
    else:
        fetch_cap = 500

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
    with GuardedDL(opts) as ydl:
        info = ydl.extract_info(target_url, download=False)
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

    raw_entries = info.get("entries")
    entries = []
    truncated = False
    if raw_entries is not None:
        # Bound lazy generators so massive profile listings never blow RAM/time.
        sliced = list(itertools.islice(raw_entries, 0, fetch_cap + 1))
        if len(sliced) > fetch_cap:
            truncated = True
            sliced = sliced[:fetch_cap]
        for raw in sliced:
            item = _normalize_entry(
                raw,
                fallback_extractor=fallback_extractor,
                fallback_uploader=fallback_uploader,
            )
            if item is not None:
                entries.append(item)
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
    if len(selected) > max_items:
        truncated = True
        selected = selected[:max_items]

    emit_event(
        "result",
        {
            "kind": kind,
            "title": collection_title,
            "uploader": fallback_uploader[:120],
            "extractor": fallback_extractor[:80],
            "total_discovered": total_discovered,
            "truncated": truncated,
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
            },
            blocking=force,
        )

    opts = _base_ydl_opts(config)
    opts.update(
        {
            "format": _build_format_selector(height_cap),
            "format_sort": ["res", "fps", "hdr:12", "ext:mp4:m4a:mkv"],
            "noplaylist": True,
            "playlistend": 1,
            "concurrent_fragment_downloads": concurrent,
            "http_chunk_size": 10 * 1024 * 1024,
            "hls_prefer_native": True,
            "fixup": "never",
            "outtmpl": "media.%(ext)s",
            "progress_hooks": [progress_hook],
            "skip_unavailable_fragments": False,
        }
    )

    target_url = _normalize_url_scheme(config["url"])
    with GuardedDL(opts) as ydl:
        code = ydl.download([target_url])
        if code:
            emit_event(
                "error",
                {"code": "failed", "message": f"yt-dlp exited with status {code}"},
            )
            sys.exit(1)
        recorded_meta = ydl.recorded_meta
        recorded_formats = ydl.recorded_formats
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
    emit_event("result", {"files": files, **recorded_meta})


def main():
    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.networking._urllib import RedirectHandler, UrllibRH
        from yt_dlp.utils import DownloadError, UnsupportedError

        config = json.loads(sys.stdin.readline())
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
            RedirectHandler, UrllibRH, YoutubeDL, height_cap=height_cap, mode=mode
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
        except OSError:
            emit_event(
                "error",
                {"code": "disk", "message": "Insufficient disk headroom"},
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
