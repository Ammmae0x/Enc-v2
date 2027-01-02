"""Hardened SSRF-guarded PornHub profile/model/pornstar/channel extractor.

Self-contained (stdlib + yt_dlp only) so ytdlp_worker.py can load it under `python3 -I`.
All HTTP traffic goes through the parent YoutubeDL instance's GuardedDL.urlopen().
"""

from __future__ import annotations

import functools
import html
import json
import operator
import re
import time
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
from yt_dlp.utils import ExtractorError

try:
    from yt_dlp.extractor.pornhub import (
        PornHubIE as _UpstreamPornHubIE,
        PornHubPlaylistIE as _UpstreamPornHubPlaylistIE,
    )
    from yt_dlp.utils import (
        NO_DEFAULT,
        clean_html,
        determine_ext,
        format_field,
        int_or_none,
        merge_dicts,
        orderedSet,
        remove_quotes,
        remove_start,
        url_or_none,
    )
    from yt_dlp.utils.traversal import find_elements, traverse_obj

    _HAS_UPSTREAM_PORNHUB = True
except ImportError:
    _UpstreamPornHubIE = InfoExtractor  # type: ignore[assignment,misc]
    _UpstreamPornHubPlaylistIE = InfoExtractor  # type: ignore[assignment,misc]
    NO_DEFAULT = object()
    clean_html = determine_ext = format_field = int_or_none = None  # type: ignore[assignment]
    merge_dicts = orderedSet = remove_quotes = remove_start = url_or_none = None  # type: ignore[assignment]
    find_elements = traverse_obj = None  # type: ignore[assignment]
    _HAS_UPSTREAM_PORNHUB = False

_PORNHUB_HOST_RE = r"pornhub(?:premium)?\.(?:com|net|org)"
_PORNHUB_PROFILE_URL_RE = re.compile(
    rf"^https?://(?:[a-zA-Z0-9.-]+\.)?(?P<host>{_PORNHUB_HOST_RE})"
    r"/(?P<kind>(?:user|channel)s|model|pornstar)/(?P<slug>[^/?#&]+)"
    r"(?P<subpath>/videos(?:/(?:upload|public|paid|fanonly))?)?/?(?:\?[^#]*)?(?:#.*)?$",
    re.IGNORECASE,
)
_VIEWKEY_RE = re.compile(r"^[A-Za-z0-9]{4,40}$")
_PAGE_QUERY_RE = re.compile(r"[?&]page=(\d+)")
_DEFAULT_MAX_PAGES = 80
_DEFAULT_MAX_ITEMS = 2000
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
_IGNORE_TAGS = frozenset({"script", "style", "template", "noscript"})

_PRIMARY_SECTION_IDS = frozenset(
    {
        "mostrecentvideossection",
        "videosuploadedsection",
        "claimedvideos",
        "moredata",
        "modelmostrecentvideossection",
        "pornstarvideossection",
        "channelvideossection",
    }
)
_FALLBACK_SECTION_IDS = frozenset({"profilevideos", "videostab", "searchvideosection"})
_EXCLUDED_TOKENS = (
    "recommended",
    "related",
    "sidebar",
    "dropdown",
    "mainmenu",
    "megamenu",
    "promo",
    "advertisement",
    "adcontainer",
    "ad-container",
    "adblock",
    "recentlywatched",
    "morefrom",
    "widget",
    "upsell",
    "networkbar",
    "header",
    "footer",
)
_LISTING_CLASS_TOKENS = ("videoulist", "videos", "search-video-thumbs", "modelvideos", "pornstarvideos")


def _extract_viewkey(raw_url: str) -> str | None:
    text = html.unescape(str(raw_url or "").strip())
    if not text:
        return None
    if text.startswith("/"):
        parsed = urllib.parse.urlsplit(text)
    elif "view_video.php" in text:
        parsed = urllib.parse.urlsplit(text)
        host = (parsed.hostname or "").lower()
        if host and not re.search(rf"(?:^|\.){_PORNHUB_HOST_RE}$", host):
            return None
    else:
        return None
    if not parsed.path.lower().endswith("/view_video.php") and parsed.path.lower() != "view_video.php":
        return None
    for key, val in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
        if key.lower() == "viewkey":
            vk = val.strip()
            if _VIEWKEY_RE.match(vk):
                return vk
    return None


def canonicalize_pornhub_video_url(raw_url: str, *, default_host: str = "pornhub.com") -> tuple[str, str] | None:
    """Return (canonical_https_url, viewkey) for a PornHub video URL or relative path."""
    text = html.unescape(str(raw_url or "").strip())
    vk = _extract_viewkey(text)
    if not vk:
        return None
    host = default_host.lower().removeprefix("www.")
    if "://" in text:
        parsed_host = (urllib.parse.urlsplit(text).hostname or "").lower()
        if "pornhubpremium." in parsed_host or "pornhub." in parsed_host:
            m = re.search(rf"({_PORNHUB_HOST_RE})$", parsed_host)
            if m:
                host = m.group(1)
    canonical_host = f"www.{host}" if not host.startswith("www.") else host
    return f"https://{canonical_host}/view_video.php?viewkey={vk}", vk


def _parse_duration_seconds(text: str) -> float | None:
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return None
    m = re.match(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$", clean)
    if not m:
        return None
    hh = int(m.group(1) or 0)
    mm = int(m.group(2))
    ss = int(m.group(3))
    total = hh * 3600 + mm * 60 + ss
    return float(total) if total > 0 else None


def _is_excluded_attrs(elem_id: str, classes: set[str]) -> bool:
    hay = f"{elem_id} {' '.join(classes)}".lower()
    return any(tok in hay for tok in _EXCLUDED_TOKENS)


def _clean_profile_title(h1_text: str, title_text: str, fallback: str) -> str:
    h1 = " ".join(str(h1_text or "").split()).strip()
    if h1:
        h1 = re.sub(r"\s+(?:verified|model|pornstar|official)\s*$", "", h1, flags=re.IGNORECASE).strip()
        if h1:
            return h1[:200]
    tt = " ".join(str(title_text or "").split()).strip()
    if tt:
        tt = re.sub(r"\s*(?:\||-)\s*Pornhub.*$", "", tt, flags=re.IGNORECASE).strip()
        tt = re.sub(r"\s+Porn\s+Videos.*$", "", tt, flags=re.IGNORECASE).strip()
        if tt:
            return tt[:200]
    return fallback[:200]


def _append_or_replace_query(url: str, updates: dict[str, str]) -> str:
    parsed = urllib.parse.urlsplit(url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    merged = [(k, v) for k, v in existing if k not in updates]
    merged.extend(updates.items())
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(merged), "")
    )


def _http_error_status(exc: BaseException) -> int | None:
    cur: BaseException | None = exc
    seen: set[int] = set()
    for _ in range(6):
        if cur is None or id(cur) in seen:
            return None
        seen.add(id(cur))
        status = getattr(cur, "status", None)
        if isinstance(status, int):
            return status
        if isinstance(cur, YdlHTTPError) and isinstance(getattr(cur, "status", None), int):
            return cur.status
        nxt = getattr(cur, "cause", None) or cur.__cause__ or cur.__context__
        cur = nxt if isinstance(nxt, BaseException) else None
    return None


def _http_retry_after(exc: BaseException) -> float | None:
    import email.utils
    import math
    from datetime import UTC

    cur: BaseException | None = exc
    seen: set[int] = set()
    for _ in range(6):
        if cur is None or id(cur) in seen:
            return None
        seen.add(id(cur))
        resp = getattr(cur, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else getattr(cur, "headers", None)
        raw = None
        if headers is not None and hasattr(headers, "get"):
            raw = headers.get("Retry-After")
            if raw is None:
                raw = headers.get("retry-after")
        if raw is None and headers is not None and hasattr(headers, "items"):
            for k, v in headers.items():
                if str(k).lower() == "retry-after":
                    raw = v
                    break
        if raw is not None:
            text = str(raw).strip()
            if text:
                try:
                    secs = float(text)
                except ValueError:
                    try:
                        dt = email.utils.parsedate_to_datetime(text)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=UTC)
                        secs = dt.timestamp() - time.time()
                    except (TypeError, ValueError, OverflowError):
                        secs = -1.0
                if math.isfinite(secs) and secs >= 0.0:
                    return min(3600.0, secs)
        nxt = getattr(cur, "cause", None) or cur.__cause__ or cur.__context__
        cur = nxt if isinstance(nxt, BaseException) else None
    return None


class _PornHubListingParser(HTMLParser):
    """Parse PornHub creator listing cards, pagination controls, and profile title."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # Each frame: (tag, in_primary, in_fallback, in_excluded, in_pagination)
        self._stack: list[tuple[str, bool, bool, bool, bool]] = []
        self._ignore_depth = 0
        self._in_title = False
        self._h1_depth = 0
        self._h1_skip_depth = 0
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []

        self.primary_items: list[dict[str, Any]] = []
        self.fallback_items: list[dict[str, Any]] = []

        self._card: dict[str, Any] | None = None
        self._card_depth = 0
        self._in_duration = False
        self._in_card_title_el = False

        self._in_page_next = False
        self._page_next_depth = 0
        self.has_next_page = False
        self.max_page = 1
        self.more_data_url = ""

    def _ctx(self) -> tuple[bool, bool, bool, bool]:
        if not self._stack:
            return False, False, False, False
        _, p, f, e, pg = self._stack[-1]
        return p, f, e, pg

    def _record_anchor(self, href: str, title_attr: str, in_primary: bool, in_fallback: bool, in_excluded: bool) -> None:
        if in_excluded or not (in_primary or in_fallback):
            return
        vk = _extract_viewkey(href)
        if not vk:
            return
        bucket = self.primary_items if in_primary else self.fallback_items
        bucket.append(
            {
                "viewkey": vk,
                "href": href,
                "title": " ".join(str(title_attr or "").split()).strip(),
                "duration": None,
            }
        )

    def _flush_card(self) -> None:
        card = self._card
        self._card = None
        self._card_depth = 0
        self._in_duration = False
        self._in_card_title_el = False
        if card is None or card["excluded"] or not (card["primary"] or card["fallback"]):
            return
        vk = card["viewkey"] or _extract_viewkey(card["href"])
        if not vk:
            return
        href = card["href"] or f"/view_video.php?viewkey={vk}"
        title = " ".join(str(card["title"] or "".join(card["title_parts"])).split()).strip()
        dur = _parse_duration_seconds("".join(card["dur_parts"]))
        bucket = self.primary_items if card["primary"] else self.fallback_items
        bucket.append(
            {
                "viewkey": vk,
                "href": href,
                "title": title,
                "duration": dur,
            }
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}
        elem_id = ad.get("id", "").strip().lower()
        classes = {c.lower() for c in ad.get("class", "").split() if c}

        if tag_l == "link":
            if self._ignore_depth:
                return
            rel = ad.get("rel", "").lower().split()
            href = ad.get("href", "").strip()
            if "next" in rel and href:
                self.has_next_page = True
                m = _PAGE_QUERY_RE.search(href)
                if m:
                    self.max_page = max(self.max_page, int(m.group(1)))
            return

        if tag_l in _IGNORE_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth:
            return

        if tag_l == "title":
            self._in_title = True
        elif tag_l == "h1" and not self._h1_depth:
            self._h1_depth = 1
        elif self._h1_depth:
            if tag_l not in _VOID_TAGS:
                self._h1_depth += 1
            if tag_l == "span" and not self._h1_skip_depth:
                self._h1_skip_depth = 1
            elif self._h1_skip_depth and tag_l not in _VOID_TAGS:
                self._h1_skip_depth += 1

        parent_p, parent_f, parent_e, parent_pg = self._ctx()
        is_primary = parent_p or (elem_id in _PRIMARY_SECTION_IDS)
        is_fallback = parent_f or (elem_id in _FALLBACK_SECTION_IDS) or (
            tag_l == "ul" and any(tok in classes for tok in _LISTING_CLASS_TOKENS)
        )
        is_excluded = parent_e or _is_excluded_attrs(elem_id, classes)
        is_pagination = parent_pg or any("pagination" in c for c in classes)

        if tag_l == "button" and elem_id == "moredatabtn" and not is_excluded:
            data_url = ad.get("data-url", "").strip()
            if data_url:
                self.more_data_url = data_url

        if tag_l == "li" and "page_next" in classes and "disabled" not in classes:
            self._in_page_next = True
            self._page_next_depth = 1
        elif self._in_page_next and tag_l not in _VOID_TAGS:
            self._page_next_depth += 1

        if tag_l == "a":
            href = ad.get("href", "").strip()
            if href and self._in_page_next:
                self.has_next_page = True
            if href and (is_pagination or self._in_page_next):
                m = _PAGE_QUERY_RE.search(href)
                if m:
                    self.max_page = max(self.max_page, int(m.group(1)))

        if tag_l not in _VOID_TAGS:
            self._stack.append((tag_l, is_primary, is_fallback, is_excluded, is_pagination))

        if self._card is None:
            vk_attr = ad.get("data-video-vkey", "").strip()
            if tag_l == "li" and (vk_attr or "videobox" in classes or "pcvideolistitem" in classes):
                self._card = {
                    "viewkey": vk_attr if _VIEWKEY_RE.match(vk_attr) else "",
                    "href": "",
                    "title": "",
                    "title_parts": [],
                    "dur_parts": [],
                    "primary": is_primary,
                    "fallback": is_fallback,
                    "excluded": is_excluded,
                }
                self._card_depth = 1
            elif tag_l == "a":
                self._record_anchor(ad.get("href", ""), ad.get("title", ""), is_primary, is_fallback, is_excluded)
        else:
            if tag_l not in _VOID_TAGS:
                self._card_depth += 1
            if tag_l == "a":
                href = ad.get("href", "").strip()
                title_attr = ad.get("title", "").strip()
                if _extract_viewkey(href):
                    if not self._card["href"]:
                        self._card["href"] = href
                    if title_attr and not self._card["title"]:
                        self._card["title"] = title_attr
                    if "title" in classes:
                        self._in_card_title_el = True
            elif tag_l in ("var", "span") and "duration" in classes:
                self._in_duration = True
            elif "title" in classes and tag_l in ("span", "div"):
                self._in_card_title_el = True

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _IGNORE_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth:
            return
        if tag_l in _VOID_TAGS:
            return

        if tag_l == "title":
            self._in_title = False
        if self._h1_depth:
            if self._h1_skip_depth:
                self._h1_skip_depth -= 1
            self._h1_depth -= 1

        if self._in_page_next:
            self._page_next_depth -= 1
            if self._page_next_depth <= 0:
                self._in_page_next = False
                self._page_next_depth = 0

        if self._card is not None:
            if tag_l in ("var", "span") and self._in_duration:
                self._in_duration = False
            if tag_l in ("a", "span", "div") and self._in_card_title_el:
                self._in_card_title_el = False
            self._card_depth -= 1
            if self._card_depth <= 0:
                self._flush_card()

        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == tag_l:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._ignore_depth or not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._h1_depth and not self._h1_skip_depth:
            self.h1_parts.append(data)
        if self._card is not None:
            if self._in_duration:
                self._card["dur_parts"].append(data)
            elif self._in_card_title_el:
                self._card["title_parts"].append(data)


def parse_pornhub_listing_html(page_html: str, host: str, fallback_title: str = "") -> dict[str, Any]:
    """Parse one PornHub listing page into canonical video entries + pagination metadata."""
    parser = _PornHubListingParser()
    parser.feed(page_html)
    parser.close()

    raw_items = parser.primary_items if parser.primary_items else parser.fallback_items
    videos: list[dict[str, Any]] = []
    raw_vks: list[str] = []
    seen_vks: set[str] = set()
    profile_title = _clean_profile_title(
        "".join(parser.h1_parts),
        "".join(parser.title_parts),
        fallback_title,
    )
    for item in raw_items:
        canon = canonicalize_pornhub_video_url(item["href"], default_host=host)
        if canon is None:
            continue
        canon_url, vk = canon
        if vk in seen_vks:
            continue
        seen_vks.add(vk)
        raw_vks.append(vk)
        entry: dict[str, Any] = {
            "_type": "url",
            "id": vk,
            "url": canon_url,
            "title": item["title"] or vk,
            "ie_key": "PornHub",
            "extractor": "PornHub",
            "uploader": profile_title,
        }
        if item.get("duration"):
            entry["duration"] = float(item["duration"])
        videos.append(entry)

    return {
        "title": profile_title,
        "entries": videos,
        "raw_vks": tuple(raw_vks),
        "has_next_page": parser.has_next_page,
        "max_page": min(parser.max_page, _DEFAULT_MAX_PAGES),
        "more_data_url": parser.more_data_url,
    }


_MAX_PORNHUB_HTML_BYTES = 4 * 1024 * 1024


class _BoundedWebpageReader:
    """Wrap a yt-dlp HTTP response handle so cumulative reads cannot exceed limit bytes."""

    def __init__(self, inner: Any, limit: int = _MAX_PORNHUB_HTML_BYTES) -> None:
        self._inner = inner
        self._limit = int(limit)
        self._bytes_read = 0

    def _raise_limit(self) -> None:
        self.close()
        raise ExtractorError("PornHub page exceeded the 4 MiB limit", expected=True)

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

    def close(self) -> None:
        close_fn = getattr(self._inner, "close", None)
        if callable(close_fn):
            close_fn()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class PornHubProfileIE(InfoExtractor):
    """Paginated PornHub model/pornstar/channel/user extractor with strict scoping and dedup."""

    IE_NAME = "pornhub:profile"
    _VALID_URL = _PORNHUB_PROFILE_URL_RE

    def _request_webpage(self, *args: Any, **kwargs: Any) -> Any:
        resp = super()._request_webpage(*args, **kwargs)
        if resp is None or resp is False:
            return resp
        return _BoundedWebpageReader(resp, limit=_MAX_PORNHUB_HTML_BYTES)

    def _effective_ua(self) -> str:
        hdrs = self.get_param("http_headers") or {}
        return str(
            hdrs.get("User-Agent")
            or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )

    def _set_age_cookies(self, host: str) -> None:
        """Never fabricate age-verification or disclaimer cookies for a source."""
        return None

    def _download_webpage_polite(self, url: str, item_id: str, note: str, *, host: str, page_num: int) -> str:
        ua = self._effective_ua()
        headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"https://www.{host.lower().removeprefix('www.')}/",
        }
        if page_num > 1:
            time.sleep(0.15)
        for attempt in range(4):
            try:
                return self._download_webpage(url, item_id, note=note, headers=headers)
            except ExtractorError as exc:
                status = _http_error_status(exc)
                if status == 429 and attempt < 3:
                    ra = _http_retry_after(exc)
                    if ra is not None and ra > 15.0:
                        # Surface long Retry-After to the caller/circuit breaker instead of busy-retrying.
                        raise
                    wait_s = min(15.0, ra if ra is not None else float(1 << attempt))
                    if wait_s > 0:
                        time.sleep(wait_s)
                    continue
                raise

    @staticmethod
    def _same_origin_ajax_url(base_host: str, more_data_url: str) -> str | None:
        origin_host = f"www.{base_host.lower().removeprefix('www.')}"
        candidate = urllib.parse.urljoin(f"https://{origin_host}/", more_data_url)
        parsed = urllib.parse.urlsplit(candidate)
        if (
            parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() != origin_host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return None
        return candidate

    def _collect_tab_entries(
        self,
        tab_url: str,
        *,
        host: str,
        item_id: str,
        fallback_title: str,
        explicit_page: int | None,
        fetch_cap: int,
        entries: list[dict[str, Any]],
        seen_vks: set[str],
        allow_fallback_to_base: bool,
        base_profile_url: str,
        stop_if_no_new_on_first_page: bool = False,
        optional_tab: bool = False,
    ) -> str:
        profile_title = fallback_title
        start_page = explicit_page if explicit_page is not None else 1
        max_pages = start_page if explicit_page is not None else _DEFAULT_MAX_PAGES
        seen_pages: set[tuple[str, ...]] = set()
        current_base = tab_url
        page_num = start_page
        known_max_page = start_page
        more_data_url = ""

        while page_num <= max_pages and len(entries) < fetch_cap:
            req_url = _append_or_replace_query(current_base, {"page": str(page_num)})
            try:
                page_html = self._download_webpage_polite(
                    req_url,
                    item_id,
                    f"Downloading PornHub page {page_num}",
                    host=host,
                    page_num=page_num,
                )
            except ExtractorError as exc:
                status = _http_error_status(exc)
                if status == 404 and page_num == start_page and allow_fallback_to_base and "/videos" in current_base:
                    current_base = base_profile_url
                    allow_fallback_to_base = False
                    continue
                if page_num > start_page and status in (403, 404):
                    break
                if optional_tab and status in (403, 404):
                    break
                raise

            parsed = parse_pornhub_listing_html(page_html, host, fallback_title=profile_title)
            if page_num == start_page and parsed["title"] and not optional_tab:
                profile_title = parsed["title"]
            known_max_page = max(known_max_page, parsed["max_page"])
            more_data_url = parsed["more_data_url"] or more_data_url
            raw_vks = parsed["raw_vks"]
            if not raw_vks or raw_vks in seen_pages:
                break
            seen_pages.add(raw_vks)

            added = 0
            for item in parsed["entries"]:
                vk = item["id"]
                if vk in seen_vks:
                    continue
                seen_vks.add(vk)
                if not item.get("uploader") and profile_title:
                    item["uploader"] = profile_title
                entries.append(item)
                added += 1
                if len(entries) >= fetch_cap:
                    break

            if stop_if_no_new_on_first_page and page_num == start_page and added == 0:
                break
            if explicit_page is not None:
                break

            has_more = parsed["has_next_page"] or known_max_page > page_num
            if not has_more and more_data_url:
                ajax_url = self._same_origin_ajax_url(host, more_data_url)
                if not ajax_url:
                    break
                ajax_page = page_num + 1
                while ajax_page <= max_pages and len(entries) < fetch_cap:
                    next_ajax = _append_or_replace_query(ajax_url, {"page": str(ajax_page)})
                    try:
                        ajax_html = self._download_webpage_polite(
                            next_ajax,
                            item_id,
                            f"Downloading PornHub AJAX page {ajax_page}",
                            host=host,
                            page_num=ajax_page,
                        )
                    except ExtractorError as exc:
                        if _http_error_status(exc) in (403, 404):
                            break
                        raise
                    ajax_parsed = parse_pornhub_listing_html(ajax_html, host, fallback_title=profile_title)
                    if not ajax_parsed["raw_vks"] or ajax_parsed["raw_vks"] in seen_pages:
                        break
                    seen_pages.add(ajax_parsed["raw_vks"])
                    ajax_added = 0
                    for item in ajax_parsed["entries"]:
                        vk = item["id"]
                        if vk in seen_vks:
                            continue
                        seen_vks.add(vk)
                        entries.append(item)
                        ajax_added += 1
                        if len(entries) >= fetch_cap:
                            break
                    if ajax_parsed["more_data_url"]:
                        updated_ajax = self._same_origin_ajax_url(host, ajax_parsed["more_data_url"])
                        if updated_ajax:
                            ajax_url = updated_ajax
                    known_max_page = max(known_max_page, ajax_parsed["max_page"])
                    if ajax_added == 0 or not (ajax_parsed["has_next_page"] or known_max_page > ajax_page):
                        break
                    ajax_page += 1
                break
            if not has_more:
                break
            page_num += 1

        return profile_title

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = mobj.group("host").lower().removeprefix("www.")
        kind = mobj.group("kind").lower()
        slug = mobj.group("slug")
        subpath = (mobj.group("subpath") or "").lower()
        item_id = f"{kind}/{slug}"

        parsed_in = urllib.parse.urlsplit(url)
        q_pairs = urllib.parse.parse_qsl(parsed_in.query, keep_blank_values=False)
        explicit_page: int | None = None
        keep_query: list[tuple[str, str]] = []
        for k, v in q_pairs:
            pv = v.strip()
            if k.lower() == "page" and pv.isascii() and pv.isdigit():
                explicit_page = max(1, int(pv))
            else:
                keep_query.append((k, v))

        self._set_age_cookies(host)
        canon_host = f"www.{host}"
        base_profile_url = f"https://{canon_host}/{kind}/{slug}"
        query_suffix = f"?{urllib.parse.urlencode(keep_query)}" if keep_query else ""

        is_creator_profile = kind in ("model", "pornstar")
        primary_path = subpath or ("/videos/upload" if is_creator_profile else "/videos")
        primary_url = f"{base_profile_url}{primary_path}{query_suffix}"
        bare_creator_fallback = is_creator_profile and subpath == ""

        playlist_end = self.get_param("playlistend")
        fetch_cap = (
            min(_DEFAULT_MAX_ITEMS, max(1, int(playlist_end)))
            if isinstance(playlist_end, int) and playlist_end > 0
            else _DEFAULT_MAX_ITEMS
        )

        entries: list[dict[str, Any]] = []
        seen_vks: set[str] = set()
        profile_title = slug
        try:
            profile_title = self._collect_tab_entries(
                primary_url,
                host=canon_host,
                item_id=item_id,
                fallback_title=slug,
                explicit_page=explicit_page,
                fetch_cap=fetch_cap,
                entries=entries,
                seen_vks=seen_vks,
                allow_fallback_to_base=(primary_path == "/videos"),
                base_profile_url=f"{base_profile_url}{query_suffix}",
            )
        except ExtractorError as exc:
            if bare_creator_fallback and _http_error_status(exc) == 404:
                pass
            else:
                raise

        # For bare model/pornstar profile URLs only (no explicit tab), fall back to /videos
        # strictly when /videos/upload returns 0 entries or 404 (e.g., legacy profiles).
        if bare_creator_fallback and not entries:
            fallback_url = f"{base_profile_url}/videos{query_suffix}"
            profile_title = self._collect_tab_entries(
                fallback_url,
                host=canon_host,
                item_id=item_id,
                fallback_title=profile_title,
                explicit_page=explicit_page,
                fetch_cap=fetch_cap,
                entries=entries,
                seen_vks=seen_vks,
                allow_fallback_to_base=True,
                base_profile_url=f"{base_profile_url}{query_suffix}",
            )

        if not entries:
            raise ExtractorError("No videos found on PornHub profile", expected=True)
        return self.playlist_result(
            entries,
            playlist_id=item_id,
            playlist_title=profile_title,
            uploader=profile_title,
        )


_MAX_VISIBLE_TEXT_CHARS = 65_536
_MAX_FLASHVARS_SCAN_CHARS = 1_048_576
_FLASHVARS_DECL_RE = re.compile(
    r"(?:(?:var|let|const)\s+|window\s*\.\s*|window\s*\[\s*['\"])?"
    r"flashvars_\d+(?:['\"]\s*\])?\s*=\s*(?=\{)",
)
_JS_CHALLENGE_PATTERNS = (
    re.compile(r"<body\b[^>]+\bonload=[\"']go\(\)", re.IGNORECASE),
    re.compile(r"document\.cookie\s*=\s*[\"']RNKEY=", re.IGNORECASE),
    re.compile(r"document\.location\.reload\(\s*true\s*\)", re.IGNORECASE),
)
_HIDDEN_CLASS_TOKENS = frozenset(
    {
        "hidden",
        "d-none",
        "sr-only",
        "visually-hidden",
        "modal-backdrop",
    }
)
_HIDDEN_STYLE_RE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.IGNORECASE)
_EMBED_PATH_RE = re.compile(r"^/embed/([A-Za-z0-9]{4,40})/?$", re.IGNORECASE)
_AGE_PATH_TOKENS = (
    "/age-verif",
    "/age_verif",
    "/agegate",
    "/age-gate",
    "/verify-age",
    "/verify_age",
    "/age-check",
)
_GEO_PATH_TOKENS = (
    "/statement",
    "/geo-block",
    "/geoblock",
    "/unavailable",
    "/compliance",
)
_LOGIN_PATH_TOKENS = (
    "/login",
    "/signin",
    "/sign-in",
    "/authenticate",
    "/premium/login",
    "/front/authenticate",
)
_DISABLED_PATH_TOKENS = (
    "/video/disabled",
    "/disabled",
    "/removed",
    "/deleted",
)


def _raise_structured_extractor_error(
    message: str,
    *,
    phase: str,
    evidence_hint: str,
    video_id: str | None = None,
) -> None:
    err = ExtractorError(message, expected=True, video_id=video_id)
    err.enc_phase = phase
    err.enc_evidence_hint = evidence_hint
    raise err


class _VisibleHtmlInspector(HTMLParser):
    """Extract only visible page text and visible error/geo/lock markers, skipping hidden templates."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignore_depth = 0
        self._hidden_depth = 0
        self._err_depth = 0
        self._err_buf: list[str] = []
        self._text_parts: list[str] = []
        self._text_len = 0
        self.error_texts: list[str] = []
        self.has_geo_blocked_el = False
        self.has_locked_player = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _IGNORE_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth:
            return

        ad = {k.lower(): (v or "") for k, v in attrs}
        classes = {c.lower() for c in ad.get("class", "").split() if c}
        elem_id = ad.get("id", "").strip().lower()
        style = ad.get("style", "")
        is_hidden = (
            "hidden" in ad
            or ad.get("aria-hidden", "").strip().lower() == "true"
            or bool(classes & _HIDDEN_CLASS_TOKENS)
            or bool(_HIDDEN_STYLE_RE.search(style))
        )

        if self._hidden_depth:
            if tag_l not in _VOID_TAGS:
                self._hidden_depth += 1
            return
        if is_hidden:
            if tag_l not in _VOID_TAGS:
                self._hidden_depth = 1
            return

        if "geoblocked" in classes or "geo-blocked" in classes:
            self.has_geo_blocked_el = True
        if elem_id == "lockedplayer":
            self.has_locked_player = True

        if self._err_depth:
            if tag_l not in _VOID_TAGS:
                self._err_depth += 1
        elif (
            (tag_l == "div" and ("removed" in classes or "usermessagesection" in classes))
            or (tag_l == "section" and "novideo" in classes)
        ):
            self._err_depth = 1
            self._err_buf = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _IGNORE_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth or tag_l in _VOID_TAGS:
            return
        if self._hidden_depth:
            self._hidden_depth -= 1
            return
        if self._err_depth:
            self._err_depth -= 1
            if self._err_depth <= 0:
                joined = " ".join("".join(self._err_buf).split()).strip()
                if joined:
                    self.error_texts.append(joined[:240])
                self._err_buf = []

    def handle_data(self, data: str) -> None:
        if self._ignore_depth or self._hidden_depth or not data:
            return
        if self._err_depth and len(self._err_buf) < 64:
            self._err_buf.append(data)
        if self._text_len < _MAX_VISIBLE_TEXT_CHARS:
            remaining = _MAX_VISIBLE_TEXT_CHARS - self._text_len
            chunk = data[:remaining]
            self._text_parts.append(chunk)
            self._text_len += len(chunk)

    @property
    def visible_text(self) -> str:
        return " ".join("".join(self._text_parts).split()).strip()


def _extract_balanced_json_object(text: str, start: int) -> str | None:
    if start < 0 or start >= len(text) or text[start] != "{":
        return None
    end_limit = min(len(text), start + _MAX_FLASHVARS_SCAN_CHARS)
    depth = 0
    in_str: str | None = None
    escaped = False
    for idx in range(start, end_limit):
        ch = text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return None


def _extract_flashvars_dict(webpage: str) -> dict[str, Any]:
    """Extract PornHub flashvars JSON supporting var/let/const/window declarations and multiline JSON."""
    if not webpage:
        return {}
    decoder = json.JSONDecoder()
    for match in _FLASHVARS_DECL_RE.finditer(webpage):
        brace_idx = match.end()
        try:
            parsed, _ = decoder.raw_decode(webpage, brace_idx)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            raw_obj = _extract_balanced_json_object(webpage, brace_idx)
            if raw_obj:
                try:
                    parsed = json.loads(raw_obj)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    return {}


def _redirect_target_evidence(final_url: str, video_id: str, host: str) -> str:
    """Classify the resolved target using only fixed enums; never expose its URL or path."""
    if not final_url or not video_id:
        return "redirect_unqualified_target"
    try:
        parsed = urllib.parse.urlsplit(final_url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if (parsed.scheme.lower() != "https" or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None or not hostname):
            return "redirect_unqualified_target"
        if not (hostname == host or hostname.endswith("." + host)):
            return "redirect_foreign_origin"
    except ValueError:
        return "redirect_unqualified_target"
    target = video_id.strip().lower()
    keys = [val.strip().lower() for key, val in urllib.parse.parse_qsl(parsed.query)
            if key.lower() == "viewkey"]
    path = parsed.path.lower().rstrip("/")
    if not path:
        return "redirect_same_site_home"
    if path in ("/view_video.php", "/video/show"):
        if not keys:
            return "redirect_missing_video_id"
        return "redirect_wrong_video_identity" if any(key != target for key in keys) else "matched"
    embed_m = _EMBED_PATH_RE.match(parsed.path)
    if embed_m:
        if embed_m.group(1).lower() != target or any(key != target for key in keys):
            return "redirect_wrong_video_identity"
        return "matched"
    return "redirect_noncanonical_route"


def _is_matching_pornhub_video_url(final_url: str, video_id: str, host: str) -> bool:
    return _redirect_target_evidence(final_url, video_id, host) == "matched"


def _check_pornhub_page(final_url: str, webpage: str, video_id: str, host: str, *, legacy_layout=False) -> bool:
    """Visible access decisions always outrank cached or stale media metadata."""
    target = _redirect_target_evidence(final_url, video_id, host)
    if target in ("redirect_foreign_origin", "redirect_unqualified_target"):
        _raise_structured_extractor_error("Redirect target not qualified for the requested source",
                                          phase="redirect_check", evidence_hint=target, video_id=video_id)
    inspector = _VisibleHtmlInspector()
    inspector.feed(webpage or "")
    inspector.close()
    msg, phase, hint = _classify_pornhub_redirect_or_block(
        final_url, webpage, inspector, canonical_video=target == "matched",
    )
    if hint != "redirect_missing_target":
        _raise_structured_extractor_error(msg, phase=phase, evidence_hint=hint, video_id=video_id)
    if inspector.has_locked_player:
        _raise_structured_extractor_error(
            "Video is locked", phase="metadata_missing", evidence_hint="login_redirect", video_id=video_id,
        )
    if target != "matched":
        # Legacy layout probe may yield a non-video page; it is never used as media.
        if legacy_layout and target in ("redirect_same_site_home", "redirect_missing_video_id", "redirect_noncanonical_route"):
            return False
        _raise_structured_extractor_error("Redirected away from the requested video page",
                                          phase="redirect_check", evidence_hint=target, video_id=video_id)
    return True


def _classify_pornhub_redirect_or_block(
    final_url: str,
    webpage: str,
    inspector: _VisibleHtmlInspector | None = None,
    *,
    canonical_video: bool = False,
) -> tuple[str, str, str]:
    """Classify a redirected or blocked PornHub HTML page without leaking URLs or raw bodies."""
    if inspector is None:
        inspector = _VisibleHtmlInspector()
        inspector.feed(webpage or "")
        inspector.close()

    parsed = urllib.parse.urlsplit(str(final_url or ""))
    path = parsed.path.lower()
    visible_low = inspector.visible_text.lower()
    err_joined = " ".join(inspector.error_texts).strip()
    err_low = err_joined.lower()

    if any(p.search(webpage or "") for p in _JS_CHALLENGE_PATTERNS) or any(
        tok in visible_low
        for tok in ("verify you are human", "checking your browser")
    ) or (not canonical_video and any(tok in visible_low for tok in ("just a moment", "attention required"))):
        return (
            "Protected by a JavaScript/anti-bot challenge",
            "page_fetch",
            "bot_challenge_redirect",
        )

    if any(tok in path for tok in _AGE_PATH_TOKENS) or any(
        tok in visible_low
        for tok in (
            "age verification required",
            "verify your age",
            "confirm your age",
            "prove your age",
            "age-verification required",
        )
    ):
        return (
            "Redirected to age verification page",
            "redirect_check",
            "age_verification_redirect",
        )

    geo_visible = inspector.has_geo_blocked_el or any(
        tok in visible_low
        for tok in (
            "unavailable in your country",
            "not available in your country",
            "unavailable in your state",
            "not available in your state",
            "unavailable in your region",
            "blocked in your country",
            "blocked in your state",
            "compliance with local law",
        )
    )
    if geo_visible or (
        any(tok in path for tok in _GEO_PATH_TOKENS)
        and any(tok in visible_low for tok in ("country", "state", "region", "jurisdiction", "law"))
    ):
        return (
            "Redirected to geo-restricted compliance notice",
            "redirect_check",
            "geo_blocked_redirect",
        )

    if any(tok in path for tok in _LOGIN_PATH_TOKENS) or any(
        tok in visible_low
        for tok in (
            "sign in to watch",
            "log in to watch",
            "log in to view",
            "sign in to view",
            "only available for registered users",
            "registered users only",
            "login required",
            "must be logged in",
        )
    ):
        return (
            "Redirected to login page; authentication required",
            "redirect_check",
            "login_redirect",
        )

    if err_joined or (
        any(tok in path for tok in _DISABLED_PATH_TOKENS)
        and any(tok in visible_low for tok in ("removed", "deleted", "disabled", "no longer available"))
    ):
        if any(tok in err_low for tok in ("unavailable in your country", "unavailable in your state", "geo")):
            return (
                "Video unavailable in this region",
                "metadata_missing",
                "geo_blocked_redirect",
            )
        if any(tok in err_low for tok in ("registered users", "sign in", "log in", "private")):
            return (
                "Video requires account login",
                "metadata_missing",
                "login_redirect",
            )
        return (
            "Video unavailable or disabled",
            "metadata_missing",
            "source_removed_notice",
        )

    return (
        "Redirected away from video page without playable metadata",
        "redirect_check",
        "redirect_missing_target",
    )


class _HardenedPornHubBaseMixin:
    """Shared SSRF/memory/policy hardening for single-video and playlist PornHub extractors."""

    _logged_in = False

    def _request_webpage(self, *args: Any, **kwargs: Any) -> Any:
        resp = InfoExtractor._request_webpage(self, *args, **kwargs)
        if resp is None or resp is False:
            return resp
        return _BoundedWebpageReader(resp, limit=_MAX_PORNHUB_HTML_BYTES)

    def _set_age_cookies(self, host: str) -> None:
        """Never fabricate age-verification or disclaimer cookies for a source."""
        return None

    def _download_webpage_handle(self, *args: Any, **kwargs: Any) -> Any:
        ret = InfoExtractor._download_webpage_handle(self, *args, **kwargs)
        if not ret:
            return ret
        webpage, urlh = ret
        if isinstance(webpage, str) and any(p.search(webpage) for p in _JS_CHALLENGE_PATTERNS):
            _raise_structured_extractor_error(
                "Protected by JavaScript/anti-bot challenge (RNKEY reload required)",
                phase="page_fetch",
                evidence_hint="bot_challenge_redirect",
            )
        return webpage, urlh


class PornHubIE(_HardenedPornHubBaseMixin, _UpstreamPornHubIE):
    """Hardened PornHub single-video extractor with accurate redirect/layout diagnostics."""

    IE_NAME = "PornHub"

    def _real_extract(self, url: str) -> dict[str, Any]:
        mobj = self._match_valid_url(url)
        host = (mobj.group("host") or "pornhub.com").lower().removeprefix("www.")
        video_id = mobj.group("id")

        self._login(host)
        self._set_age_cookies(host)

        req_url = f"https://www.{host}/view_video.php?viewkey={video_id}"
        webpage, urlh = self._download_webpage_handle(
            req_url,
            video_id,
            "Downloading pc webpage",
            impersonate=True,
        )
        final_url = str(getattr(urlh, "url", "") or req_url)

        # A visible refusal or non-canonical target cannot be made public by
        # stale media metadata. Hidden template noise is ignored by the inspector.
        _check_pornhub_page(final_url, webpage, video_id, host)
        flashvars = _extract_flashvars_dict(webpage)
        link_url = flashvars.get("link_url")
        if link_url and (not isinstance(link_url, str) or not _is_matching_pornhub_video_url(
            link_url, video_id, host
        )):
            _raise_structured_extractor_error(
                "Metadata does not identify the requested video", phase="metadata_missing",
                evidence_hint="metadata_identity_mismatch", video_id=video_id,
            )

        video_urls: list[tuple[str, int | None, str]] = []
        video_urls_set: set[str] = set()
        subtitles: dict[str, list[dict[str, str]]] = {}

        if flashvars:
            subtitle_url = url_or_none(flashvars.get("closedCaptionsFile"))
            if subtitle_url:
                subtitles.setdefault("en", []).append({"url": subtitle_url, "ext": "srt"})
            thumbnail = flashvars.get("image_url")
            duration = int_or_none(flashvars.get("video_duration"))
            media_definitions = flashvars.get("mediaDefinitions")
            if isinstance(media_definitions, list):
                for definition in media_definitions:
                    if not isinstance(definition, dict):
                        continue
                    video_url = definition.get("videoUrl")
                    if not video_url or not isinstance(video_url, str) or video_url in video_urls_set:
                        continue
                    video_urls_set.add(video_url)
                    fmt_hint = str(definition.get("format") or "").strip().lower()
                    video_urls.append((video_url, int_or_none(definition.get("quality")), fmt_hint))
        else:
            thumbnail, duration = None, None

        def _split_outside_quotes(text: str, delim: str) -> list[str]:
            parts: list[str] = []
            buf: list[str] = []
            quote = ""
            escaped = False
            for ch in text:
                if quote:
                    buf.append(ch)
                    if escaped:
                        escaped = False
                    elif ch == "\\":
                        escaped = True
                    elif ch == quote:
                        quote = ""
                elif ch in ("'", '"'):
                    quote = ch
                    buf.append(ch)
                elif ch == delim:
                    parts.append("".join(buf))
                    buf = []
                else:
                    buf.append(ch)
            parts.append("".join(buf))
            return parts

        def extract_js_vars(page_html: str, pattern: str, default: Any = NO_DEFAULT) -> dict[str, str]:
            assignments = self._search_regex(pattern, page_html, "encoded url", default=default)
            if not assignments:
                return {}
            js_vars: dict[str, str] = {}

            def parse_js_value(inp: str) -> str:
                inp = re.sub(r"/\*(?:(?!\*/).)*?\*/", "", inp)
                plus_parts = _split_outside_quotes(inp, "+")
                if len(plus_parts) > 1:
                    return functools.reduce(operator.concat, map(parse_js_value, plus_parts))
                inp = inp.strip()
                if inp in js_vars:
                    return js_vars[inp]
                return remove_quotes(inp)

            for assn in _split_outside_quotes(assignments, ";"):
                assn = assn.strip()
                if not assn or "=" not in assn:
                    continue
                assn = re.sub(r"^(?:var|let|const)\s+", "", assn)
                vname, value = assn.split("=", 1)
                js_vars[vname.strip()] = parse_js_value(value)
            return js_vars

        def add_video_url(video_url: Any, fmt_hint: str = "") -> None:
            v_url = url_or_none(video_url)
            if not v_url or v_url in video_urls_set:
                return
            video_urls.append((v_url, None, fmt_hint))
            video_urls_set.add(v_url)

        def parse_quality_items(quality_items: str) -> None:
            q_items = self._parse_json(quality_items, video_id, fatal=False)
            if not isinstance(q_items, list):
                return
            for item in q_items:
                if isinstance(item, dict):
                    add_video_url(item.get("url"), str(item.get("format") or "").strip().lower())

        if not video_urls:
            format_prefixes = ("media", "quality", "qualityItems")
            js_vars = extract_js_vars(
                webpage,
                r"(var\s+(?:{})_.+)".format("|".join(format_prefixes)),
                default=None,
            )
            if js_vars:
                for key, format_url in js_vars.items():
                    if key.startswith(format_prefixes[-1]):
                        parse_quality_items(format_url)
                    elif any(key.startswith(p) for p in format_prefixes[:2]):
                        add_video_url(format_url)

        for dl_m in re.finditer(
            r'<a[^>]+\bclass=["\']downloadBtn\b[^>]+\bhref=(["\'])(?P<url>(?:(?!\1).)+)\1',
            webpage,
        ):
            add_video_url(dl_m.group("url"))

        if not video_urls:
            # Bounded legacy TV layout fallback: never let a TV redirect mask a PC layout defect
            # or pollute the shared cookiejar with platform=tv after returning.
            cjar = getattr(getattr(self, "_downloader", None), "cookiejar", None)
            prev_platform_cookies = []

            def _platform_cookie_for_site(cookie):
                domain = (cookie.domain or "").lstrip(".").lower()
                root = host.lower().removeprefix("www.")
                return cookie.name == "platform" and (domain == root or domain.endswith("." + root))

            if cjar is not None:
                try:
                    prev_platform_cookies = [
                        c for c in cjar
                        if _platform_cookie_for_site(c)
                    ]
                except Exception:
                    prev_platform_cookies = []
            try:
                self._set_cookie(host, "platform", "tv")
                tv_page, tv_urlh = self._download_webpage_handle(
                    req_url,
                    video_id,
                    "Downloading tv webpage",
                    impersonate=True,
                )
                tv_final = str(getattr(tv_urlh, "url", "") or "")
                if _check_pornhub_page(tv_final, tv_page, video_id, host, legacy_layout=True):
                    tv_vars = extract_js_vars(tv_page, r"(var.+?mediastring.+?)</script>", default=None)
                    if isinstance(tv_vars, dict) and tv_vars.get("mediastring"):
                        add_video_url(tv_vars["mediastring"])
            except ExtractorError as exc:
                tv_status = _http_error_status(exc)
                if (
                    getattr(exc, "enc_evidence_hint", "") not in ("", "redirect_missing_target")
                    or (tv_status is not None and tv_status in (401, 403, 429))
                    or (tv_status is not None and 500 <= tv_status <= 599)
                ):
                    raise
            finally:
                if cjar is not None:
                    try:
                        for c in list(cjar):
                            if _platform_cookie_for_site(c):
                                cjar.clear(domain=c.domain, path=c.path, name=c.name)
                        for old_c in prev_platform_cookies:
                            cjar.set_cookie(old_c)
                    except Exception:
                        pass

        if not video_urls:
            _raise_structured_extractor_error(
                "Unable to extract playable flashvars or media definitions from video page (layout changed)",
                phase="json_layout",
                evidence_hint="json_layout_changed",
                video_id=video_id,
            )

        title = (
            self._html_search_meta("twitter:title", webpage, default=None)
            or self._html_search_regex(
                (
                    r'(?s)<h1[^>]+class=["\']title["\'][^>]*>(?P<title>.+?)</h1>',
                    r'<div[^>]+data-video-title=(["\'])(?P<title>(?:(?!\1).)+)\1',
                    r'shareTitle["\']\s*[=:]\s*(["\'])(?P<title>(?:(?!\1).)+)\1',
                ),
                webpage,
                "title",
                default=None,
                group="title",
            )
            or (str(flashvars.get("video_title") or "").strip() if flashvars else "")
            or video_id
        )

        # Build first-party Origin/Referer headers aligned with the resolved page origin.
        base_headers = self._get_headers(host)
        parsed_final = urllib.parse.urlsplit(final_url)
        final_host = (parsed_final.hostname or "").lower()
        if parsed_final.scheme.lower() == "https" and re.search(rf"(?:^|\.){_PORNHUB_HOST_RE}$", final_host):
            first_party_origin = f"https://{final_host}"
            first_party_referer = f"{first_party_origin}/view_video.php?viewkey={video_id}"
        else:
            first_party_origin = base_headers["Origin"]
            first_party_referer = base_headers["Referer"]
        api_headers = {
            "Origin": first_party_origin,
            "Referer": first_party_referer,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
        }

        upload_date = None
        formats: list[dict[str, Any]] = []

        def add_format(format_url: str, height: int | None = None, fmt_hint: str = "") -> None:
            headers = self._get_headers(host)
            ext = determine_ext(format_url)
            hint = str(fmt_hint or "").strip().lower()
            if ext == "mpd" or hint in ("mpd", "dash"):
                formats.extend(
                    self._extract_mpd_formats(
                        format_url, video_id, mpd_id="dash", fatal=False, headers=headers
                    )
                )
                return
            if ext == "m3u8" or hint == "hls":
                formats.extend(
                    self._extract_m3u8_formats(
                        format_url,
                        video_id,
                        "mp4",
                        entry_protocol="m3u8_native",
                        m3u8_id="hls",
                        fatal=False,
                        headers=headers,
                    )
                )
                return
            if not height:
                height = int_or_none(
                    self._search_regex(r"(?P<height>\d+)[pP]?_\d+[kK]", format_url, "height", default=None)
                )
            fmt_entry: dict[str, Any] = {
                "url": format_url,
                "format_id": format_field(height, None, "%dp"),
                "height": height,
            }
            if ext in ("mp4", "webm", "mov", "m4v", "flv"):
                fmt_entry["ext"] = ext
            elif hint in ("mp4", "webm", "mov", "m4v", "flv"):
                fmt_entry["ext"] = hint
            formats.append(fmt_entry)

        for video_url, height, fmt_hint in video_urls:
            if not upload_date:
                upload_date = self._search_regex(r"/(\d{6}/\d{2})/", video_url, "upload data", default=None)
                if upload_date:
                    upload_date = upload_date.replace("/", "")
            try:
                _vu_path = urllib.parse.urlsplit(video_url).path
            except ValueError:
                _vu_path = ""
            if _vu_path == "/video/get_media":
                # The JSON metadata route is first-party only. Resolve leading-slash
                # relative routes strictly against first_party_origin; never forward
                # origin/referer headers to a page-supplied foreign endpoint.
                candidate_url = video_url
                if candidate_url.startswith("/") and not candidate_url.startswith("//"):
                    candidate_url = urllib.parse.urljoin(f"{first_party_origin}/", candidate_url)
                try:
                    media_target = urllib.parse.urlsplit(candidate_url)
                    if (media_target.scheme != "https" or media_target.port not in (None, 443)
                            or media_target.username is not None or media_target.password is not None
                            or (media_target.hostname or "").lower() != urllib.parse.urlsplit(first_party_origin).hostname
                            or media_target.path != "/video/get_media"):
                        continue
                except ValueError:
                    continue
                try:
                    medias = self._download_json(
                        candidate_url,
                        video_id,
                        fatal=True,
                        headers=api_headers,
                        impersonate=True,
                    )
                except ExtractorError as exc:
                    gm_status = _http_error_status(exc)
                    if gm_status in (401, 403, 429) or (gm_status is not None and 500 <= gm_status <= 599):
                        # These are all requests to the same first-party endpoint.
                        # Stop on a denial or outage instead of probing alternate
                        # format parameters after a server-side refusal.
                        raise
                    continue
                if isinstance(medias, list):
                    for media in medias:
                        if not isinstance(media, dict):
                            continue
                        media_url = url_or_none(media.get("videoUrl"))
                        if not media_url:
                            continue
                        add_format(
                            media_url,
                            int_or_none(media.get("quality")),
                            str(media.get("format") or "").strip().lower(),
                        )
                continue
            add_format(video_url, height, fmt_hint)

        if not formats:
            _raise_structured_extractor_error(
                "No playable video formats were found in source metadata",
                phase="no_formats",
                evidence_hint="extractor_no_formats",
                video_id=video_id,
            )

        model_profile = (
            self._search_json(r"var\s+MODEL_PROFILE\s*=", webpage, "model profile", video_id, fatal=False)
            or {}
        )
        video_uploader = (
            self._html_search_regex(
                r'(?s)From:&nbsp;.+?<(?:a\b[^>]+\bhref=["\']/(?:(?:user|channel)s|model|pornstar)/|span\b[^>]+\bclass=["\']username)[^>]+>(.+?)<',
                webpage,
                "uploader",
                default=None,
            )
            or model_profile.get("username")
        )

        def extract_vote_count(kind: str, name: str) -> int | None:
            return self._extract_count(
                (
                    rf'<span[^>]+\bclass="votes{kind}"[^>]*>([\d,\.]+)</span>',
                    rf'<span[^>]+\bclass=["\']votes{kind}["\'][^>]*\bdata-rating=["\'](\d+)',
                ),
                webpage,
                name,
            )

        view_count = self._extract_count(r'<span class="count">([\d,\.]+)</span> [Vv]iews', webpage, "view")
        like_count = extract_vote_count("Up", "like")
        dislike_count = extract_vote_count("Down", "dislike")
        comment_count = self._extract_count(r"All Comments\s*<span>\(([\d,.]+)\)", webpage, "comment")

        info = self._search_json_ld(webpage, video_id, default={})
        info["description"] = None

        return merge_dicts(
            {
                "id": video_id,
                "uploader": video_uploader,
                "uploader_id": remove_start(model_profile.get("modelProfileLink"), "/model/"),
                "upload_date": upload_date,
                "title": title,
                "thumbnail": thumbnail,
                "duration": duration,
                "view_count": view_count,
                "like_count": like_count,
                "dislike_count": dislike_count,
                "comment_count": comment_count,
                "formats": formats,
                "age_limit": 18,
                **traverse_obj(
                    webpage,
                    {
                        "tags": ({find_elements(attr="data-label", value="tag")}, ..., {clean_html}),
                        "categories": ({find_elements(attr="data-label", value="category")}, ..., {clean_html}),
                        "cast": ({find_elements(attr="data-label", value="pornstar")}, ..., {clean_html}),
                    },
                ),
                "subtitles": subtitles,
                "http_headers": base_headers,
            },
            info,
        )


class PornHubPlaylistIE(_HardenedPornHubBaseMixin, _UpstreamPornHubPlaylistIE):
    """Hardened PornHub playlist extractor preserving HTTPS URLs and JS-challenge fail-closed behavior."""

    IE_NAME = "PornHubPlaylist"

    def _extract_entries(self, webpage: str, host: str) -> list[dict[str, Any]]:
        container = self._search_regex(
            r'(?s)(<div[^>]+class=["\']container.+)',
            webpage,
            "container",
            default=webpage,
        )
        return [
            self.url_result(
                f"https://www.{host}/{html.unescape(video_url)}",
                PornHubIE.ie_key(),
                video_title=html.unescape(item_title),
            )
            for video_url, item_title in orderedSet(
                re.findall(
                    r'href="/?(view_video\.php\?[^"]*\bviewkey=[A-Za-z0-9]+[^"]*)"[^>]*\s+title="([^"]+)"',
                    container,
                )
            )
        ]


def register_pornhub_extractor(ydl: Any) -> list[InfoExtractor]:
    """Register hardened PornHub video, playlist, and profile extractors ahead of built-ins."""
    registered: list[InfoExtractor] = []
    if _HAS_UPSTREAM_PORNHUB:
        registered.extend([PornHubIE(ydl), PornHubPlaylistIE(ydl)])
    registered.append(PornHubProfileIE(ydl))
    key_set = {inst.ie_key() for inst in registered}
    ies = getattr(ydl, "_ies", None)
    if isinstance(ies, dict):
        new_ies = {inst.ie_key(): inst for inst in registered}
        for key, val in ies.items():
            if key not in key_set:
                new_ies[key] = val
        ydl._ies = new_ies
    elif isinstance(ies, list):
        ydl._ies = registered + [ie for ie in ies if ie.ie_key() not in key_set]
    if hasattr(ydl, "_ies_instances") and isinstance(ydl._ies_instances, dict):
        for inst in registered:
            ydl._ies_instances[inst.ie_key()] = inst
            inst.set_downloader(ydl)
    return registered
