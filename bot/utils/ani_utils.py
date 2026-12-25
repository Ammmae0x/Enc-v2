from bot.utils.file_io import file_io
import asyncio
import copy
import difflib
import json
import os
import re
import string
import time as _time
from collections import OrderedDict
from datetime import datetime

import aiofiles
import aiohttp
import anitopy
import flag
import humanize

from bot import (
    _bot,
    conf,
    ffmpeg_file,
    filter_file,
    parse_file,
    release_name,
    release_name_b,
    rename_file,
)
from bot.utils.http_pool import get_http_session

from .bot_utils import (
    auto_rename,
    crc32,
    encode_job,
    get_codec,
    get_codecs,
    post_to_tgph,
    sync_to_async,
    text_filter,
    txt_to_str,
)
from .download_utils import download_atomic as p_dl
from .log_utils import log, logger
from .os_utils import check_ext, file_exists, get_stream_info, info

url = "https://graphql.anilist.co"

anime_query = """
query ($id: Int, $idMal:Int, $search: String, $type: MediaType, $asHtml: Boolean) {
  Media (id: $id, idMal: $idMal, search: $search, type: $type) {
    id
    idMal
    title {
      romaji
      english
      native
    }
    format
    status
    description (asHtml: $asHtml)
    startDate {
      year
      month
      day
    }
    season
    episodes
    duration
    countryOfOrigin
    source (version: 2)
    trailer {
      id
      site
      thumbnail
    }
    coverImage {
      extraLarge
      large
    }
    bannerImage
    genres
    averageScore
    nextAiringEpisode {
      airingAt
      timeUntilAiring
      episode
    }
    isAdult
    characters (role: MAIN, page: 1, perPage: 10) {
      nodes {
        id
        name {
          full
          native
        }
        image {
          large
        }
        description (asHtml: $asHtml)
        siteUrl
      }
    }
    studios (isMain: true) {
      nodes {
        name
        siteUrl
      }
    }
    siteUrl
  }
}
"""


airing_query = """
query ($id: Int, $mediaId: Int, $notYetAired: Boolean) {
  Page(page: 1, perPage: 50) {
    airingSchedules (id: $id, mediaId: $mediaId, notYetAired: $notYetAired) {
      id
      airingAt
      timeUntilAiring
      episode
      mediaId
      media {
        title {
          romaji
          english
          native
        }
        duration
        coverImage {
          extraLarge
        }
        nextAiringEpisode {
          airingAt
          timeUntilAiring
          episode
        }
        bannerImage
        averageScore
        siteUrl
      }
    }
  }
}
"""


_ANI_CACHE_MAX = 1000
_ANI_CACHE_TTL_S = 6.0 * 3600.0  # 6-hour TTL
_ANI_NEG_TTL_S = 300.0  # 5-minute negative TTL for genuine HTTP 200 misses
_ANI_CACHE: "OrderedDict[tuple[str, str], tuple[float, object]]" = OrderedDict()
_ANI_CACHE_HITS = 0
_ANI_CACHE_MISSES = 0


def clear_ani_cache() -> None:
    global _ANI_CACHE_HITS, _ANI_CACHE_MISSES
    _ANI_CACHE.clear()
    _ANI_CACHE_HITS = 0
    _ANI_CACHE_MISSES = 0


def get_ani_cache_stats() -> dict:
    return {
        "entries": len(_ANI_CACHE),
        "max_entries": _ANI_CACHE_MAX,
        "ttl_seconds": _ANI_CACHE_TTL_S,
        "hits": _ANI_CACHE_HITS,
        "misses": _ANI_CACHE_MISSES,
    }


async def fetch_anilist_hd_poster(
    title_or_filename: str,
    *,
    category: str | None = None,
    output_dir: str | None = None,
    timeout: float = 10.0,
    max_bytes: int = 8_000_000,
) -> str | None:
    """Fetch & normalize AniList HD cover poster strictly for `category == 'anime'`.

    Returns path to a temporary normalized JPEG cover, or `None` on non-anime, miss,
    size overflow (>8 MB), timeout (>10s), or network error.
    """
    if str(category or "").strip().lower() != "anime":
        return None
    raw_name = str(title_or_filename or "").strip()
    if not raw_name:
        return None

    search_title = raw_name
    try:
        parsed = anitopy.parse(os.path.basename(raw_name))
        if isinstance(parsed, dict) and str(parsed.get("anime_title") or "").strip():
            search_title = str(parsed["anime_title"]).strip()
        else:
            search_title = os.path.splitext(os.path.basename(raw_name))[0].strip() or raw_name
    except Exception:
        search_title = os.path.splitext(os.path.basename(raw_name))[0].strip() or raw_name

    media = await get_ani_info(title=search_title)
    if not isinstance(media, dict):
        return None
    cover_info = media.get("coverImage")
    if not isinstance(cover_info, dict):
        return None
    cover_url = str(cover_info.get("extraLarge") or cover_info.get("large") or "").strip()
    if not cover_url.lower().startswith(("https://", "http://")):
        return None

    import uuid as _uuid

    from .os_utils import prepare_hd_video_cover, s_remove

    eff_timeout = min(10.0, max(1.0, float(timeout or 10.0)))
    eff_cap = min(8_000_000, max(65536, int(max_bytes or 8_000_000)))
    base_dir = output_dir if (output_dir and await file_io(os.path.isdir, output_dir)) else "temp"
    await file_io(os.makedirs, base_dir, exist_ok=True)
    raw_path = os.path.join(base_dir, f"anilist_raw_{_uuid.uuid4().hex[:10]}.img")
    norm_path = os.path.join(base_dir, f"anilist_cover_{_uuid.uuid4().hex[:10]}.jpg")

    try:
        from urllib.parse import urljoin

        from bot.web.intake import resolve_and_validate_public_http_url

        session = await get_http_session()
        req_timeout = aiohttp.ClientTimeout(total=eff_timeout)
        cur_url = cover_url
        written = 0
        fetched = False
        for _ in range(5):
            cur_url = await resolve_and_validate_public_http_url(
                cur_url, fail_closed_on_dns_error=True
            )
            async with session.get(
                cur_url, timeout=req_timeout, allow_redirects=False
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        return None
                    cur_url = urljoin(cur_url, loc)
                    continue
                if resp.status != 200:
                    return None
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > eff_cap:
                    return None
                written = 0
                async with aiofiles.open(raw_path, "wb") as fh:
                    async for chunk in resp.content.iter_chunked(65536):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > eff_cap:
                            return None
                        await fh.write(chunk)
                fetched = True
                break
        if not fetched or written <= 0:
            return None
        normalized = await prepare_hd_video_cover(
            raw_path, thum=raw_path, output=norm_path
        )
        if normalized and await file_io(file_exists, normalized):
            return normalized
        return None
    except Exception:
        await file_io(s_remove, norm_path)
        return None
    finally:
        await file_io(s_remove, raw_path)


async def get_ani_info(title=None, query=anime_query, var=None):
    global _ANI_CACHE_HITS, _ANI_CACHE_MISSES
    try:
        variables = var or {"search": title, "type": "ANIME"}
        cache_key = (str(query), json.dumps(variables, sort_keys=True, default=str))
        now = _time.monotonic()
        cached = _ANI_CACHE.get(cache_key)
        if cached is not None:
            exp_ts, payload = cached
            if exp_ts > now:
                _ANI_CACHE.move_to_end(cache_key)
                _ANI_CACHE_HITS += 1
                return copy.deepcopy(payload)
            _ANI_CACHE.pop(cache_key, None)

        _ANI_CACHE_MISSES += 1
        timeout = aiohttp.ClientTimeout(total=15)
        session = await get_http_session()
        async with session.post(url, json={"query": query, "variables": variables}, timeout=timeout) as result:
            if result.status != 200:
                return None
            data = await result.json()
            if var:
                out_val = data
            elif isinstance(data, dict) and "data" in data and isinstance(data["data"], dict):
                out_val = data["data"].get("Media")
            else:
                out_val = None
            if out_val is not None:
                _ANI_CACHE[cache_key] = (now + _ANI_CACHE_TTL_S, copy.deepcopy(out_val))
            else:
                _ANI_CACHE[cache_key] = (now + _ANI_NEG_TTL_S, None)
            _ANI_CACHE.move_to_end(cache_key)
            while len(_ANI_CACHE) > _ANI_CACHE_MAX:
                _ANI_CACHE.popitem(last=False)
            return out_val
    except Exception:
        return None


_filter_cache = {
    "file_filter_raw": None,
    "file_filter_parsed": None,
    "release_filter_raw": None,
    "release_filter_parsed": None,
    "caption_filter_raw": None,
    "caption_filter_parsed": None,
}


async def get_cus_tag(fn, rg, caption=False):
    release_tag, file_tag, caption_tag = None, "", None
    file_filter, release_filter, caption_filter = await text_filter()

    if _filter_cache["release_filter_raw"] != release_filter:
        _filter_cache["release_filter_raw"] = release_filter
        parsed = []
        if release_filter:
            for item in release_filter.split("\n"):
                parts = item.split("|")
                if len(parts) > 2:
                    parsed.append((parts[0], parts[1], parts[2]))
        _filter_cache["release_filter_parsed"] = parsed

    if _filter_cache["file_filter_raw"] != file_filter:
        _filter_cache["file_filter_raw"] = file_filter
        parsed = []
        if file_filter:
            for item in file_filter.split("\n"):
                parts = item.split("|")
                if len(parts) > 2:
                    parsed.append((parts[0], parts[1], parts[2]))
        _filter_cache["file_filter_parsed"] = parsed

    if _filter_cache["caption_filter_raw"] != caption_filter:
        _filter_cache["caption_filter_raw"] = caption_filter
        parsed = []
        if caption_filter:
            for item in caption_filter.split("\n"):
                parts = item.split("||", maxsplit=1)
                if len(parts) >= 2:
                    sub_parsed = []
                    for sub_item in parts[1].split("||"):
                        sub_parts = sub_item.split("|")
                        if len(sub_parts) >= 2:
                            sub_parsed.append((sub_parts[0], sub_parts[1]))
                    parsed.append((parts[0], sub_parsed))
        _filter_cache["caption_filter_parsed"] = parsed
    if _filter_cache["release_filter_parsed"] and rg:
        rg_casefold = rg.casefold()
        for check, out, out1 in _filter_cache["release_filter_parsed"]:
            out_val = out1 if caption else out
            if check.casefold() != rg_casefold:
                continue
            if out_val.casefold() == "disable":
                break
            release_tag = out_val
            break

    if _filter_cache["file_filter_parsed"]:
        fn_casefold = fn.casefold()
        for check, out, out1 in _filter_cache["file_filter_parsed"]:
            out_val = out1 if caption else out
            if check.startswith("^"):
                if check.lstrip("^") not in fn:
                    continue
                if out_val.casefold() == "disable":
                    break
            else:
                if check.casefold() not in fn_casefold:
                    continue
            if out_val.casefold() == "disable":
                continue
            file_tag += out_val
            if check.startswith("^"):
                break
            if not caption:
                break
            file_tag += " "

    if _filter_cache["caption_filter_parsed"] and caption:
        for _check_r, _check_i in _filter_cache["caption_filter_parsed"]:
            if _check_r != rg:
                continue
            for check, out in _check_i:
                if check in fn:
                    caption_tag = out
                    break
            if caption_tag:
                break

    final_output = release_tag
    if caption_tag:
        final_output = (
            caption_tag + " : " + final_output if final_output else caption_tag
        )

    return file_tag.strip() if not final_output else final_output


async def get_file_tag(_infile, caption=False, audio_only=False, *, stream_info=None):
    out = None
    audio_count = 0
    _ainfo, _sinfo = (
        stream_info if stream_info is not None else await get_stream_info(_infile)
    )
    if not caption:
        if _ainfo:
            if len(_ainfo.split("|")) > 3:
                out = "MULTi"
            elif len(_ainfo.split("|")) == 3:
                out = "Tri"
            elif len(_ainfo.split("|")) == 2:
                out = "Dual"
                if _ainfo.split("|")[0] == _ainfo.split("|")[1]:
                    out = None if not audio_only else _ainfo.split("|")[0].capitalize()
            else:
                out = None if not audio_only else _ainfo.capitalize()
        elif _ainfo is None:
            out = "TBD"
    else:
        if _ainfo or _sinfo:
            out = ""
            if _ainfo:
                audio_count = len(_ainfo.split("|"))
                if audio_count > 3:
                    out += f"(Multi-Audio)[{audio_count}] "
                elif audio_count == 3:
                    out += "(Tri-Audio) "
                elif audio_count == 2:
                    if _ainfo.split("|")[0] == _ainfo.split("|")[1]:
                        pass
                    else:
                        out += "(Dual-Audio) "
            if _sinfo:
                subs = _sinfo.split("|")
                sub_count = len(subs)
                if sub_count > 2:
                    out += f"(Multi-Subs)[{sub_count}]"
                elif sub_count > 1:
                    __dual = False
                    if _ainfo and audio_count == 2:
                        if subs[0] == "eng" and subs[0] == subs[1]:
                            __dual = True
                    if not __dual:
                        if subs[0] != subs[1]:
                            out += f"({subs[0]} & {subs[1]} subs)"
                        else:
                            out += f"({subs[0].title()}-subs)"
                else:
                    __dual = False
                    if _ainfo and audio_count == 2:
                        if _sinfo == "eng":
                            __dual = True
                    if not __dual:
                        out += f"({_sinfo.title()}-sub)"
        else:
            out = None
    return out


def _safe_format_template(template: str, namespace: dict) -> str:
    try:
        return str(template).format(**namespace)
    except (KeyError, ValueError, IndexError):
        return str(template)


def _sanitize_parsed_name(value: str, fallback: str = "file.mkv") -> str:
    raw = str(value if value is not None else "").replace("\x00", "")
    raw = raw.lstrip("/\\")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        raw = raw[2:].lstrip("/\\")
    raw = raw.replace("\\", "/")
    parts = [seg for seg in raw.split("/") if seg not in ("", ".", "..")]
    if not parts:
        return fallback
    cleaned = " ".join(parts).strip()
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "")
    cleaned = cleaned.strip(". ") if cleaned in (".", "..") else cleaned.strip()
    return cleaned or fallback


def custom_rename(title, season, episode, audio, rcodec):
    res = str(_bot.custom_rename or "{title}")
    parts = str(rcodec).split() if rcodec else []
    quality = parts[0].strip() if len(parts) >= 1 else ""
    codec = parts[1].strip() if len(parts) >= 2 else ""
    season = "1" if not season else season
    res = _safe_format_template(res, locals())
    res = _sanitize_parsed_name(res.strip(), fallback="renamed")
    res += ".mkv"
    return res, res


def get_flag(lang_t):
    if not lang_t == "?":
        if "-" in lang_t:
            lang_t1, lang_t2 = lang_t.split("-", maxsplit=1)
            if lang_t2.isdigit():
                lang_t = lang_t1
            else:
                lang_t = lang_t2
        if lang_t.casefold() == "eng":
            lang_t = "US"
        elif lang_t.casefold() == "ara":
            lang_t = "Arabia"
        elif lang_t.casefold() == "hin":
            lang_t = "ind"
        elif lang_t.casefold() == "ind":
            lang_t = "Indonesia"
        elif lang_t.casefold() == "chi":
            lang_t = "China"
        try:
            import pycountry

            lang_t = pycountry.countries.search_fuzzy(lang_t)
        except Exception:
            return " 🇱🇱͜ "
        lang_t = lang_t[0].alpha_2
        lang_t = flag.flag(lang_t)
    return lang_t


async def filter_name(name, _filter):
    fil1 = fil2 = fil3 = ""
    try:
        from bot.utils.bot_utils import safe_read_text

        fil = None
        if _filter:
            fil = str(_filter).strip("\n")
        elif await file_io(file_exists, filter_file):
            raw_fil = await file_io(safe_read_text, filter_file, None)
            if raw_fil is None:
                return name, fil2, fil3
            fil = raw_fil.strip("\n")

        if fil is not None:
            parts = fil.split("\n")
            if len(parts) < 3:
                if not fil.strip():
                    return name, fil2, fil3
                from bot import LOGS

                LOGS.warning("[filter_name] Malformed filter (<3 lines); padding missing lines with disable.")
                parts = (parts + ["disable", "disable"])[:3]
            fil1, fil2, fil3 = parts[:3]

        if fil1 and fil1.casefold() != "disable":
            for i in fil1.split("|"):
                name = name.replace(i, "")
        if fil2.casefold() == "disable":
            fil2 = None
        if fil3.casefold() == "disable":
            fil3 = None
    except Exception as _exc:
        await logger(_exc)

    return name, fil2, fil3


_COUNTRY_CODE_ALIASES = {
    "UK": "GBR",
    "EL": "GRC",
    "XK": "XKX",
}


def conconvert(iso2_codes):
    if not iso2_codes:
        return ""
    raw = str(iso2_codes).strip()
    if not raw or raw.lower() in ("none", "null", "unknown"):
        return ""
    iso3_codes = iso2_codes
    try:
        upper = raw.upper()
        alias = _COUNTRY_CODE_ALIASES.get(upper)
        if alias:
            return alias.capitalize()
        import pycountry

        country = pycountry.countries.get(alpha_2=upper)
        if country and getattr(country, "alpha_3", None):
            return country.alpha_3.capitalize()
        if len(upper) == 3:
            country = pycountry.countries.get(alpha_3=upper)
            if country and getattr(country, "alpha_3", None):
                return country.alpha_3.capitalize()
        return ""
    except Exception as _exc:
        log(_exc)
    return iso3_codes


_FALLBACK_STRIP_EXTS = frozenset({
    ".mov", ".mp4", ".mkv", ".avi", ".flv", ".webm", ".wmv", ".m4v",
    ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".vob", ".ogv", ".3gp",
    ".rmvb", ".divx", ".asf", ".f4v", ".ogm", ".dat", ".mxf",
})
_MULTIPART_TOKEN_RE = re.compile(
    r"(?<![^\W_])(part|cd|disc)[ ._-]*([0-9]{1,4})(?![^\W_])", re.IGNORECASE
)
_TRAILING_FILENAME_TAGS_RE = re.compile(r"(?:\s+\[[^\[\]]+\])+$")


def _extract_multipart_token(filename: str) -> str | None:
    """Return the last explicit part marker in the source basename."""
    basename = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    stem, ext = os.path.splitext(basename)
    parts = list(_MULTIPART_TOKEN_RE.finditer(stem if ext.lower() in _FALLBACK_STRIP_EXTS else basename))
    if not parts:
        return None
    label, digits = parts[-1].groups()
    if label.lower() == "part":
        return f"Part {digits.zfill(3)}"
    return f"{'CD' if label.lower() == 'cd' else 'Disc'} {digits}"


def _preserve_multipart_token(filename: str, token: str | None) -> str:
    if not token:
        return filename
    stem, ext = os.path.splitext(filename)
    if ext.lower() not in _FALLBACK_STRIP_EXTS:
        stem, ext = filename, ""
    label, digits = token.split()
    if any(
        match.group(1).lower() == label.lower() and int(match.group(2)) == int(digits)
        for match in _MULTIPART_TOKEN_RE.finditer(stem)
    ):
        return filename
    tags = _TRAILING_FILENAME_TAGS_RE.search(stem)
    pos = tags.start() if tags else len(stem)
    return f"{stem[:pos].rstrip()} {token}{stem[pos:]}{ext}".lstrip()


_UUID_OR_HEX_RE = re.compile(
    r"^(?:[0-9a-f]{8}[-\s_]?[0-9a-f]{4}[-\s_]?[0-9a-f]{4}[-\s_]?[0-9a-f]{4}[-\s_]?[0-9a-f]{12}|[0-9a-f\s_-]{8,})$",
    re.IGNORECASE,
)
_ANILIST_STOPWORDS = frozenset({
    "the", "a", "an", "of", "in", "on", "to", "for", "and",
    "no", "wa", "ga", "wo", "de", "ni",
})


def _norm_anitopy_field(value, *, join_sep: str | None = " ") -> str | None:
    """Normalize an anitopy field (str or list/tuple) into a clean string or None."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        items = [str(x).strip() for x in value if x is not None and str(x).strip()]
        if not items:
            return None
        if join_sep is None:
            return items[0]
        return join_sep.join(items)
    cleaned = str(value).strip()
    return cleaned or None


def _normalize_season(value) -> str | None:
    sn = _norm_anitopy_field(value, join_sep=None)
    if sn and sn.isdigit() and sn.startswith("0"):
        sn = str(int(sn))
    if sn == "1":
        return None
    return sn


def _normalize_title_for_match(text: str) -> str:
    raw = re.sub(r"[^\w]+|_", " ", str(text or "").casefold(), flags=re.UNICODE)
    return " ".join(raw.split())


def _is_valid_anilist_match(query_title: str, media: dict, threshold: float = 0.60) -> bool:
    """Reject unrelated AniList hits caused by non-anime or UUID/random filenames."""
    if not query_title or not isinstance(media, dict):
        return False
    titles = media.get("title")
    if not isinstance(titles, dict):
        return False

    q_norm = _normalize_title_for_match(query_title)
    q_no_yr = re.sub(r"\s+(?:19|20)\d{2}$", "", q_norm).strip() or q_norm
    if not q_no_yr or _UUID_OR_HEX_RE.match(q_no_yr):
        return False
    if sum(1 for ch in q_no_yr if ch.isalpha()) < 2:
        return False

    q_compact = q_no_yr.replace(" ", "")
    q_tokens = q_no_yr.split()
    q_set = set(q_tokens)

    for key in ("english", "romaji", "native"):
        cand_raw = titles.get(key)
        if not cand_raw or not isinstance(cand_raw, str):
            continue
        c_norm = _normalize_title_for_match(cand_raw)
        if not c_norm:
            continue
        c_compact = c_norm.replace(" ", "")
        ratio = difflib.SequenceMatcher(None, q_no_yr, c_norm).ratio()
        compact_ratio = difflib.SequenceMatcher(None, q_compact, c_compact).ratio()
        if max(ratio, compact_ratio) >= threshold:
            return True

        c_tokens = c_norm.split()
        c_set = set(c_tokens)
        if all(t in c_set for t in q_tokens) and any(t not in _ANILIST_STOPWORDS for t in q_tokens):
            if (len(q_tokens) >= 2 and len(q_compact) >= 4) or (
                len(q_tokens) == 1 and len(q_tokens[0]) >= 5 and q_tokens[0] not in _ANILIST_STOPWORDS
            ):
                return True
        if (
            len(c_tokens) >= 2
            and len(c_compact) >= 6
            and all(t in q_set for t in c_tokens)
            and (len(c_tokens) / max(1, len(q_tokens))) >= 0.4
        ):
            return True

    return False


async def parse(
    name,
    _file=None,
    _ext=".mkv",
    anilist=True,
    cust_con=None,
    v=None,
    folder="downloads/",
    _filter=None,
    ccodec=None,
    direct=None,
    p_file=ffmpeg_file,
    cmd_override=None,
):
    part_token = _extract_multipart_token(name or "") or _extract_multipart_token(_file or "")
    try:
        if direct:
            safe_direct = _preserve_multipart_token(_sanitize_parsed_name(direct), part_token)
            return safe_direct, safe_direct
        _parsed = anitopy.parse(name)
        name, fil2, fil3 = await filter_name(name, _filter)

        ## Get info ##
        parsed = anitopy.parse(name)
        # title
        title = _norm_anitopy_field(parsed.get("anime_title"))
        # original title without the effects of filter
        or_title = _norm_anitopy_field(_parsed.get("anime_title"))
        # episode number
        epi = _norm_anitopy_field(parsed.get("episode_number"), join_sep="-")
        # season number
        sn = _normalize_season(parsed.get("anime_season"))
        # release group
        rg = _norm_anitopy_field(parsed.get("release_group"))
        # release information
        ri_raw = _norm_anitopy_field(parsed.get("release_information"))
        ri = f"[{ri_raw}]"
        # year
        yr = _norm_anitopy_field(parsed.get("anime_year"), join_sep=None)
        # episode title
        et = _norm_anitopy_field(parsed.get("episode_title"))
        not_allowed = "END", "MULTi", "WEB", "WEB-DL", "DDP5.1", "DDP2.0", "AAC2"
        et = None if (et and any(nall in et for nall in not_allowed)) else et
        # source
        sor = _norm_anitopy_field(parsed.get("source"))

        if title is None:
            raise Exception("Parsing Failed")
        title = f"{title} {yr}" if yr else title
        _file = name if not _file else _file
        folder += "/" if not folder.endswith("/") else ""
        _infile = folder + _file
        r_is_end = True if ri == "[END]" else False
        codec = await get_codec(p_file, cmd_override=cmd_override)
        codec = ccodec or codec
        con = None

        try:
            if await file_io(file_exists, parse_file) or not anilist:
                raise Exception("Anilist parsing Turned off")
            json = await get_ani_info(title)
            if (
                not json
                or not isinstance(json, dict)
                or not isinstance(json.get("title"), dict)
                or not _is_valid_anilist_match(title, json)
            ):
                raise Exception("No AniList match")
            ani_title = json["title"].get("english") or json["title"].get("romaji")
            if ani_title:
                title = ani_title
            con = json.get("countryOfOrigin") or ""
            con = (await sync_to_async(conconvert, con)) if con else ""
            te = f"{json.get('episodes')}" if json.get('episodes') is not None else None
            te = "0" + str(te) if te and epi and str(epi).startswith("0") else te
            title = string.capwords(title)
        except Exception:
            # log(Exception)
            te = None

        if getattr(get_file_tag, "__module__", None) == __name__:
            _st_info = await get_stream_info(_infile)
            a_con = await get_file_tag(_infile, stream_info=_st_info)
        else:
            _st_info = None
            a_con = await get_file_tag(_infile)
        a_con = await get_cus_tag(name, rg) if not a_con else a_con
        a_con = con if not a_con else a_con
        if not a_con:
            if _st_info is not None:
                a_con = await get_file_tag(_infile, audio_only=True, stream_info=_st_info)
            else:
                a_con = await get_file_tag(_infile, audio_only=True)
            if a_con == "?":
                a_con = None
        a_con = fil2 if (fil2 and fil2.casefold() != "auto") or fil2 is None else a_con

        a_con = cust_con if cust_con else a_con

        if len(title) > 33:
            f_title = title[:32] + "…"
            f_title = f_title.split(":")[0]
        else:
            f_title = title

        re_title = f_title
        ar = txt_to_str(rename_file)
        f_title = await auto_rename(f_title, or_title, ar)
        title = f_title if re_title != f_title else title

        if _bot.custom_rename:
            fn1, fn2 = custom_rename(f_title, sn, epi, a_con, codec)
            return (
                _preserve_multipart_token(_sanitize_parsed_name(fn1), part_token),
                _preserve_multipart_token(_sanitize_parsed_name(fn2), part_token),
            )

        file_name = ""
        file_name += release_name
        file_name += " "
        file_name += f_title
        if sn:
            file_name += " S"
            file_name += sn
        if epi:
            file_name += " - "
            file_name += epi
        if v:
            file_name += f"v{v}"
        if ((te and te == epi) and not sn) or r_is_end:
            file_name += " [END]"
        if a_con:
            file_name += f" [{a_con}]"
        file_name2 = file_name.replace(f_title, title)
        file_name2 = (
            file_name2.replace(release_name, release_name_b)
            if release_name
            else file_name2
        )
        file_name2 = (
            file_name2.replace(f"[{a_con}]", f"- {et} [{a_con}]")
            if et and a_con
            else file_name2
        )
        if codec:
            file_name2 += " "
            file_name2 += codec
        if sor:
            file_name2 += f" [{sor}]"
        file_name += ".mkv"
    except Exception as _exc:
        await logger(_exc)
        base_file = _sanitize_parsed_name(_file or name or "file.mkv")
        stem, raw_ext = os.path.splitext(base_file)
        raw_ext_low = raw_ext.lower()
        if raw_ext_low and (
            raw_ext_low in _FALLBACK_STRIP_EXTS
            or raw_ext_low == str(_ext or ".mkv").lower()
            or re.fullmatch(r"\.[a-z][a-z0-9]{1,4}", raw_ext_low)
        ):
            stem_clean = stem.strip() or "file"
        else:
            stem_clean = base_file.strip() or "file"
        suffix = f" {conf.C_LINK}.mkv" if conf.C_LINK else ".mkv"
        file_name = f"{stem_clean}{suffix}"
        file_name2 = file_name
    file_name = _preserve_multipart_token(_sanitize_parsed_name(file_name), part_token)
    file_name2 = _preserve_multipart_token(_sanitize_parsed_name(file_name2), part_token)
    return file_name, file_name2


async def dynamicthumb(name, thum="thumb2.jpg", anilist=True, _filter=None):
    title = epi = sn = rg = None
    try:
        name, fil2, fil3 = await filter_name(name, _filter)
        ## Get info ##
        parsed = anitopy.parse(name)
        # title
        title = _norm_anitopy_field(parsed.get("anime_title"))
        # episode number
        epi = _norm_anitopy_field(parsed.get("episode_number"), join_sep="-")
        # season number
        sn = _normalize_season(parsed.get("anime_season"))
        # release group
        rg = _norm_anitopy_field(parsed.get("release_group"))

        ar = txt_to_str(rename_file)
        tparse, title_ = await auto_rename(title, title, ar, general=True)
        anilist = False if not tparse else anilist
        title = title_

        if await file_io(file_exists, parse_file) or not anilist:
            raise Exception("Parsing turned off")
        t_title = title
        matched_ani = False
        try:
            json = await get_ani_info(title)
            if (
                json
                and isinstance(json, dict)
                and isinstance(json.get("title"), dict)
                and _is_valid_anilist_match(title, json)
            ):
                t_title = json["title"].get("english") or json["title"].get("romaji") or title
                matched_ani = True
        except Exception:
            pass
        if not matched_ani:
            return title, epi, sn, rg
        s_title = t_title
        if sn:
            s_title += " " + sn
        link = None
        try:
            json = await get_ani_info(s_title)
            if (
                json
                and isinstance(json, dict)
                and isinstance(json.get("coverImage"), dict)
                and (_is_valid_anilist_match(title, json) or _is_valid_anilist_match(t_title, json))
            ):
                link = json.get("coverImage").get("extraLarge")
        except Exception:
            pass
        if not link:
            try:
                json = await get_ani_info(title)
                if (
                    json
                    and isinstance(json, dict)
                    and isinstance(json.get("coverImage"), dict)
                    and _is_valid_anilist_match(title, json)
                ):
                    link = json.get("coverImage").get("extraLarge")
            except Exception:
                pass
        if link:
            await p_dl(link, thum)
    except Exception:
        pass
        # log(Exception)
    return title, epi, sn, rg


async def custcap(
    name,
    fname,
    anilist=True,
    cust_type=None,
    folder="encode/",
    ccd=None,
    ver=None,
    encoder=None,
    _filter=None,
    ccodec=None,
    direct=None,
    p_file=ffmpeg_file,
    cmd_override=None,
):
    if direct:
        return f"`{direct}`"
    if conf.FL_CAP:
        return f"`{fname}`"
    if not conf.EXT_CAP:
        return await simplecap(
            name,
            fname,
            anilist,
            cust_type,
            folder,
            ver,
            encoder,
            _filter,
            ccodec,
            direct,
            p_file,
            cmd_override=cmd_override,
        )
    try:
        name, fil2, fil3 = await filter_name(name, _filter)
        ## Get info ##
        parsed = anitopy.parse(name)
        # title
        title = _norm_anitopy_field(parsed.get("anime_title"))
        # episode number
        epi = _norm_anitopy_field(parsed.get("episode_number"), join_sep="-")
        # season number
        sn = _normalize_season(parsed.get("anime_season"))
        # release group
        rg = _norm_anitopy_field(parsed.get("release_group"))
        # release information
        ri_raw = _norm_anitopy_field(parsed.get("release_information"))
        ri = f"[{ri_raw}]" if ri_raw else ri_raw
        # year
        yr = _norm_anitopy_field(parsed.get("anime_year"), join_sep=None)
        # episode title
        et = _norm_anitopy_field(parsed.get("episode_title"))
        not_allowed = "END", "MULTi", "WEB", "WEB-DL", "DDP5.1", "DDP2.0", "AAC2"
        et = None if (et and any(nall in et for nall in not_allowed)) else et
        # source
        sor = _norm_anitopy_field(parsed.get("source"))

        if title is None:
            raise Exception("Parsing Failed")
        out = folder + fname
        ccd = conf.CAP_DECO if not ccd else ccd
        or_title = title
        r_is_end = True if ri == "[END]" else False
        codec = await get_codec(p_file, cmd_override=cmd_override)
        codec = ccodec or codec
        cap_info = await get_cus_tag(name, rg, True)
        cap_info = await get_file_tag(out, True) if not cap_info else cap_info

        auto = cap_info
        cap_info = (
            fil3 if (fil3 and fil3.casefold() != "auto") or fil3 is None else cap_info
        )
        cap_info = cust_type if cust_type else cap_info
        te = None
        try:
            if await file_io(file_exists, parse_file) or not anilist:
                raise Exception("Parsing turned off")
            json = await get_ani_info(title)
            if (
                not json
                or not isinstance(json, dict)
                or not isinstance(json.get("title"), dict)
                or not _is_valid_anilist_match(title, json)
            ):
                raise Exception("No AniList match")
            ani_title = json["title"].get("english") or json["title"].get("romaji")
            if ani_title:
                title = ani_title
            if sn:
                json_s = await get_ani_info(f"{title} {sn}")
                if (
                    json_s
                    and isinstance(json_s, dict)
                    and (_is_valid_anilist_match(or_title, json_s) or _is_valid_anilist_match(title, json_s))
                ):
                    json = json_s
            te = str(json.get("episodes")) if json and json.get("episodes") is not None else None
            te = "0" + str(te) if epi and epi.startswith("0") and te else te
        except Exception:
            pass

        title = string.capwords(title)
        ar = txt_to_str(rename_file)
        title = await auto_rename(title, or_title, ar, caption=True)
        crc32s, mi = None, None
        if await file_io(file_exists, out):
            crc32s, mi = await asyncio.gather(crc32(out), info(out))

        caption = f"**{ccd} Title:** `{title}`\n"
        if epi:
            caption += f"**{ccd} Episode:** `{epi}`"
        if ver:
            caption += f" (v{ver})"
            if not epi:
                caption += "\n"
        if epi:
            caption += "\n"
        if sn:
            caption += f"**{ccd} Season:** `{sn}`\n"
        if cap_info and mi:
            cap_info = _safe_format_template(cap_info, locals())
            caption += f"**{ccd} Type:** [{cap_info.strip()}]({mi})"
        elif cap_info:
            cap_info = _safe_format_template(cap_info, locals())
            caption += f"**{ccd} Type:** `{cap_info.strip()}`"
        if not r_is_end and ri:
            caption += f" `{ri}`"
        if epi == te or r_is_end:
            caption += " **[END]**\n"
        else:
            caption += "\n"
        if et:
            caption += f"**{ccd} Episode Title:** `{et}`\n"
        if codec:
            caption += f"**🌟:** `{codec}`"
            if sor:
                caption += f" `[{sor}]`"
            caption += "\n"
        if encoder:
            encr = encoder.replace("@", "", 1)
            caption += f"**{ccd} Encoder:** `{encr}`\n"
        caption += f"**{ccd} CRC32:** `[{crc32s}]`\n"
        caption += f"**🔗 {conf.C_LINK}**"
    except Exception as _exc:
        await logger(_exc)
        om = fname.split(".")[0]
        ot = om.split("@")[0]
        caption = f"**{ot}**\n**🔗 {conf.C_LINK}**"
    return caption


async def simplecap(
    name,
    fname,
    anilist=True,
    cust_type=None,
    folder="encode/",
    ver=None,
    encoder=None,
    _filter=None,
    ccodec=None,
    direct=None,
    p_file=ffmpeg_file,
    cmd_override=None,
):
    try:
        name, fil2, fil3 = await filter_name(name, _filter)
        ## Get info ##
        parsed = anitopy.parse(name)
        # title
        title = _norm_anitopy_field(parsed.get("anime_title"))
        # episode number
        epi = _norm_anitopy_field(parsed.get("episode_number"), join_sep="-")
        # season number
        sn = _normalize_season(parsed.get("anime_season"))
        # release group
        rg = _norm_anitopy_field(parsed.get("release_group"))
        # release information
        ri_raw = _norm_anitopy_field(parsed.get("release_information"))
        ri = f"[{ri_raw}]" if ri_raw else ri_raw
        # year
        yr = _norm_anitopy_field(parsed.get("anime_year"), join_sep=None)
        # episode title
        et = _norm_anitopy_field(parsed.get("episode_title"))
        not_allowed = "END", "MULTi", "WEB", "WEB-DL", "DDP5.1", "DDP2.0", "AAC2"
        et = None if (et and any(nall in et for nall in not_allowed)) else et
        # source
        sor = _norm_anitopy_field(parsed.get("source"))

        if title is None:
            raise Exception("Parsing Failed")
        out = folder + fname
        or_title = title
        r_is_end = True if ri == "[END]" else False
        codec = await get_codec(p_file, cmd_override=cmd_override)
        codec = ccodec or codec
        cap_info = await get_cus_tag(name, rg, True)
        _out_st_info = None
        if not cap_info or getattr(get_file_tag, "__module__", None) == __name__:
            if getattr(get_file_tag, "__module__", None) == __name__:
                _out_st_info = await get_stream_info(out)
        if not cap_info:
            if _out_st_info is not None:
                cap_info = await get_file_tag(out, True, stream_info=_out_st_info)
            else:
                cap_info = await get_file_tag(out, True)

        auto = cap_info
        cap_info = (
            fil3 if (fil3 and fil3.casefold() != "auto") or fil3 is None else cap_info
        )
        cap_info = cust_type if cust_type else cap_info
        if _out_st_info is not None:
            a_con = await get_file_tag(out, stream_info=_out_st_info)
        else:
            a_con = await get_file_tag(out)
        a_con = await get_cus_tag(name, rg) if not a_con else a_con
        if not a_con:
            if _out_st_info is not None:
                a_con = await get_file_tag(out, audio_only=True, stream_info=_out_st_info)
            else:
                a_con = await get_file_tag(out, audio_only=True)
            if a_con == "?":
                a_con = None
        a_con = (
            fil2 if (fil2 and fil2.casefold() != "auto") or fil2 is None else a_con
        )
        encr = encoder.replace("@", "", 1) if encoder else ""
        te = None
        try:
            if await file_io(file_exists, parse_file) or not anilist:
                raise Exception("Parsing turned off")
            json = await get_ani_info(title)
            if (
                not json
                or not isinstance(json, dict)
                or not isinstance(json.get("title"), dict)
                or not _is_valid_anilist_match(title, json)
            ):
                raise Exception("No AniList match")
            ani_title = json["title"].get("english") or json["title"].get("romaji")
            if ani_title:
                title = ani_title
            if sn:
                json_s = await get_ani_info(f"{title} {sn}")
                if (
                    json_s
                    and isinstance(json_s, dict)
                    and (_is_valid_anilist_match(or_title, json_s) or _is_valid_anilist_match(title, json_s))
                ):
                    json = json_s
            te = str(json.get("episodes")) if json and json.get("episodes") is not None else None
            te = "0" + str(te) if epi and epi.startswith("0") and te else te
        except Exception:
            # log(Exception)
            pass

        title = string.capwords(title)
        ar = txt_to_str(rename_file)
        title = await auto_rename(title, or_title, ar, caption=True)
        crc32s, mi = None, None
        if await file_io(file_exists, out):
            crc32s, mi = await asyncio.gather(crc32(out), info(out))
        caption = ""
        caption += release_name_b
        caption += " "
        caption += title
        if sn:
            caption += " S"
            caption += sn
        if epi:
            caption += " - "
            caption += epi
        if ver:
            caption += f"v{ver}"
        if et:
            caption += f" - {et}"
        if not r_is_end and ri:
            caption += f" {ri}"
        if epi == te or r_is_end:
            caption += " [END]"
        if codec:
            caption += f" {codec}"
        if sor:
            caption += f" [{sor}]"
        if a_con and a_con.casefold() not in ("dual", "multi", "tbd", "tri"):
            caption += f" [{a_con}]"
        if cap_info:
            cap_info = _safe_format_template(cap_info, locals())
            caption += f" {cap_info.strip()}"
        if encoder:
            caption += f"-{encr}"
        caption += f" [{crc32s}]"
        caption += check_ext(fname, get_split=True)[2]
        if mi and conf.MI_CAP:
            caption = f"**[{caption}]({mi})**"
        else:
            caption = f"`{caption}`"
    except Exception as _exc:
        await logger(_exc)
        caption = f"`{fname}`"
    return caption


async def qparse(name, ver=None, fil=None, rdir=None, ani=True, cmd_override=None):
    return (
        await parse(
            name,
            anilist=ani,
            v=ver,
            _filter=fil,
            direct=rdir,
            cmd_override=cmd_override,
        )
    )[0]


async def qparse_t(name, ver=None, fil=None):
    parsed_name = await qparse(name, ver, fil)
    res = anitopy.parse(parsed_name)
    title = _norm_anitopy_field(res.get("anime_title")) or parsed_name or str(name or "")
    yr_part = _norm_anitopy_field(res.get("anime_year"), join_sep=None)
    sn_part = _norm_anitopy_field(res.get("anime_season"), join_sep=None)
    return title + "".join(
        f" {x}" if x else "" for x in (yr_part, sn_part)
    )


async def f_post(
    name,
    out,
    anilist=True,
    fcodec=None,
    mi=None,
    _filter=None,
    evt=True,
    direct=None,
    p_file=ffmpeg_file,
    *,
    pending_file=None,
    pending_files=None,
):
    if conf.NO_BANNER:
        return None, None
    _active_pending = pending_file if pending_file is not None else encode_job.pending()
    if _active_pending != ffmpeg_file:
        return None, None
    try:
        name = (await filter_name(name, _filter))[0]
        ## Get info ##
        name = direct or name
        parsed = anitopy.parse(name)
        # title
        title = _norm_anitopy_field(parsed.get("anime_title"))
        # episode number
        epi = _norm_anitopy_field(parsed.get("episode_number"), join_sep="-")
        if epi and not evt:
            if epi in ("1", "01", "001"):
                epi = None
            else:
                return None, None
        # season number
        sn = _normalize_season(parsed.get("anime_season"))
        # release group
        rg = _norm_anitopy_field(parsed.get("release_group"))

        ar = txt_to_str(rename_file)
        tparse, title_ = await auto_rename(title, title, ar, general=True)
        anilist = False if not tparse else anilist
        title = title_
        _codec_pending = pending_files if pending_files is not None else encode_job.get_pending()
        codec = fcodec if fcodec else await get_codecs(_codec_pending)

        try:
            if await file_io(file_exists, parse_file) or not anilist or direct:
                raise Exception("Parsing turned off")
            json = await get_ani_info(title)
            if (
                not json
                or not isinstance(json, dict)
                or not isinstance(json.get("title"), dict)
                or not _is_valid_anilist_match(title, json)
            ):
                raise Exception("No AniList match")
            if sn:
                s_title = title + " " + sn
                json2 = await get_ani_info(s_title) or json
            else:
                json2 = json
            ani_title = json["title"].get("english") or json["title"].get("romaji")
            if ani_title:
                title = ani_title
            title_r = json["title"].get("romaji") or "N/A"
            id_ = (json2.get("id") if isinstance(json2, dict) else None) or (json.get("id") if isinstance(json, dict) else None)
            pic_url = f"https://img.anili.st/media/{id_}" if id_ else "https://upload.wikimedia.org/wikipedia/commons/d/d1/Image_not_available.png"
            con = f"{json.get('countryOfOrigin', '')}"
            gen = json.get("genres")
            genre = ""
        except Exception:
            title_r = "N/A"
            cflag = con = "?"
            gen = None
            pic_url = "https://upload.wikimedia.org/wikipedia/commons/d/d1/Image_not_available.png"
        a_lang = ""
        s_lang = ""

        _ainfo, _sinfo = await get_stream_info(out)
        if _ainfo:
            for a_lang_t in _ainfo.split("|"):
                a_lang += await sync_to_async(get_flag, a_lang_t)
                a_lang += ", "
            a_lang = a_lang.strip(", ")
        else:
            a_lang = "N/A"
        if _sinfo:
            for s_lang_t in _sinfo.split("|"):
                s_lang += await sync_to_async(get_flag, s_lang_t)
                s_lang += ", "
            s_lang = s_lang.strip(", ")
        else:
            s_lang = "N/A"

        try:
            cflag = flag.flag(con) if con and con != "?" else (con or "?")
        except Exception:
            cflag = "?"
        if gen:
            for x in gen:
                genre += "#" + (x.replace(" ", "_")).replace("-", "_") + " "

        msg = f"[{cflag}]"
        if title == title_r:
            msg += f"`{title}`"
        else:
            msg += f"**{title_r}** | `{title}`"
        msg += "\n\n"
        if rg and mi:
            msg += f"**Source:** **[[{rg}]]({mi})**\n\n"
        elif rg:
            msg += f"**Source:** **[{rg}]**\n\n"
        elif mi:
            msg += f"**MediaInfo:** **[View Report]({mi})**\n\n"
        if gen and genre:
            msg += f"**‣ Genre** : {genre}\n"
        if epi:
            msg += f"**‣ Episode** : `{epi}`\n"
        if sn:
            msg += f"**‣ Season** : `{sn}`\n"
        msg += f"**‣ Quality** : `{codec}`\n"
        msg += f"**‣ Audio(s)** : `{a_lang}`\n"
        msg += f"**‣ Subtitle(s)** : `{s_lang}`\n"
    except Exception as _exc:
        pic_url = None
        msg = None
        await logger(_exc)
    return pic_url, msg


# Default templates for Query Formatting
# https://github.com/UsergeTeam/Userge-Plugins/blob/dev/plugins/utils/anilist/__main__.py
ANIME_TEMPLATE = """[{c_flag}]**{romaji}**

**ID | MAL ID:** `{idm}` | `{idmal}`
➤ **SOURCE:** `{source}`
➤ **TYPE:** `{formats}`
➤ **GENRES:** `{genre}`
➤ **SEASON:** `{season}`
➤ **EPISODES:** `{episodes}`
➤ **STATUS:** `{status}`
➤ **NEXT AIRING:** `{air_on}`
➤ **SCORE:** `{score}%` 🌟
➤ **ADULT RATED:** `{adult}`
🎬 {trailer_link}
📖 [Synopsis & More]({synopsis_link})"""


def make_it_rw(time_stamp, as_countdown=False):
    """Converting Time Stamp to Readable Format"""
    if as_countdown:
        now = datetime.now()
        air_time = datetime.fromtimestamp(time_stamp)
        return str(humanize.naturaltime(now - air_time))
    return str(humanize.naturaldate(datetime.fromtimestamp(time_stamp)))


async def anime_arch(query, arg):
    """Search Anime Info"""
    vars_ = {"search": query, "asHtml": True, "type": "ANIME"}
    if query.isdigit():
        if arg.m:
            vars_ = {"idMal": int(query), "asHtml": True, "type": "ANIME"}
        else:
            vars_ = {"id": int(query), "asHtml": True, "type": "ANIME"}

    result = await get_ani_info(query=anime_query, var=vars_)
    if not result or not isinstance(result, dict):
        raise Exception("Anime not found on AniList")
    error = result.get("errors")
    if error:
        log(e=f"**ANILIST RETURNED FOLLOWING ERROR:**\n\n`{error}`")
        error_sts = error[0].get("message")
        raise Exception(f"[{error_sts}]")

    if not result.get("data") or not result["data"].get("Media"):
        raise Exception("Anime not found on AniList")

    data = result["data"]["Media"]
    # Data of all fields in returned json
    # pylint: disable=possibly-unused-variable
    idm = data.get("id")
    idmal = data.get("idMal")
    title_obj = data.get("title") or {}
    romaji = title_obj.get("romaji") or title_obj.get("english") or title_obj.get("native") or "N/A"
    english = title_obj.get("english") or romaji
    native = title_obj.get("native") or romaji
    formats = data.get("format")
    status = data.get("status")
    synopsis = data.get("description") or "N/A"
    season = data.get("season")
    episodes = data.get("episodes")
    duration = data.get("duration")
    country = data.get("countryOfOrigin")
    try:
        c_flag = flag.flag(country) if country else "?"
    except Exception:
        c_flag = "?"
    source = data.get("source")
    cover_obj = data.get("coverImage") or {}
    coverImg = cover_obj.get("extraLarge")
    bannerImg = data.get("bannerImage")
    genres = data.get("genres") or []
    genre = genres[0] if genres else None
    if genre and len(genres) > 1:
        genre = ", ".join(genres)
    score = data.get("averageScore")
    air_on = None
    next_air_obj = data.get("nextAiringEpisode")
    if isinstance(next_air_obj, dict) and next_air_obj.get("airingAt") is not None:
        nextAir = next_air_obj["airingAt"]
        air_on = make_it_rw(nextAir)
    s_date = data.get("startDate") or {}
    adult = data.get("isAdult")
    trailer_link = "N/A"

    trailer_obj = data.get("trailer")
    if isinstance(trailer_obj, dict) and trailer_obj.get("site") == "youtube" and trailer_obj.get("id"):
        trailer_link = f"[Trailer](https://youtu.be/{trailer_obj['id']})"
    char_list = []
    for character in (data.get("characters") or {}).get("nodes") or []:
        if not isinstance(character, dict):
            continue
        c_img = (character.get("image") or {}).get("large") or ""
        c_name = character.get("name") or {}
        c_full = c_name.get("full") or "Unknown"
        c_native = c_name.get("native") or ""
        c_url = character.get("siteUrl") or "#"
        c_id = character.get("id") or "N/A"
        c_desc = character.get("description") or "N/A"
        char_list.append(
            f"<br>"
            f"""<a href="{c_url}">"""
            f"""<img src="{c_img}"/></a>"""
            f"<br>"
            f"<h3>{c_full}</h3>"
            f"<em>{c_flag} {c_native}</em><br>"
            f"<b>Character ID</b>: {c_id}<br>"
            f"<h4>About Character and Role:</h4>{c_desc}"
            f"<br><br>"
        )
    html_char = "".join(char_list)

    studio_nodes = (data.get("studios") or {}).get("nodes") or []
    studios = "".join(
        "<a href='{}'>• {}</a> ".format(studio.get("siteUrl") or "#", studio.get("name") or "Unknown")
        for studio in studio_nodes
        if isinstance(studio, dict)
    )
    url = data.get("siteUrl")

    title_img = coverImg or bannerImg or ""
    pc_list = [
        f"<img src='{title_img}' title={romaji}/>" if title_img else "",
        f"<h1>[{c_flag}] {native}</h1>",
        "<h3>Synopsis:</h3>",
        synopsis,
        "<br>"
    ]
    if html_char:
        pc_list.append("<h2>Main Characters:</h2>")
        pc_list.append(html_char)
        pc_list.append("<br><br>")
    start_str = f"{s_date.get('day') or '?'}/{s_date.get('month') or '?'}/{s_date.get('year') or '?'}" if isinstance(s_date, dict) else "N/A"
    pc_list.extend([
        "<h3>More Info:</h3>",
        f"<b>Started On:</b> {start_str}",
        f"<br><b>Studios:</b> {studios}<br>",
        f"<a href='https://myanimelist.net/anime/{idmal}'>View on MAL</a>" if idmal else "",
        f"<a href='{url}'> View on anilist.co</a>" if url else "",
        f"<img src='{bannerImg}'/>" if bannerImg else ""
    ])
    html_pc = "".join(pc_list)

    title_h = english or romaji
    synopsis_link = (await post_to_tgph(title_h, html_pc))["url"]
    finals_ = ANIME_TEMPLATE.format(**locals())
    return title_img or None, finals_


async def airing_anim(query):
    """Get Airing Detail of Anime"""
    vars_ = {"search": query, "asHtml": True, "type": "ANIME"}
    if query.isdigit():
        vars_ = {"id": int(query), "asHtml": True, "type": "ANIME"}
    result = await get_ani_info(query=anime_query, var=vars_)
    if not result or not isinstance(result, dict):
        raise Exception("Anime not found on AniList")
    error = result.get("errors")
    if error:
        log(e=f"**ANILIST RETURNED FOLLOWING ERROR:**\n\n`{error}`")
        error_sts = error[0].get("message")
        raise Exception(f"[{error_sts}]")

    if not result.get("data") or not result["data"].get("Media"):
        raise Exception("Anime not found on AniList")

    data = result["data"]["Media"]

    # Airing Details
    mid = data.get("id")
    title_obj = data.get("title") or {}
    romaji = title_obj.get("romaji") or title_obj.get("english") or title_obj.get("native") or "N/A"
    english = title_obj.get("english") or romaji
    native = title_obj.get("native") or romaji
    status = data.get("status")
    episodes = data.get("episodes")
    country = data.get("countryOfOrigin")
    try:
        c_flag = flag.flag(country) if country else "?"
    except Exception:
        c_flag = "?"
    source = data.get("source")
    coverImg = (data.get("coverImage") or {}).get("extraLarge")
    genres = data.get("genres") or []
    genre = genres[0] if genres else None
    if genre and len(genres) > 1:
        genre = ", ".join(genres)
    score = data.get("averageScore")
    air_on = None
    episode = None
    next_air_obj = data.get("nextAiringEpisode")
    if isinstance(next_air_obj, dict) and next_air_obj.get("airingAt") is not None:
        nextAir = next_air_obj["airingAt"]
        episode = next_air_obj.get("episode")
        air_on = make_it_rw(nextAir, True)

    title_ = english or romaji
    out = f"[{c_flag}] **{native}** \n   (`{title_}`)"
    out += f"\n\n**ID:** `{mid}`"
    out += f"\n**Status:** `{status}`\n"
    out += f"**Source:** `{source}`\n"
    out += f"**Score:** `{score}`\n"
    out += f"**Genres:** `{genre}`\n"
    if air_on:
        out += f"**Airing Episode:** `[{episode}/{episodes}]`\n"
        out += f"\n`{air_on}`"
    return coverImg, out
