"""Native SSRF-guarded yt-dlp InfoExtractors for Gofile, Filester, and Bunkr.

Self-contained (stdlib + yt_dlp only) so ytdlp_worker.py can load it under `python3 -I`.
All HTTP traffic goes through the parent YoutubeDL instance's GuardedDL.urlopen().
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import re
import threading
import time
import urllib.parse
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_GOFILE_LANG = "en-US"
_GOFILE_FALLBACK_SALT = "12af056dacea0b"
_GOFILE_CACHE_TTL = 3600.0
_GOFILE_MAX_DEPTH = 4
_GOFILE_MAX_ITEMS = 1000
_BUNKR_MAX_PAGES = 50000
_BUNKR_MAX_ITEMS = 1000
_BUNKR_ALBUM_MAX_ITEMS = 50001
_MAX_EXTRACTOR_BODY_BYTES = 4 * 1024 * 1024


class _BoundedResponseReader:
    """Wrap a yt-dlp HTTP response handle so cumulative reads cannot exceed limit bytes."""

    def __init__(self, inner: Any, limit: int = _MAX_EXTRACTOR_BODY_BYTES) -> None:
        self._inner = inner
        self._limit = int(limit)
        self._bytes_read = 0

    def _raise_limit(self) -> None:
        self._close_inner()
        raise ExtractorError(
            f"Response exceeded the {self._limit // (1024 * 1024)} MiB limit",
            expected=True,
        )

    def _check_header_and_remaining(self) -> int:
        hdrs = getattr(self._inner, "headers", None)
        if hdrs is not None and hasattr(hdrs, "get"):
            cl_raw = str(hdrs.get("Content-Length") or hdrs.get("content-length") or "").strip()
            if cl_raw.isascii() and cl_raw.isdigit() and int(cl_raw) > self._limit:
                self._raise_limit()
        remaining = self._limit - self._bytes_read
        if remaining < 0:
            self._raise_limit()
        return remaining

    def read(self, amt: int | None = None) -> bytes:
        remaining = self._check_header_and_remaining()
        # A finite read must not consume a lookahead byte and discard it.
        # Probe past the limit only when the requested read would cross it.
        if amt == 0:
            return b""
        target = remaining + 1 if amt is None or amt < 0 else min(int(amt), remaining + 1)
        buf = bytearray()
        while len(buf) < target:
            want = min(65536, target - len(buf))
            if want <= 0:
                break
            chunk = self._inner.read(want)
            if not chunk:
                break
            buf.extend(chunk)
        self._bytes_read += len(buf)
        if self._bytes_read > self._limit:
            self._raise_limit()
        return bytes(buf)

    def readline(self, size: int | None = -1) -> bytes:
        remaining = self._check_header_and_remaining()
        if size == 0:
            return b""
        target = remaining + 1 if size is None or size < 0 else min(int(size), remaining + 1)
        data = self._inner.readline(target)
        if not data:
            return b""
        self._bytes_read += len(data)
        if self._bytes_read > self._limit:
            self._raise_limit()
        return bytes(data)

    def readinto(self, b: Any) -> int:
        self._check_header_and_remaining()
        with memoryview(b).cast("B") as view:
            if view.nbytes == 0:
                return 0
            data = self.read(view.nbytes)
            n = len(data)
            view[:n] = data
            return n

    def _close_inner(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except (OSError, ValueError):
                pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _BoundedResponseMixin:
    """Bound all InfoExtractor webpage/JSON reads under `python3 -I` for 1 GiB RAM safety."""

    _max_response_bytes = _MAX_EXTRACTOR_BODY_BYTES

    def _webpage_read_content(self, urlh, url_or_request, video_id, *args, **kwargs):
        if urlh is not None and callable(getattr(urlh, "read", None)):
            urlh = _BoundedResponseReader(urlh, self._max_response_bytes)
        return super()._webpage_read_content(urlh, url_or_request, video_id, *args, **kwargs)

BUNKR_DOMAINS = (
    "bunkr.cr",
    "bunkr.si",
    "bunkr.sk",
    "bunkr.black",
    "bunkr.cat",
    "bunkr.media",
    "bunkr.red",
    "bunkr.site",
    "bunkr.ws",
    "bunkrr.su",
    "bunkr.ph",
    "bunkr.pk",
    "bunkr.ps",
    "bunkr.fi",
    "bunkr.ac",
    "bunkr.ci",
    "bunkr.ax",
    "bunkr.ru",
    "bunkr.sx",
    # Live-verified Wave 3 official Bunkr mirrors (bunkr.info + SHA match)
    "bunkr.at",
    "bunkr.bi",
    "bunkr.by",
    "bunkr.cm",
    "bunkr.cx",
    "bunkr.lv",
    # Live-verified Wave 4 Bunkr mirrors & load-balancer redirector
    "bunkr.li",
    "bunkr.pw",
    "bunkr.tv",
    "bunkrrr.org",
    "bunkrr.fi",
    "bunkrr.xyz",
)
_BUNKR_DOMAINS_RE = "|".join(re.escape(d) for d in BUNKR_DOMAINS)
_BUNKR_DOMAINS_SET = frozenset(BUNKR_DOMAINS)
BALBUMS_DOMAINS = ("balbums.st",)
_BALBUMS_DOMAINS_RE = "|".join(re.escape(d) for d in BALBUMS_DOMAINS)
_BALBUMS_MAX_PAGES = 10
_BUNKR_SLUG_RE_PART = r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"

_VIDEO_EXTS = frozenset(
    {
        ".mp4",
        ".mkv",
        ".webm",
        ".mov",
        ".m4v",
        ".avi",
        ".ts",
        ".m2ts",
        ".flv",
        ".wmv",
        ".mpg",
        ".mpeg",
        ".3gp",
        ".ogv",
    }
)
_NON_VIDEO_EXTS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".bmp",
        ".svg",
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".gz",
        ".pdf",
        ".txt",
        ".mp3",
        ".m4a",
        ".aac",
        ".flac",
        ".wav",
        ".ogg",
    }
)

_FILES_CDN_FALLBACKS = (
    "https://cn1.filester.me",
    "https://p1.filester.me",
    "https://rs2.filester.me",
)

_GOFILE_SALT_RE = re.compile(r"'(?:\\x[0-9a-fA-F]{2}){10,20}'")
_GOFILE_HEX_BYTE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_GOFILE_HEX_LITERAL_RE = re.compile(r"['\"]([0-9a-f]{12,16})['\"]")
_BUNKR_DATE_RE = re.compile(r"(\d{2}):(\d{2}):(\d{2})\s+(\d{2})/(\d{2})/(\d{4})")
_BUNKR_PAGE_RE = re.compile(r"[?&]page=(\d+)")
_BUNKR_ITEM_HREF_RE = re.compile(rf"^/(?:f|v)/({_BUNKR_SLUG_RE_PART})/?$")
_BALBUMS_BUNKR_HREF_RE = re.compile(
    rf"^https?://(?:www\.)?(?P<host>{_BUNKR_DOMAINS_RE})/(?P<kind>a|f|v)/(?P<id>{_BUNKR_SLUG_RE_PART})/?$",
    re.IGNORECASE,
)
_JS_WALL_RE = re.compile(
    r"(?:just a moment\.\.\.|cf-browser-verification|challenge-platform|attention required!\s*\|\s*cloudflare"
    r"|ddos-guard|shield-challenge\.js|bunnyshield|cdn-challenge|establishing a secure connection)",
    re.IGNORECASE,
)
_SECRET_SCRUB_RE = re.compile(
    r"(?i)(?<![a-z0-9_])((?:accounttoken|token|ex|sig(?:nature)?|cookie|authorization)\s*[=:]\s*)([^&\s;\"',]+)"
)
_gofile_lock = threading.Lock()
_gofile_cache: dict[str, Any] = {
    "token": "",
    "token_ts": 0.0,
    "salt": "",
    "salt_ts": 0.0,
}


def _scrub_secret_text(text: Any) -> str:
    cleaned = _SECRET_SCRUB_RE.sub(r"\1[REDACTED]", str(text or ""))
    return " ".join(cleaned.split())[:240]


def _clear_gofile_cache() -> None:
    with _gofile_lock:
        _gofile_cache.update({"token": "", "token_ts": 0.0, "salt": "", "salt_ts": 0.0})


def _ext_from_name(name: str, mimetype: str = "") -> str:
    clean = urllib.parse.urlsplit(str(name or "")).path.lower().strip()
    if "." in clean:
        dot_ext = "." + clean.rsplit(".", 1)[-1]
        if dot_ext in _VIDEO_EXTS or dot_ext in _NON_VIDEO_EXTS:
            return dot_ext[1:]
    mime = str(mimetype or "").lower().split(";", 1)[0].strip()
    if mime.startswith("video/"):
        sub = mime.split("/", 1)[1]
        mapping = {
            "quicktime": "mov",
            "x-matroska": "mkv",
            "x-msvideo": "avi",
            "x-flv": "flv",
            "x-m4v": "m4v",
            "mp2t": "ts",
        }
        return mapping.get(sub, sub if sub.isalnum() else "mp4")
    return "mp4"


def _is_video_file(name: str, mimetype: str = "") -> bool:
    mime = str(mimetype or "").lower().split(";", 1)[0].strip()
    if mime.startswith("video/"):
        return True
    if mime and mime != "application/octet-stream" and mime.startswith(("image/", "audio/", "text/")):
        return False
    clean = urllib.parse.urlsplit(str(name or "")).path.lower().strip()
    if "." in clean:
        dot_ext = "." + clean.rsplit(".", 1)[-1]
        if dot_ext in _VIDEO_EXTS:
            return True
        if dot_ext in _NON_VIDEO_EXTS:
            return False
    return False


def _extract_gofile_salt(js_text: str) -> str | None:
    """Extract Gofile's hex-escaped (or literal) wt salt from /js/wt.obf.js."""
    for match in _GOFILE_SALT_RE.findall(str(js_text or "")):
        raw_bytes = bytes(int(h, 16) for h in _GOFILE_HEX_BYTE_RE.findall(match))
        candidate = raw_bytes.decode("ascii", errors="ignore")
        if re.fullmatch(r"[0-9a-f]{12,16}", candidate):
            return candidate
    for candidate in _GOFILE_HEX_LITERAL_RE.findall(str(js_text or "")):
        if re.fullmatch(r"[0-9a-f]{12,16}", candidate):
            return candidate
    return None


def compute_gofile_wt(
    ua: str,
    lang: str,
    token: str,
    salt: str,
    *,
    now: float | None = None,
) -> str:
    bucket = int((time.time() if now is None else now) // 14400)
    payload = f"{ua}::{lang}::{token}::{bucket}::{salt}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_bunkr_date(text: str) -> tuple[float | None, str | None]:
    m = _BUNKR_DATE_RE.search(str(text or ""))
    if not m:
        return None, None
    hh, mm, ss, day, month, year = (int(g) for g in m.groups())
    try:
        dt = datetime(year, month, day, hh, mm, ss, tzinfo=UTC)
    except ValueError:
        return None, None
    return dt.timestamp(), f"{year:04d}{month:02d}{day:02d}"


def decrypt_bunkr_vs_url(encrypted_b64: str, timestamp: float) -> str:
    """Decrypt legacy Bunkr /api/vs XOR-encrypted media URL."""
    key = f"SECRET_KEY_{int(timestamp) // 3600}".encode()
    raw = base64.b64decode(encrypted_b64)
    decoded = bytes(b ^ key[i % len(key)] for i, b in enumerate(raw))
    return decoded.decode("utf-8")


def _append_query_params(url: str, params: dict[str, str]) -> str:
    parsed = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    merged = [(k, v) for k, v in existing if k not in params]
    merged.extend(params.items())
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(merged), parsed.fragment)
    )


def _unescape_js_string(raw: str) -> str:
    return raw.replace(r"\/", "/").replace(r'\"', '"').replace(r"\'", "'")


def is_bunkr_album_url(raw_url: str) -> bool:
    parsed = urllib.parse.urlsplit(str(raw_url or "").strip())
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in BUNKR_DOMAINS:
        return False
    return bool(re.match(r"^/a/[A-Za-z0-9_-]+/?$", parsed.path or ""))


class _BunkrAlbumParser(HTMLParser):
    """Parse Bunkr album cards strictly outside <script>/<style> tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self._in_script_or_style = 0
        self._in_title = False
        self._in_h1 = False
        self._card_depth = 0
        self._cur: dict[str, Any] | None = None
        self._capture_field: str | None = None
        self._capture_depth = 0

    def _start_card(self, attrs_dict: dict[str, str]) -> None:
        self._card_depth = 1
        self._cur = {
            "title_attr": attrs_dict.get("title") or "",
            "kind": "",
            "name_parts": [],
            "date_parts": [],
            "href": "",
        }
        self._capture_field = None
        self._capture_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attrs_d = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attrs_d.get("class", "").split())

        if tag_l in ("script", "style"):
            self._in_script_or_style += 1
            return
        if self._in_script_or_style:
            return
        if tag_l == "title":
            self._in_title = True
        elif tag_l == "h1":
            self._in_h1 = True

        if self._cur is None:
            if tag_l == "div" and "theItem" in classes:
                self._start_card(attrs_d)
            return

        if tag_l not in ("img", "br", "hr", "input", "meta", "link", "source"):
            self._card_depth += 1

        if "type-Video" in classes:
            self._cur["kind"] = "video"
        elif any(c in classes for c in ("type-Image", "type-Audio", "type-File")) and not self._cur["kind"]:
            self._cur["kind"] = "other"

        if "theName" in classes and self._capture_field is None:
            self._capture_field = "name_parts"
            self._capture_depth = self._card_depth
        elif "theDate" in classes and self._capture_field is None:
            self._capture_field = "date_parts"
            self._capture_depth = self._card_depth

        if tag_l == "a" and not self._cur["href"]:
            href = attrs_d.get("href", "").strip()
            if _BUNKR_ITEM_HREF_RE.match(href):
                self._cur["href"] = href

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in ("script", "style"):
            if self._in_script_or_style > 0:
                self._in_script_or_style -= 1
            return
        if self._in_script_or_style:
            return
        if tag_l == "title":
            self._in_title = False
        elif tag_l == "h1":
            self._in_h1 = False

        if self._cur is None:
            return
        if tag_l in ("img", "br", "hr", "input", "meta", "link", "source"):
            return

        if self._capture_field is not None and self._card_depth == self._capture_depth:
            self._capture_field = None
            self._capture_depth = 0
        self._card_depth -= 1
        if self._card_depth <= 0:
            href = self._cur["href"]
            if href:
                name = " ".join("".join(self._cur["name_parts"]).split()) or self._cur["title_attr"].strip()
                self.items.append(
                    {
                        "href": href,
                        "kind": self._cur["kind"],
                        "name": name,
                        "date": " ".join("".join(self._cur["date_parts"]).split()),
                    }
                )
            self._cur = None
            self._card_depth = 0

    def handle_data(self, data: str) -> None:
        if self._in_script_or_style or not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        if self._cur is not None and self._capture_field is not None:
            self._cur[self._capture_field].append(data)


def _parse_bunkr_album_page(
    page_html: str, host: str
) -> tuple[str, list[dict[str, Any]], int, tuple[str, ...]]:
    """Return (album_title, video_entries, max_page_seen, raw_item_slugs) from a Bunkr album page."""
    parser = _BunkrAlbumParser()
    parser.feed(page_html)
    parser.close()

    h1 = " ".join("".join(parser.h1_parts).split()).strip()
    raw_title = " ".join("".join(parser.title_parts).split()).strip()
    title = h1 or re.sub(r"\s*\|\s*Bunkr.*$", "", raw_title, flags=re.IGNORECASE).strip() or "Bunkr Album"

    raw_ids: list[str] = []
    raw_seen: set[str] = set()
    videos: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in parser.items:
        href = item["href"]
        m = _BUNKR_ITEM_HREF_RE.match(href)
        if not m:
            continue
        slug = m.group(1)
        if slug not in raw_seen:
            raw_seen.add(slug)
            raw_ids.append(slug)
        if slug in seen:
            continue
        name = item["name"] or slug
        is_video = item["kind"] == "video" or (item["kind"] == "" and _is_video_file(name))
        if not is_video:
            continue
        seen.add(slug)
        ts, ud = _parse_bunkr_date(item["date"])
        entry: dict[str, Any] = {
            "_type": "url",
            "id": slug,
            "url": f"https://{host}/f/{slug}",
            "title": name[:200],
            "ie_key": "Bunkr",
        }
        if ts is not None:
            entry["timestamp"] = ts
        if ud is not None:
            entry["upload_date"] = ud
        videos.append(entry)

    max_page = 1
    for p_str in _BUNKR_PAGE_RE.findall(page_html):
        try:
            max_page = max(max_page, int(p_str))
        except ValueError:
            continue
    return title, videos, min(max_page, _BUNKR_MAX_PAGES), tuple(raw_ids)


def parse_bunkr_album_html(page_html: str, host: str) -> tuple[str, list[dict[str, Any]], int]:
    """Return (album_title, video_entries, max_page_seen) from a Bunkr album page."""
    title, videos, max_page, _raw_ids = _parse_bunkr_album_page(page_html, host)
    return title, videos, max_page


class GofileIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "gofile"
    _VALID_URL = r"https?://(?:www\.)?gofile\.io/d/(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _existing_cookie_token(self) -> str:
        cj = getattr(self._downloader, "cookiejar", None)
        if cj is None:
            return ""
        for cookie in cj:
            raw_domain = (getattr(cookie, "domain", None) or "").strip().lower().lstrip(".")
            if (
                cookie.name == "accountToken"
                and (raw_domain == "gofile.io" or raw_domain.endswith(".gofile.io"))
                and cookie.value
            ):
                return str(cookie.value)
        return ""

    def _get_guest_token(self, ua: str, *, force_refresh: bool = False) -> str:
        if not force_refresh:
            existing = self._existing_cookie_token()
            if existing:
                return existing
        now = time.monotonic()
        with _gofile_lock:
            if (
                not force_refresh
                and _gofile_cache["token"]
                and (now - _gofile_cache["token_ts"]) < _GOFILE_CACHE_TTL
            ):
                return _gofile_cache["token"]

        try:
            resp = self._download_json(
                "https://api.gofile.io/accounts",
                None,
                note="Creating Gofile guest token",
                data=b"",
                headers={"User-Agent": ua, "Origin": "https://gofile.io", "Referer": "https://gofile.io/"},
            )
        except ExtractorError as exc:
            raise ExtractorError(
                f"Gofile guest account creation failed: {_scrub_secret_text(exc)}",
                expected=True,
            ) from exc

        data = resp.get("data") if isinstance(resp, dict) else None
        token = str(data.get("token") or "").strip() if isinstance(data, dict) else ""
        if not token:
            raise ExtractorError("Gofile did not return an account token", expected=True)
        with _gofile_lock:
            _gofile_cache["token"] = token
            _gofile_cache["token_ts"] = time.monotonic()
        return token

    def _get_wt_salt(self, ua: str, *, force_refresh: bool = False) -> str:
        now = time.monotonic()
        with _gofile_lock:
            if (
                not force_refresh
                and _gofile_cache["salt"]
                and (now - _gofile_cache["salt_ts"]) < _GOFILE_CACHE_TTL
            ):
                return _gofile_cache["salt"]

        salt = _GOFILE_FALLBACK_SALT
        try:
            js_text = self._download_webpage(
                "https://gofile.io/js/wt.obf.js",
                None,
                note="Fetching Gofile website token script",
                headers={"User-Agent": ua, "Referer": "https://gofile.io/"},
                fatal=False,
            )
            if js_text:
                parsed = _extract_gofile_salt(js_text)
                if parsed:
                    salt = parsed
        except ExtractorError:
            salt = _GOFILE_FALLBACK_SALT

        with _gofile_lock:
            _gofile_cache["salt"] = salt
            _gofile_cache["salt_ts"] = time.monotonic()
        return salt

    def _fetch_content(self, content_id: str, ua: str, *, allow_refresh: bool = True) -> tuple[dict[str, Any], str]:
        token = self._get_guest_token(ua)
        salt = self._get_wt_salt(ua)
        for attempt in range(2):
            wt = compute_gofile_wt(ua, _GOFILE_LANG, token, salt)
            api_url = (
                f"https://api.gofile.io/contents/{urllib.parse.quote(content_id, safe='')}"
                "?cache=true&sortField=createTime&sortDirection=1"
            )
            try:
                resp = self._download_json(
                    api_url,
                    content_id,
                    note="Fetching Gofile metadata",
                    headers={
                        "User-Agent": ua,
                        "Authorization": f"Bearer {token}",
                        "X-Website-Token": wt,
                        "X-BL": _GOFILE_LANG,
                        "Origin": "https://gofile.io",
                        "Referer": "https://gofile.io/",
                    },
                    fatal=True,
                )
            except ExtractorError as exc:
                msg = str(exc)
                is_auth_refresh = bool(
                    re.search(r"(?i)\b(?:http|status|error)\s*(?:code\s*)?(?:401|403)\b|error-notpremium|notpremium", msg)
                )
                if allow_refresh and attempt == 0 and is_auth_refresh:
                    token = self._get_guest_token(ua, force_refresh=True)
                    salt = self._get_wt_salt(ua, force_refresh=True)
                    continue
                raise ExtractorError(
                    f"Gofile metadata request failed: {_scrub_secret_text(msg)}",
                    expected=True,
                ) from exc

            if not isinstance(resp, dict):
                raise ExtractorError("Gofile returned invalid metadata", expected=True)
            status = str(resp.get("status") or "").strip()
            if status == "ok":
                data = resp.get("data")
                if not isinstance(data, dict):
                    raise ExtractorError("Gofile returned empty metadata", expected=True)
                return data, token
            if allow_refresh and attempt == 0 and status == "error-notPremium":
                token = self._get_guest_token(ua, force_refresh=True)
                salt = self._get_wt_salt(ua, force_refresh=True)
                continue
            status_messages = {
                "error-notFound": "Gofile link not found or expired",
                "error-passwordRequired": "Gofile link is password-protected",
                "error-passwordWrong": "Incorrect password for Gofile link",
                "error-notPublic": "Gofile content is private",
                "error-notPremium": "Gofile rejected website token",
            }
            raise ExtractorError(
                status_messages.get(status, f"Gofile API error: {_scrub_secret_text(status)}"),
                expected=True,
            )
        raise ExtractorError("Gofile metadata request failed after retry", expected=True)

    def _collect_videos(
        self,
        root_code: str,
        node: dict[str, Any],
        ua: str,
        *,
        depth: int = 0,
        out: list[dict[str, Any]] | None = None,
        visited: set[str] | None = None,
        requests_used: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        if out is None:
            out = []
        if visited is None:
            visited = set()
        if requests_used is None:
            requests_used = [0]
        if len(out) >= _GOFILE_MAX_ITEMS:
            return out
        node_id = str(node.get("id") or "").strip()
        if node_id:
            if node_id in visited:
                return out
            visited.add(node_id)
        if node.get("canAccess") is False:
            raise ExtractorError("Gofile link is password-protected or inaccessible", expected=True)
        ntype = str(node.get("type") or "").lower()
        if ntype == "file":
            name = str(node.get("name") or node.get("id") or "video.mp4")
            mime = str(node.get("mimetype") or "")
            link = str(node.get("link") or "")
            if link and _is_video_file(name, mime):
                out.append(node)
            return out
        if ntype != "folder" or depth >= _GOFILE_MAX_DEPTH:
            return out
        children = node.get("children")
        if not isinstance(children, dict):
            return out
        for child in children.values():
            if len(out) >= _GOFILE_MAX_ITEMS:
                break
            if not isinstance(child, dict):
                continue
            ctype = str(child.get("type") or "").lower()
            if ctype == "file":
                self._collect_videos(
                    root_code, child, ua, depth=depth + 1, out=out, visited=visited, requests_used=requests_used
                )
            elif ctype == "folder" and depth + 1 < _GOFILE_MAX_DEPTH:
                child_id = str(child.get("id") or "").strip()
                if child_id and child_id in visited:
                    continue
                if child.get("children"):
                    self._collect_videos(
                        root_code, child, ua, depth=depth + 1, out=out, visited=visited, requests_used=requests_used
                    )
                elif child_id and requests_used[0] < 64:
                    requests_used[0] += 1
                    sub_data, _ = self._fetch_content(child_id, ua)
                    self._collect_videos(
                        root_code, sub_data, ua, depth=depth + 1, out=out, visited=visited, requests_used=requests_used
                    )
        return out

    def _file_info_dict(
        self,
        node: dict[str, Any],
        token: str,
        ua: str,
        *,
        item_id: str,
        webpage_url: str,
    ) -> dict[str, Any]:
        name = str(node.get("name") or item_id)
        mime = str(node.get("mimetype") or "")
        link = str(node.get("link") or "").strip()
        if not link:
            raise ExtractorError("Gofile video link is missing", expected=True)
        if not _is_video_file(name, mime):
            raise ExtractorError("Gofile link does not contain a video file", expected=True)
        # Scope accountToken strictly to .gofile.io via cookiejar (never in http_headers/logs).
        self._set_cookie(".gofile.io", "accountToken", token)
        info: dict[str, Any] = {
            "id": item_id,
            "title": name,
            "ext": _ext_from_name(name, mime),
            "url": link,
            "webpage_url": webpage_url,
            "http_headers": {
                "User-Agent": ua,
                "Referer": "https://gofile.io/",
            },
        }
        size = node.get("size")
        if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
            info["filesize"] = int(size)
        ts = node.get("createTime")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            info["timestamp"] = float(ts)
        thumb = node.get("thumbnail")
        if isinstance(thumb, str) and thumb.startswith(("http://", "https://")):
            info["thumbnail"] = thumb
        return info

    def _real_extract(self, url: str) -> dict[str, Any]:
        content_id = self._match_id(url)
        parsed = urllib.parse.urlsplit(url)
        qparams = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=False))
        target_child_id = qparams.get("gofile_item", "").strip()
        ua = self._effective_ua()

        data, token = self._fetch_content(content_id, ua)
        if data.get("canAccess") is False:
            raise ExtractorError("Gofile link is password-protected or inaccessible", expected=True)

        ntype = str(data.get("type") or "").lower()
        if ntype == "file":
            return self._file_info_dict(
                data,
                token,
                ua,
                item_id=str(data.get("id") or content_id),
                webpage_url=f"https://gofile.io/d/{content_id}",
            )

        videos = self._collect_videos(content_id, data, ua)
        if not videos:
            raise ExtractorError("No video files found in Gofile folder", expected=True)

        if target_child_id:
            match = next((v for v in videos if str(v.get("id") or "") == target_child_id), None)
            if match is None:
                raise ExtractorError("Requested Gofile video was not found in folder", expected=True)
            return self._file_info_dict(
                match,
                token,
                ua,
                item_id=target_child_id,
                webpage_url=f"https://gofile.io/d/{content_id}?gofile_item={urllib.parse.quote(target_child_id, safe='')}",
            )

        def _fallback_item_id(node: dict[str, Any]) -> str:
            seed = f"{node.get('link') or ''}|{node.get('name') or ''}"
            return f"{content_id}:{hashlib.sha256(seed.encode('utf-8', errors='ignore')).hexdigest()[:8]}"

        if self.get_param("extract_flat"):
            entries = []
            for v in videos:
                vid = str(v.get("id") or "").strip()
                vname = str(v.get("name") or vid or "video.mp4")
                item_url = (
                    f"https://gofile.io/d/{content_id}?gofile_item={urllib.parse.quote(vid, safe='')}"
                    if vid
                    else f"https://gofile.io/d/{content_id}"
                )
                entry: dict[str, Any] = {
                    "_type": "url",
                    "id": vid or _fallback_item_id(v),
                    "url": item_url,
                    "title": vname[:200],
                    "ie_key": "Gofile",
                }
                ts = v.get("createTime")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
                    entry["timestamp"] = float(ts)
                entries.append(entry)
            return self.playlist_result(entries, playlist_id=content_id, playlist_title=str(data.get("name") or content_id))

        if len(videos) == 1:
            v = videos[0]
            vid = str(v.get("id") or "").strip() or content_id
            return self._file_info_dict(
                v,
                token,
                ua,
                item_id=vid,
                webpage_url=f"https://gofile.io/d/{content_id}",
            )

        entries = []
        for v in videos:
            vid = str(v.get("id") or "").strip()
            item_id = vid or _fallback_item_id(v)
            wp_url = (
                f"https://gofile.io/d/{content_id}?gofile_item={urllib.parse.quote(vid, safe='')}"
                if vid
                else f"https://gofile.io/d/{content_id}"
            )
            entries.append(
                self._file_info_dict(
                    v,
                    token,
                    ua,
                    item_id=item_id,
                    webpage_url=wp_url,
                )
            )
        return self.playlist_result(entries, playlist_id=content_id, playlist_title=str(data.get("name") or content_id))


class FilesterIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "filester"
    _VALID_URL = r"https?://(?:www\.)?(?P<host>filester\.(?:si|me|gg|sh))/d/(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _request_token(self, host: str, slug: str, ua: str, endpoint: str) -> dict[str, Any]:
        payload = json.dumps({"file_slug": slug}).encode("utf-8")
        return self._download_json(
            f"https://{host}{endpoint}",
            slug,
            note=f"Requesting Filester link ({endpoint.rsplit('/', 1)[-1]})",
            data=payload,
            headers={
                "User-Agent": ua,
                "Content-Type": "application/json",
                "Origin": f"https://{host}",
                "Referer": f"https://{host}/d/{slug}",
            },
        )

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower()
        slug = mobj.group("id")
        ua = self._effective_ua()

        webpage = self._download_webpage(
            f"https://{host}/d/{slug}",
            slug,
            note="Downloading Filester page",
            headers={"User-Agent": ua},
        )
        og_title = self._og_search_title(webpage, default=None) or self._html_search_regex(
            r"<title[^>]*>(.*?)(?:\s*\|\s*filester\.[^<]*)?</title>",
            webpage,
            "title",
            default=slug,
        )
        og_title = html.unescape(str(og_title or slug)).strip()
        og_thumb = self._og_search_thumbnail(webpage, default=None)

        token_data: dict[str, Any] | None = None
        last_err = ""
        for endpoint in ("/v2/api/public/download", "/v2/api/public/view"):
            try:
                candidate = self._request_token(host, slug, ua, endpoint)
                if (
                    isinstance(candidate, dict)
                    and isinstance(candidate.get("file"), str)
                    and candidate["file"].strip()
                    and isinstance(candidate.get("token"), str)
                    and candidate["token"].strip()
                ):
                    token_data = candidate
                    break
            except ExtractorError as exc:
                last_err = _scrub_secret_text(exc)
                cause = getattr(exc, "cause", None) or exc.__cause__
                status = getattr(exc, "status", None) or getattr(cause, "status", None)
                low_err = last_err.lower()
                if status in (401, 403, 404, 410, 429) or re.search(
                    r"\b(?:http(?:/\d(?:\.\d)?)?\s*(?:error\s*)?|status\s*[:=]?\s*)(?:401|403|404|410|429)\b"
                    r"|cloudflare|turnstile|ddos-guard|captcha|js challenge",
                    low_err,
                ):
                    raise
        if not token_data:
            raise ExtractorError(
                last_err or "Filester failed to generate a download link",
                expected=True,
            )

        file_name = str(token_data.get("name") or og_title or slug).strip()
        fn_path = urllib.parse.urlsplit(file_name).path.lower().strip()
        fn_has_non_video_ext = "." in fn_path and ("." + fn_path.rsplit(".", 1)[-1]) in _NON_VIDEO_EXTS
        if fn_has_non_video_ext or (not _is_video_file(file_name) and not _is_video_file(og_title)):
            raise ExtractorError("Filester link does not contain a video file", expected=True)

        server = str(token_data.get("server") or "").strip().rstrip("/")
        srv_p = urllib.parse.urlsplit(server)
        if (
            srv_p.scheme.lower() != "https"
            or not srv_p.hostname
            or srv_p.username is not None
            or srv_p.password is not None
        ):
            server = _FILES_CDN_FALLBACKS[0]
        file_id = urllib.parse.quote(token_data["file"].strip().lstrip("/"), safe="/-._")
        token_q = urllib.parse.quote(token_data["token"].strip(), safe="")
        dl_url = f"{server}/v2/{file_id}?token={token_q}&download=true"
        if file_name:
            dl_url += f"&n={urllib.parse.quote(file_name, safe='')}"

        info: dict[str, Any] = {
            "id": slug,
            "title": file_name,
            "ext": _ext_from_name(file_name),
            "url": dl_url,
            "webpage_url": f"https://{host}/d/{slug}",
            "http_headers": {
                "User-Agent": ua,
                "Referer": f"https://{host}/",
            },
        }
        if isinstance(og_thumb, str) and og_thumb.startswith(("http://", "https://")):
            info["thumbnail"] = og_thumb
        return info


class BunkrAlbumIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "bunkr:album"
    _VALID_URL = rf"https?://(?:www\.)?(?P<host>{_BUNKR_DOMAINS_RE})/a/(?P<id>[A-Za-z0-9_-]+)"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _download_album_page(self, url, slug, *, note, headers):
        response = self._request_webpage(url, slug, note=note, headers=headers)
        limit = 4 * 1024 * 1024
        try:
            hdrs = getattr(response, "headers", None)
            if hdrs is not None and hasattr(hdrs, "get"):
                cl_raw = str(hdrs.get("Content-Length") or hdrs.get("content-length") or "").strip()
                if cl_raw.isascii() and cl_raw.isdigit() and int(cl_raw) > limit:
                    raise ExtractorError("Bunkr album page exceeded the 4 MiB limit", expected=True)
            chunks = bytearray()
            while len(chunks) <= limit:
                chunk = response.read(min(65536, limit + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            if len(chunks) > limit:
                raise ExtractorError("Bunkr album page exceeded the 4 MiB limit", expected=True)
            return chunks.decode("utf-8", errors="replace")
        finally:
            response.close()

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower()
        slug = mobj.group("id")
        ua = self._effective_ua()

        playlist_end = self.get_param("playlistend")
        fetch_cap = (
            min(_BUNKR_ALBUM_MAX_ITEMS, max(1, int(playlist_end)))
            if isinstance(playlist_end, int) and playlist_end > 0
            else _BUNKR_ALBUM_MAX_ITEMS
        )

        entries: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_pages: set[tuple[str, ...]] = set()
        album_title = slug
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        try:
            page = int(params.get("page", ["1"])[0])
        except ValueError:
            page = 1
        if not 1 <= page <= _BUNKR_MAX_PAGES:
            raise ExtractorError(
                f"Bunkr page must be between 1 and {_BUNKR_MAX_PAGES}", expected=True
            )
        first_page = page
        max_page = page

        while page <= max_page and page <= _BUNKR_MAX_PAGES and len(entries) < fetch_cap:
            page_url = f"https://{host}/a/{slug}" if page == 1 else f"https://{host}/a/{slug}?page={page}"
            page_html = self._download_album_page(
                page_url,
                slug,
                note=f"Downloading Bunkr album page {page}",
                headers={"User-Agent": ua, "Referer": f"https://{host}/"},
            )
            title, page_videos, page_max, raw_ids = _parse_bunkr_album_page(page_html, host)
            if page == first_page:
                album_title = title
            max_page = max(max_page, page_max)
            if not raw_ids or raw_ids in seen_pages:
                break
            seen_pages.add(raw_ids)
            for item in page_videos:
                if item["id"] in seen_ids:
                    continue
                seen_ids.add(item["id"])
                entries.append(item)
                if len(entries) >= fetch_cap:
                    break
            page += 1

        if not entries:
            raise ExtractorError("No video files found in Bunkr album", expected=True)
        return self.playlist_result(entries, playlist_id=slug, playlist_title=album_title)


class BunkrIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "bunkr"
    _VALID_URL = rf"https?://(?:www\.)?(?P<host>{_BUNKR_DOMAINS_RE})/(?P<kind>f|v)/(?P<id>{_BUNKR_SLUG_RE_PART})"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _resolve_signed_cdn(self, js_cdn: str, sign_url: str, host: str, slug: str, ua: str) -> str:
        parsed = urllib.parse.urlsplit(js_cdn)
        path = urllib.parse.unquote(parsed.path or "")
        if not path:
            raise ExtractorError("Bunkr CDN path is empty", expected=True)
        sign_parsed = urllib.parse.urlsplit(sign_url)
        if sign_parsed.scheme.lower() != "https":
            raise ExtractorError("Bunkr sign endpoint must use HTTPS", expected=True)
        req_url = _append_query_params(sign_url, {"path": path})
        signed = self._download_json(
            req_url,
            slug,
            note="Signing Bunkr CDN URL",
            headers={
                "User-Agent": ua,
                "Origin": f"https://{host}",
                "Referer": f"https://{host}/",
            },
        )
        if not isinstance(signed, dict):
            raise ExtractorError("Bunkr sign endpoint returned incomplete token", expected=True)
        token = str(signed.get("token") or "").strip()
        ex = str(signed.get("ex") or "").strip()
        if not token or not ex:
            raise ExtractorError("Bunkr sign endpoint returned incomplete token", expected=True)
        return _append_query_params(js_cdn, {"token": token, "ex": ex})

    def _resolve_vs_api(self, file_id: str, host: str, slug: str, ua: str) -> str | None:
        resp = self._download_json(
            f"https://{host}/api/vs",
            slug,
            note="Resolving Bunkr legacy media URL",
            data=json.dumps({"id": file_id}).encode("utf-8"),
            headers={
                "User-Agent": ua,
                "Content-Type": "application/json",
                "Origin": f"https://{host}",
                "Referer": f"https://{host}/f/{slug}",
            },
            fatal=False,
        )
        if not isinstance(resp, dict) or not resp.get("url"):
            return None
        raw_url = str(resp["url"])
        if resp.get("encrypted") and resp.get("timestamp") is not None:
            raw_ts = resp["timestamp"]
            if isinstance(raw_ts, bool):
                return None
            if isinstance(raw_ts, float) and not math.isfinite(raw_ts):
                return None
            try:
                return decrypt_bunkr_vs_url(raw_url, raw_ts)
            except (TypeError, ValueError, OverflowError, UnicodeDecodeError):
                return None
        return raw_url

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower()
        kind = mobj.group("kind") or "f"
        slug = mobj.group("id")
        ua = self._effective_ua()

        page_html = self._download_webpage(
            f"https://{host}/{kind}/{slug}",
            slug,
            note="Downloading Bunkr file page",
            headers={"User-Agent": ua, "Referer": f"https://{host}/"},
        )
        raw_title = self._html_search_regex(
            (r"<h1[^>]*>(.*?)</h1>", r"<title[^>]*>(.*?)</title>"),
            page_html,
            "title",
            default=slug,
        )
        title = re.sub(r"\s*\|\s*Bunkr.*$", "", html.unescape(str(raw_title or slug))).strip() or slug

        m_cdn = re.search(r'(?:var|let|const)\s+jsCDN\s*=\s*(["\'])([^"\']+)\1', page_html)
        m_sign = re.search(r'(?:var|let|const)\s+signUrl\s*=\s*(["\'])([^"\']+)\1', page_html)
        m_type = re.search(r'(?:var|let|const)\s+jsType\s*=\s*(["\'])([^"\']+)\1', page_html)
        m_fid = re.search(r'data-file-id=["\'](\d+)["\']', page_html)
        m_cover = re.search(r'(?:var|let|const)\s+videoCoverUrl\s*=\s*(["\'])([^"\']+)\1', page_html)
        m_dl_href = re.search(
            r'href=["\'](https?://dl\.[^"\']+/file/\d+)["\']',
            page_html,
            re.IGNORECASE,
        )

        js_cdn = _unescape_js_string(m_cdn.group(2)) if m_cdn else ""
        sign_url = _unescape_js_string(m_sign.group(2)) if m_sign else ""
        js_type = _unescape_js_string(m_type.group(2)) if m_type else ""
        file_id = m_fid.group(1) if m_fid else ""

        if not _is_video_file(title, js_type) and not _is_video_file(js_cdn, js_type):
            raise ExtractorError("Bunkr item is not a video", expected=True)

        media_url = ""
        if js_cdn and sign_url:
            media_url = self._resolve_signed_cdn(js_cdn, sign_url, host, slug, ua)
        elif js_cdn:
            media_url = js_cdn

        if not media_url and file_id:
            vs_url = self._resolve_vs_api(file_id, host, slug, ua)
            if vs_url:
                media_url = vs_url
        if not media_url and m_dl_href:
            media_url = m_dl_href.group(1)
        if not media_url:
            raise ExtractorError("Could not resolve Bunkr video download URL", expected=True)

        info: dict[str, Any] = {
            "id": slug,
            "title": title[:200],
            "ext": _ext_from_name(js_cdn or title, js_type),
            "url": media_url,
            "webpage_url": f"https://{host}/{kind}/{slug}",
            "http_headers": {
                "User-Agent": ua,
                "Referer": f"https://{host}/",
            },
        }
        if m_cover:
            cover = _unescape_js_string(m_cover.group(2))
            if cover.startswith(("http://", "https://")):
                info["thumbnail"] = cover
        return info


class _BalbumsListingParser(HTMLParser):
    """Parse balbums.st Bunkr album/video cards strictly outside <script>/<style> tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, str]] = []
        self.title_parts: list[str] = []
        self._in_script_or_style = 0
        self._in_title = False
        self._cur: dict[str, Any] | None = None
        self._in_h3 = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attrs_d = {k.lower(): (v or "") for k, v in attrs}
        if tag_l in ("script", "style"):
            self._in_script_or_style += 1
            return
        if self._in_script_or_style:
            return
        if tag_l == "title":
            self._in_title = True
        if tag_l == "a" and self._cur is None:
            href = attrs_d.get("href", "").strip()
            m = _BALBUMS_BUNKR_HREF_RE.match(href)
            if m:
                self._cur = {
                    "host": m.group("host").lower(),
                    "kind": m.group("kind").lower(),
                    "id": m.group("id"),
                    "alt": "",
                    "h3_parts": [],
                }
            return
        if self._cur is not None:
            if tag_l == "img" and not self._cur["alt"]:
                alt = attrs_d.get("alt", "").strip()
                if alt:
                    self._cur["alt"] = alt
            elif tag_l == "h3":
                self._in_h3 = True

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in ("script", "style"):
            if self._in_script_or_style > 0:
                self._in_script_or_style -= 1
            return
        if self._in_script_or_style:
            return
        if tag_l == "title":
            self._in_title = False
        if self._cur is not None:
            if tag_l == "h3":
                self._in_h3 = False
            elif tag_l == "a":
                h3_txt = " ".join("".join(self._cur["h3_parts"]).split()).strip()
                title = h3_txt or self._cur["alt"].strip() or self._cur["id"]
                self.items.append(
                    {
                        "host": self._cur["host"],
                        "kind": self._cur["kind"],
                        "id": self._cur["id"],
                        "title": title,
                    }
                )
                self._cur = None
                self._in_h3 = False

    def handle_data(self, data: str) -> None:
        if self._in_script_or_style or not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._cur is not None and self._in_h3:
            self._cur["h3_parts"].append(data)


def parse_balbums_listing_html(
    page_html: str,
    *,
    video_only: bool = False,
) -> tuple[str, list[dict[str, Any]], int, tuple[str, ...]]:
    """Return (page_title, bunkr_entries, max_page_seen, raw_ids) from a balbums.st HTML page."""
    parser = _BalbumsListingParser()
    parser.feed(page_html)
    parser.close()

    raw_title = " ".join("".join(parser.title_parts).split()).strip()
    title = re.sub(r"\s*[-|]\s*A Simple List.*$", "", raw_title, flags=re.IGNORECASE).strip() or "Bunkr Albums"

    entries: list[dict[str, Any]] = []
    raw_ids: list[str] = []
    seen_raw: set[str] = set()
    seen_entries: set[str] = set()

    for item in parser.items:
        host = item["host"]
        kind = item["kind"]
        slug = item["id"]
        if host not in _BUNKR_DOMAINS_SET:
            continue
        key = f"{kind}:{slug}"
        if key not in seen_raw:
            seen_raw.add(key)
            raw_ids.append(key)
        if key in seen_entries:
            continue
        item_title = item["title"] or slug
        if kind == "a":
            if video_only:
                continue
            ie_key = "BunkrAlbum"
        else:
            # For /f/ or /v/ entries, keep video files (or extensionless /v/ slugs on /topvideos).
            ext_candidate = _ext_from_name(item_title) if "." in item_title else ""
            slug_ext = _ext_from_name(slug) if "." in slug else ""
            if ext_candidate and f".{ext_candidate}" in _NON_VIDEO_EXTS:
                continue
            if slug_ext and f".{slug_ext}" in _NON_VIDEO_EXTS:
                continue
            if kind == "f" and not (_is_video_file(item_title) or _is_video_file(slug)):
                continue
            ie_key = "Bunkr"
        seen_entries.add(key)
        entries.append(
            {
                "_type": "url",
                "id": slug,
                "url": f"https://{host}/{kind}/{slug}",
                "title": item_title[:200],
                "ie_key": ie_key,
            }
        )

    max_page = 1
    for p_str in _BUNKR_PAGE_RE.findall(page_html):
        try:
            max_page = max(max_page, int(p_str))
        except ValueError:
            continue
    return title, entries, max_page, tuple(raw_ids)


class BalbumsIE(_BoundedResponseMixin, InfoExtractor):
    IE_NAME = "balbums"
    _VALID_URL = rf"https?://(?:www\.)?(?P<host>{_BALBUMS_DOMAINS_RE})(?P<path>/[^?#]*)?(?:\?(?P<query>[^#]*))?"

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(hdrs.get("User-Agent") or _DEFAULT_UA)

    def _check_wall(self, body: str, host: str) -> None:
        if body and len(body) < 60000 and _JS_WALL_RE.search(body[:16384]):
            raise ExtractorError(
                f"{host} is protected by a Cloudflare/JS challenge (public non-JS links only)",
                expected=True,
            )

    def _extract_live_api(self, host: str, live_type: str, fetch_cap: int, ua: str) -> dict[str, Any]:
        api_type = "file" if live_type == "file" else "album"
        api_url = f"https://{host}/api/live?type={api_type}"
        payload = self._download_json(
            api_url,
            f"live-{api_type}",
            note=f"Fetching balbums live {api_type} feed",
            headers={"User-Agent": ua, "Referer": f"https://{host}/live"},
        )
        if not isinstance(payload, dict):
            raise ExtractorError("balbums.st live feed returned invalid metadata", expected=True)
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        if api_type == "album":
            raw_albums = payload.get("albums")
            if raw_albums is not None and not isinstance(raw_albums, list):
                raise ExtractorError("balbums.st live feed returned invalid albums list", expected=True)
            for alb in raw_albums or ():
                if not isinstance(alb, dict):
                    continue
                ident = str(alb.get("identifier") or "").strip()
                if not ident or not re.fullmatch(_BUNKR_SLUG_RE_PART, ident) or ident in seen:
                    continue
                seen.add(ident)
                entries.append(
                    {
                        "_type": "url",
                        "id": ident,
                        "url": f"https://bunkr.cr/a/{ident}",
                        "title": str(alb.get("name") or ident)[:200],
                        "ie_key": "BunkrAlbum",
                    }
                )
                if len(entries) >= fetch_cap:
                    break
            pl_title = "Bunkr Live Albums"
        else:
            raw_files = payload.get("files")
            if raw_files is not None and not isinstance(raw_files, list):
                raise ExtractorError("balbums.st live feed returned invalid files list", expected=True)
            for fl in raw_files or ():
                if not isinstance(fl, dict):
                    continue
                slug = str(fl.get("slug") or "").strip()
                orig = str(fl.get("original") or slug).strip()
                mime = str(fl.get("type") or "").strip()
                if not slug or not re.fullmatch(_BUNKR_SLUG_RE_PART, slug) or slug in seen:
                    continue
                if not (_is_video_file(orig, mime) or _is_video_file(slug, mime)):
                    continue
                seen.add(slug)
                entries.append(
                    {
                        "_type": "url",
                        "id": slug,
                        "url": f"https://bunkr.cr/v/{slug}",
                        "title": orig[:200],
                        "ie_key": "Bunkr",
                    }
                )
                if len(entries) >= fetch_cap:
                    break
            pl_title = "Bunkr Live Videos"
        if not entries:
            raise ExtractorError("No Bunkr video entries found in balbums live feed", expected=True)
        return self.playlist_result(entries, playlist_id=f"balbums-live-{api_type}", playlist_title=pl_title)

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower()
        path = (mobj.group("path") or "/").rstrip("/") or "/"
        query_str = mobj.group("query") or ""
        qparams = dict(urllib.parse.parse_qsl(query_str, keep_blank_values=True))
        ua = self._effective_ua()

        playlist_end = self.get_param("playlistend")
        fetch_cap = (
            min(_BUNKR_MAX_ITEMS, max(1, int(playlist_end)))
            if isinstance(playlist_end, int) and playlist_end > 0
            else _BUNKR_MAX_ITEMS
        )

        path_l = path.lower()
        if path_l in ("/topimages", "/topfiles"):
            raise ExtractorError(f"balbums.st {path_l} listing does not target videos", expected=True)
        if path_l in ("/live", "/api/live"):
            live_type = qparams.get("type", "album").strip().lower()
            return self._extract_live_api(host, live_type, fetch_cap, ua)
        if path_l not in ("/", "/topalbums", "/topvideos"):
            raise ExtractorError(f"Unsupported balbums.st path: {path}", expected=True)

        video_only = path_l == "/topvideos"
        try:
            start_page = max(1, int(qparams.get("page", "1")))
        except ValueError:
            start_page = 1
        page = start_page
        max_page = start_page
        entries: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_pages: set[tuple[str, ...]] = set()
        playlist_title = "Bunkr Top Videos" if video_only else "Bunkr Albums"

        while page <= max_page and (page - start_page) < _BALBUMS_MAX_PAGES and len(entries) < fetch_cap:
            page_q = dict(qparams)
            if page > 1 or "page" in page_q:
                page_q["page"] = str(page)
            encoded_q = urllib.parse.urlencode(page_q)
            page_url = f"https://{host}{path}" + (f"?{encoded_q}" if encoded_q else "")
            page_html = self._download_webpage(
                page_url,
                path_l.strip("/") or "index",
                note=f"Downloading balbums.st page {page}",
                headers={"User-Agent": ua, "Referer": f"https://{host}/"},
            )
            self._check_wall(page_html, host)
            parsed_title, page_entries, page_max, raw_ids = parse_balbums_listing_html(
                page_html, video_only=video_only
            )
            if page == start_page and parsed_title:
                playlist_title = parsed_title
            max_page = max(max_page, page_max)
            if not raw_ids or raw_ids in seen_pages:
                break
            seen_pages.add(raw_ids)
            for item in page_entries:
                dedup_key = f"{item['ie_key']}:{item['id']}"
                if dedup_key in seen_ids:
                    continue
                seen_ids.add(dedup_key)
                entries.append(item)
                if len(entries) >= fetch_cap:
                    break
            page += 1

        if not entries:
            raise ExtractorError("No Bunkr video or album links found on balbums.st page", expected=True)
        pl_id = qparams.get("search", "").strip() or path_l.strip("/") or "latest"
        return self.playlist_result(entries, playlist_id=f"balbums:{pl_id}", playlist_title=playlist_title)


def register_filehost_extractors(ydl: Any) -> list[InfoExtractor]:
    """Prepend native Gofile, Filester, Balbums, and Bunkr extractors ahead of GenericIE."""
    instances = [GofileIE(ydl), FilesterIE(ydl), BalbumsIE(ydl), BunkrAlbumIE(ydl), BunkrIE(ydl)]
    ies = getattr(ydl, "_ies", None)
    if isinstance(ies, dict):
        custom = {inst.ie_key(): inst for inst in instances}
        new_ies = dict(custom)
        for key, val in ies.items():
            if key not in custom:
                new_ies[key] = val
        ydl._ies = new_ies
    elif isinstance(ies, list):
        existing_keys = {inst.ie_key() for inst in instances}
        ydl._ies = instances + [ie for ie in ies if ie.ie_key() not in existing_keys]
    if hasattr(ydl, "_ies_instances") and isinstance(ydl._ies_instances, dict):
        for inst in instances:
            ydl._ies_instances[inst.ie_key()] = inst
            inst.set_downloader(ydl)
    return instances
