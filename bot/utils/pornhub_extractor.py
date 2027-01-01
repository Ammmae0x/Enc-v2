"""Hardened SSRF-guarded PornHub profile/model/pornstar/channel extractor.

Self-contained (stdlib + yt_dlp only) so ytdlp_worker.py can load it under `python3 -I`.
All HTTP traffic goes through the parent YoutubeDL instance's GuardedDL.urlopen().
"""

from __future__ import annotations

import html
import re
import time
import urllib.parse
from html.parser import HTMLParser
from typing import Any

from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
from yt_dlp.utils import ExtractorError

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
    """Wrap a yt-dlp HTTP response handle so cumulative .read() calls cannot exceed limit bytes."""

    def __init__(self, inner: Any, limit: int = _MAX_PORNHUB_HTML_BYTES) -> None:
        self._inner = inner
        self._limit = int(limit)
        self._bytes_read = 0

    def read(self, amt: int | None = None) -> bytes:
        hdrs = getattr(self._inner, "headers", None)
        if hdrs is not None and hasattr(hdrs, "get"):
            cl_raw = str(hdrs.get("Content-Length") or hdrs.get("content-length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > self._limit:
                self.close()
                raise ExtractorError("PornHub page exceeded the 4 MiB limit", expected=True)
        remaining = self._limit - self._bytes_read
        if remaining < 0:
            self.close()
            raise ExtractorError("PornHub page exceeded the 4 MiB limit", expected=True)
        cap = remaining if amt is None or amt < 0 else min(int(amt), remaining)
        buf = bytearray()
        while len(buf) <= cap:
            want = min(65536, cap + 1 - len(buf))
            if want <= 0:
                break
            chunk = self._inner.read(want)
            if not chunk:
                break
            buf.extend(chunk)
        self._bytes_read += len(buf)
        if self._bytes_read > self._limit:
            self.close()
            raise ExtractorError("PornHub page exceeded the 4 MiB limit", expected=True)
        return bytes(buf[:cap]) if amt is not None and amt >= 0 else bytes(buf)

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
        if resp is None:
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
        base_host = host.lower().removeprefix("www.")
        if base_host.startswith("pornhubpremium."):
            return
        cookie_domain = f".{base_host}"
        for name, val in (
            ("accessAgeDisclaimerPH", "1"),
            ("accessAgeDisclaimerUK", "1"),
            ("age_verified", "1"),
            ("platform", "pc"),
        ):
            self._set_cookie(cookie_domain, name, val)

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
            if k.lower() == "page" and v.strip().isdigit():
                explicit_page = max(1, int(v.strip()))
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


def register_pornhub_extractor(ydl: Any) -> list[InfoExtractor]:
    """Prepend hardened PornHubProfileIE ahead of yt-dlp's built-in PornHub list extractors."""
    inst = PornHubProfileIE(ydl)
    ies = getattr(ydl, "_ies", None)
    if isinstance(ies, dict):
        new_ies = {inst.ie_key(): inst}
        for key, val in ies.items():
            if key != inst.ie_key():
                new_ies[key] = val
        ydl._ies = new_ies
    elif isinstance(ies, list):
        ydl._ies = [inst] + [ie for ie in ies if ie.ie_key() != inst.ie_key()]
    if hasattr(ydl, "_ies_instances") and isinstance(ydl._ies_instances, dict):
        ydl._ies_instances[inst.ie_key()] = inst
        inst.set_downloader(ydl)
    return [inst]
