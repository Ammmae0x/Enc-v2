"""Pure-stdlib media host registry, mirror normalization, host policies, and error classification.

Zero external or `yt_dlp` imports so parent modules, web intake, Telegram handlers, and the
isolated `python3 -I` worker (`ytdlp_worker.py`) can all share a single source of truth.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# Tier 1-5 public non-DRM host registries
# ---------------------------------------------------------------------------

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
)

GOFILE_DOMAINS = ("gofile.io",)
FILESTER_DOMAINS = ("filester.si", "filester.me")
PIXELDRAIN_DOMAINS = ("pixeldrain.com", "pixeldrain.net")
COOMER_DOMAINS = ("coomer.st", "coomer.su", "coomer.party")
KEMONO_DOMAINS = ("kemono.cr", "kemono.su", "kemono.party")
MEDIAFIRE_DOMAINS = ("mediafire.com",)
CATBOX_DIRECT_DOMAINS = ("files.catbox.moe", "litter.catbox.moe")
CATBOX_DOMAINS = ("catbox.moe", "files.catbox.moe", "litter.catbox.moe")

# Audited public embed hosts (pure HTTP/HTML/JSON without hard JS walls or DRM).
SENDVID_DOMAINS = ("sendvid.com",)
TURBO_DOMAINS = ("turbo.cr",)
YOURUPLOAD_DOMAINS = ("yourupload.com",)
CYBERFILE_DOMAINS = ("cyberfile.me",)
DROPBOX_DOMAINS = ("dropbox.com",)

# Known public Chibisafe/Lolisafe instances (generic adapter also matches via API/HTML).
CHIBISAFE_DOMAINS = (
    "safe.moe",
    "k.koyu.space",
    "chibisafe.app",
)

# Tier 1: Primary tube networks & regional/mobile mirrors (built-in yt-dlp + hardened profiles).
TIER1_TUBE_DOMAINS = (
    # Aylo / MindGeek
    "pornhub.com",
    "pornhub.net",
    "pornhub.org",
    "pornhubpremium.com",
    "redtube.com",
    "youporn.com",
    "tube8.com",
    "thumbzilla.com",
    # WGCZ
    "xvideos.com",
    "xvideos2.com",
    "xvideos3.com",
    "xvideos4.com",
    "xvideos5.com",
    "xvideos9.com",
    "xvideos.es",
    "xnxx.com",
    "xnxx2.com",
    "xnxx3.com",
    "xnxx.tv",
    # xHamster
    "xhamster.com",
    "xhamster2.com",
    "xhamster3.com",
    "xhamster4.com",
    "xhamster5.com",
    "xhamster8.com",
    "xhamster12.com",
    "xhamster13.com",
    "xhamster17.com",
    "xhamster18.com",
    "xhamster19.com",
    "xhamster.desi",
    "xhamster1.desi",
    "xhamster2.desi",
    "xhamster3.desi",
    "xhamster4.desi",
    "xhamster19.desi",
    "xhamster42.desi",
    "xhms.pro",
    "xhvid.com",
    # SpankBang & Eporner
    "spankbang.com",
    "spankbang.party",
    "eporner.com",
)

# Tier 2: Extended public tube, amateur, high-bitrate & booru/anime ecosystems.
TIER2_TUBE_DOMAINS = (
    "hqporner.com",
    "motherless.com",
    "rule34video.com",
    "beeg.com",
    "drtuber.com",
    "nuvid.com",
    "sunporno.com",
    "porntrex.com",
    "pornone.com",
    "pornflip.com",
    "porntop.com",
    "sexu.com",
    "tnaflix.com",
    "empflix.com",
    "heavy-r.com",
    "sxyprn.com",
    "thisvid.com",
    "camwhores.tv",
    "gotporn.com",
    "fuq.com",
    "porn.com",
    "pornhd.com",
    "porn00.org",
    "porn300.com",
    "porndig.com",
    "pornhat.com",
    "porngo.com",
    "vporn.com",
    "xozilla.com",
    "xfreehd.com",
    "anysex.com",
    "tubegalore.com",
    "pornkai.com",
    "4tube.com",
    "fux.com",
    "pornerbros.com",
    "slutload.com",
    "hellporno.com",
    "xxxbunker.com",
    "fapello.com",
    "erome.com",
    "iwara.tv",
    "hanime.tv",
    "rule34.xxx",
    "gelbooru.com",
    "danbooru.donmai.us",
    "e621.net",
    "pmvhaven.com",
    "rexporn.pro",
    "fullporn.to",
    "youjizz.com",
    "xbabe.com",
    "noodlemagazine.com",
    # Live-verified Wave 1-4 expansion
    "3movs.com",
    "7mmtv.sx",
    "alotporn.com",
    "alphaporno.com",
    "bravoporn.com",
    "bravoteens.com",
    "cumlouder.com",
    "erome.tv",
    "gayboystube.com",
    "hdporn.video",
    "hdsex.org",
    "hellmoms.com",
    "hentaicity.com",
    "hentaiworld.tv",
    "homemoviestube.com",
    "iceporn.com",
    "iceporn.club",
    "lovehomeporn.com",
    "mature.nl",
    "moviefap.com",
    "nudevista.com",
    "nuvid.tv",
    "peekvids.com",
    "playvids.com",
    "porn00.tv",
    "porn7.xxx",
    "pornhd.tube",
    "pornjam.com",
    "pornovoisines.com",
    "pornv.xxx",
    "pornwhite.com",
    "realbooru.com",
    "sex.com",
    "sextvx.com",
    "shameless.com",
    "superporn.com",
    "tabootube.xxx",
    "teenxy.com",
    "thothub.to",
    "thothub.is",
    "thothub.lol",
    "thothub.mx",
    "thothub.org",
    "thothub.ru",
    "trannytube.tv",
    "tubev.sex",
    "vikiporn.com",
    "vporno.tv",
    "watchmygf.me",
    "watchporn.to",
    "x-x-x.video",
    "xhand.net",
    "xmegadrive.com",
    "xmegadrive.tv",
    "xxxymovies.com",
    "yespornplease.sexy",
    "zbporn.com",
    "zenporn.com",
)

PMVHAVEN_DOMAINS = ("pmvhaven.com",)

# Tier 3: TXXX / TubeCorporate network & KVS (kt_player) ecosystems.
TIER3_KVS_DOMAINS = (
    "txxx.com",
    "txxx.tube",
    "hclips.com",
    "upornia.com",
    "upornia.tube",
    "hotmovs.com",
    "hotmovs.tube",
    "voyeurhit.com",
    "voyeurhit.tube",
    "tubepornclassic.com",
    "vjav.com",
    "vjav.tube",
    "shemalez.com",
    "thegay.com",
    "inporn.com",
    "pornzog.com",
    "manysex.com",
    "uiporn.com",
    "pervertium.com",
    "squirting.world",
    "josporn.net",
    "camstreams.tv",
    "hdzog.com",
    "hdzog.tube",
    "tubedupe.com",
    "vxxx.com",
    # Live-verified Wave 1-4 expansion & mirrors
    "camwhores.biz",
    "camwhores.film",
    "camwhores.lol",
    "camwhores.shop",
    "camwhores.video",
    "camwhores.ws",
    "camwhoresbay.org",
    "hellporno.net",
    "javtiful.com",
    "theclassicporn.com",
    "xozilla.xxx",
)

# Tier 4: Short-form clip, GIF-to-video, mainstream, open-video & social video hosts.
TIER4_SOCIAL_DOMAINS = (
    "redgifs.com",
    "reddit.com",
    "v.redd.it",
    "redd.it",
    "x.com",
    "twitter.com",
    "imgur.com",
    "streamable.com",
    "vimeo.com",
    "dailymotion.com",
    "rumble.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "twitch.tv",
    "kick.com",
    "bilibili.com",
    "ok.ru",
    "vk.com",
    "vk.ru",
    "vkvideo.ru",
    "coub.com",
    "giphy.com",
    "tenor.com",
    # Live-verified Wave 1-4 expansion (mainstream, social, open-video, broadcast & clips)
    "1news.co.nz",
    "24tv.ua",
    "365.rtvslo.si",
    "3cat.cat",
    "abc7news.com",
    "aeon.co",
    "aloula.sba.sa",
    "altcensored.com",
    "amc.com",
    "americastestkitchen.com",
    "antenna.gr",
    "aph.gov.au",
    "archive.org",
    "ardmediathek.de",
    "areena.yle.fi",
    "arhiiv.err.ee",
    "atresplayer.com",
    "balkans.aljazeera.net",
    "bbc.com",
    "bbc.co.uk",
    "beacon.tv",
    "bndestem.nl",
    "boosty.to",
    "boxcast.tv",
    "bpb.de",
    "breitbart.com",
    "bsky.app",
    "buffalobills.com",
    "bundesliga.com",
    "c.brightcove.com",
    "canalalpha.ch",
    "canalsurmas.es",
    "cbc.ca",
    "cda.pl",
    "cdnapisec.kaltura.com",
    "charlierose.com",
    "chilloutzone.net",
    "classics.nascar.com",
    "cnbc.com",
    "cnn.com",
    "commons.wikimedia.org",
    "content.jwplatform.com",
    "cookingchanneltv.com",
    "craftsy.com",
    "ctvnews.ca",
    "cultureunplugged.com",
    "curiositystream.com",
    "dailymail.co.uk",
    "dbtg.tv",
    "dctp.tv",
    "democracynow.org",
    "dumpert.nl",
    "dw.com",
    "dzen.ru",
    "egghead.io",
    "eltrecetv.com.ar",
    "ethnos.gr",
    "expressen.se",
    "facebook.com",
    "filmarchiv.at",
    "filmon.com",
    "formula1.com",
    "foxnews.com",
    "framatube.org",
    "francetvinfo.fr",
    "g1.globo.com",
    "gaia.com",
    "gamejolt.com",
    "gaskrank.tv",
    "gem.cbc.ca",
    "germanupa.de",
    "gettr.com",
    "globoplay.globo.com",
    "harpodeon.com",
    "hessenschau.de",
    "hitrecord.org",
    "iflix.com",
    "iframe.mediadelivery.net",
    "iltalehti.fi",
    "ina.fr",
    "infoq.com",
    "instagram.com",
    "internazionale.it",
    "jupiter.err.ee",
    "la7play.it",
    "lbry.tv",
    "lego.com",
    "leitv.it",
    "linkedin.com",
    "livestreamfails.com",
    "loco.com",
    "loom.com",
    "magellantv.com",
    "masters.com",
    "matchi.tv",
    "mbn.co.kr",
    "mdstrm.com",
    "medal.tv",
    "media.ccc.de",
    "media.cms.nova.cz",
    "media.joj.sk",
    "medici.tv",
    "megatv.com",
    "mgtv.com",
    "mojevideo.sk",
    "nowcanal.pt",
    "nrk.no",
    "odysee.com",
    "peertube.debian.social",
    "pinterest.com",
    "raiplay.it",
    "rtve.es",
    "rutube.ru",
    "shemaroome.com",
    "store.steampowered.com",
    "stream.new",
    "teachertube.com",
    "ted.com",
    "televizeseznam.cz",
    "tv.sohu.com",
    "videa.hu",
    "video.aktualne.cz",
    "video.arnes.si",
    "video.blender.org",
    "video.corriere.it",
    "video.fc2.com",
    "video.foxnews.com",
    "video.glomex.com",
    "video.golem.de",
    "video.lastampa.it",
    "video.rcs.it",
    "video.sky.it",
    "video.tv.adobe.com",
    "video.twentythree.net",
    "videolectures.net",
    "videopress.com",
    "vidlii.com",
    "vkplay.live",
    "weibo.com",
    "winsports.co",
    "wistia.com",
    "zdf.de",
    "zen.yandex.ru",
)

# Tier 5: Native public filehosts, creator archives, and audited video-host embeds.
TIER5_FILEHOST_DOMAINS = (
    *GOFILE_DOMAINS,
    *FILESTER_DOMAINS,
    *BUNKR_DOMAINS,
    *PIXELDRAIN_DOMAINS,
    *COOMER_DOMAINS,
    *KEMONO_DOMAINS,
    *MEDIAFIRE_DOMAINS,
    *SENDVID_DOMAINS,
    *TURBO_DOMAINS,
    *YOURUPLOAD_DOMAINS,
    *CYBERFILE_DOMAINS,
    *DROPBOX_DOMAINS,
    *CHIBISAFE_DOMAINS,
)

ALL_EXTRACTOR_DOMAINS = frozenset(
    {
        *TIER1_TUBE_DOMAINS,
        *TIER2_TUBE_DOMAINS,
        *TIER3_KVS_DOMAINS,
        *TIER4_SOCIAL_DOMAINS,
        *TIER5_FILEHOST_DOMAINS,
    }
)

# Mirror-host canonicalization table for cross-mirror deduplication.
_MIRROR_MAP: dict[str, str] = {
    "pornhub.org": "pornhub.com",
    "pornhub.net": "pornhub.com",
    "xvideos2.com": "xvideos.com",
    "xvideos3.com": "xvideos.com",
    "xvideos4.com": "xvideos.com",
    "xvideos5.com": "xvideos.com",
    "xvideos9.com": "xvideos.com",
    "xvideos.es": "xvideos.com",
    "xnxx2.com": "xnxx.com",
    "xnxx3.com": "xnxx.com",
    "xnxx.tv": "xnxx.com",
    "xhamster2.com": "xhamster.com",
    "xhamster3.com": "xhamster.com",
    "xhamster4.com": "xhamster.com",
    "xhamster5.com": "xhamster.com",
    "xhamster8.com": "xhamster.com",
    "xhamster12.com": "xhamster.com",
    "xhamster13.com": "xhamster.com",
    "xhamster17.com": "xhamster.com",
    "xhamster18.com": "xhamster.com",
    "xhamster19.com": "xhamster.com",
    "xhamster.desi": "xhamster.com",
    "xhamster1.desi": "xhamster.com",
    "xhamster2.desi": "xhamster.com",
    "xhamster3.desi": "xhamster.com",
    "xhamster4.desi": "xhamster.com",
    "xhamster19.desi": "xhamster.com",
    "xhamster42.desi": "xhamster.com",
    "xhms.pro": "xhamster.com",
    "xhvid.com": "xhamster.com",
    "spankbang.party": "spankbang.com",
    "camwhores.biz": "camwhores.tv",
    "camwhores.film": "camwhores.tv",
    "camwhores.lol": "camwhores.tv",
    "camwhores.shop": "camwhores.tv",
    "camwhores.video": "camwhores.tv",
    "camwhores.ws": "camwhores.tv",
    "camwhoresbay.org": "camwhores.tv",
    "thothub.is": "thothub.to",
    "thothub.lol": "thothub.to",
    "thothub.mx": "thothub.to",
    "thothub.org": "thothub.to",
    "thothub.ru": "thothub.to",
    "iceporn.club": "iceporn.com",
    "xmegadrive.tv": "xmegadrive.com",
    "xozilla.xxx": "xozilla.com",
    "hellporno.net": "hellporno.com",
    "txxx.tube": "txxx.com",
    "hdzog.tube": "hdzog.com",
    "hotmovs.tube": "hotmovs.com",
    "upornia.tube": "upornia.com",
    "vjav.tube": "vjav.com",
    "voyeurhit.tube": "voyeurhit.com",
    "filester.me": "filester.si",
    "pixeldrain.net": "pixeldrain.com",
    "coomer.su": "coomer.st",
    "coomer.party": "coomer.st",
    "kemono.su": "kemono.cr",
    "kemono.party": "kemono.cr",
    "twitter.com": "x.com",
    "vk.ru": "vk.com",
    "vkvideo.ru": "vk.com",
    "lbry.tv": "odysee.com",
    "zen.yandex.ru": "dzen.ru",
    "bbc.co.uk": "bbc.com",
    "gem.cbc.ca": "cbc.ca",
    "video.foxnews.com": "foxnews.com",
    **dict.fromkeys(BUNKR_DOMAINS, "bunkr.cr"),
}

_MIRROR_BASE_HOSTS = (
    "pornhub.com",
    "pornhubpremium.com",
    "redtube.com",
    "youporn.com",
    "tube8.com",
    "xvideos.com",
    "xnxx.com",
    "xhamster.com",
    "spankbang.com",
    "eporner.com",
)

_REGIONAL_SUBDOMAIN_RE = re.compile(
    r"^(?:www|m|mobile|ar|de|fr|es|it|pt|jp|rt|cn|pl|nl|cz|ru|tr|en|uk|br|mx)\.",
    re.IGNORECASE,
)

TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "si",
        "feature",
        "pp",
        "ref",
        "ref_src",
        "from",
        "share",
        "mkt_tok",
    }
)

DIRECT_VIDEO_EXTS = frozenset(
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
NON_VIDEO_EXTS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".bmp",
        ".svg",
        ".ico",
        ".zip",
        ".rar",
        ".7z",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".pdf",
        ".txt",
        ".json",
        ".xml",
        ".html",
        ".htm",
        ".css",
        ".js",
        ".mp3",
        ".m4a",
        ".aac",
        ".flac",
        ".wav",
        ".ogg",
    }
)
MANIFEST_EXTS = frozenset({".m3u8", ".mpd"})

# ---------------------------------------------------------------------------
# Collection detection regexes
# ---------------------------------------------------------------------------

_COLLECTION_PATH_RE = re.compile(
    r"(?:/playlist(?:/|$)|/playlists(?:/|$)|/channel/|/channels/|/c/|/user/|/users/"
    r"|/model/|/models/|/pornstar/|/pornstars/|/profile/|/profiles/|/creator/|/creators/"
    r"|/collection/|/collections/|/album/|/albums/|/gallery/|/galleries/"
    r"|/@[^/]+(?:/videos|/shorts|/streams|/playlists)?/?$|/videos/?$|/videos/upload/?$)",
    re.IGNORECASE,
)
_COLLECTION_QUERY_KEYS = frozenset({"list", "playlist", "playlist_id", "collection"})
_BUNKR_ALBUM_PATH_RE = re.compile(r"^/a/[A-Za-z0-9_-]+/?$")
_PIXELDRAIN_LIST_PATH_RE = re.compile(r"^/l/[A-Za-z0-9_-]+/?$")
_COOMER_KEMONO_USER_RE = re.compile(r"^/[A-Za-z0-9_-]+/user/[^/?#]+(?:/[^?#]*)?$")
_COOMER_KEMONO_POST_RE = re.compile(r"/post/[A-Za-z0-9_-]+", re.IGNORECASE)
_EROME_ALBUM_RE = re.compile(r"^/a/[A-Za-z0-9_-]+/?$")
_IMGUR_ALBUM_RE = re.compile(r"^/(?:a|gallery)/[A-Za-z0-9_-]+/?$")
_MOTHERLESS_COLLECTION_RE = re.compile(r"^/(?:g|gi|gv|m)/[^/?#]+/?$", re.IGNORECASE)
_THISVID_COLLECTION_RE = re.compile(r"^/members/\d+(?:/[^?#]*)?$", re.IGNORECASE)
_XNXX_SEARCH_RE = re.compile(r"^/search-video/", re.IGNORECASE)
_CHIBISAFE_ALBUM_RE = re.compile(r"^/a/[A-Za-z0-9_-]+/?$")
_PORNHUB_ALT_VIDEO_RE = re.compile(r"^/(?:embed|shorties)/([A-Za-z0-9]{4,40})/?$", re.IGNORECASE)
_YOUTU_BE_RE = re.compile(r"^/([A-Za-z0-9_-]{6,20})/?$")
_PORNHUB_VK_RE = re.compile(r"^[A-Za-z0-9]{4,40}$")
_PMVHAVEN_VIDEO_RE = re.compile(
    r"^/(?:video/(?:[^/?#]*_)?|videos/)(?P<id>[0-9a-fA-F]{24})/?$",
    re.IGNORECASE,
)
_PMVHAVEN_COLLECTION_RE = re.compile(
    r"^/(?:playlists?|profiles?|users?)/[^/?#]+/?$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Host policy definitions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HostPolicy:
    """Data-driven transfer and header policy for a destination host."""

    tier: str
    range_connections: int = 4
    concurrent_fragments: int = 6
    referer: str | None = None
    origin: str | None = None
    throttle_backoff_s: float = 1.5
    stall_timeout_s: float = 50.0


_BUNKR_CDN_SUFFIXES = (".cdn.cr", ".scdn.st", ".bunkr.ru", ".bunkr.ac", ".bunkrr.su")

# Live-verified hosts requiring canonical Referer + Origin to avoid trailer truncation or HTTP 403.
_REQUIRED_REFERER_POLICIES: tuple[tuple[str, str, str], ...] = (
    ("alphaporno.com", "tier2_tube", "https://www.alphaporno.com"),
    ("hellmoms.com", "tier2_tube", "https://hellmoms.com"),
    ("hellporno.net", "tier3_kvs", "https://hellporno.net"),
    ("porn00.tv", "tier2_tube", "https://porn00.tv"),
    ("charlierose.com", "tier4_social", "https://charlierose.com"),
    ("iframe.mediadelivery.net", "tier4_social", "https://iframe.mediadelivery.net"),
    ("weibo.com", "tier4_social", "https://weibo.com"),
)


def _strip_host(raw_host: str) -> str:
    return (raw_host or "").strip().lower().rstrip(".")


def host_matches(host: str, domains: tuple[str, ...] | frozenset[str]) -> bool:
    """Return True iff `host` exactly matches or is a subdomain of an entry in `domains`."""
    h = _strip_host(host)
    if not h:
        return False
    for d in domains:
        if h == d or h.endswith("." + d):
            return True
    return False


def strip_common_subdomains(host: str) -> str:
    h = _strip_host(host)
    for _ in range(2):
        m = _REGIONAL_SUBDOMAIN_RE.match(h)
        if not m:
            break
        rest = h[m.end() :]
        if "." in rest:
            h = rest
        else:
            break
    return h


def canonicalize_mirror_host(raw_host: str) -> str:
    """Map regional, mobile, and mirror hostnames to a single canonical dedup host."""
    h = _strip_host(raw_host)
    if not h:
        return ""
    for prefix in ("www.", "m.", "mobile."):
        if h.startswith(prefix) and len(h) > len(prefix) + 3:
            h = h[len(prefix) :]
            break
    if h in _MIRROR_MAP:
        return _MIRROR_MAP[h]
    stripped = strip_common_subdomains(h)
    if stripped in _MIRROR_MAP:
        return _MIRROR_MAP[stripped]
    for base in _MIRROR_BASE_HOSTS:
        if h == base or h.endswith("." + base):
            return _MIRROR_MAP.get(base, base)
    for bunkr in BUNKR_DOMAINS:
        if h == bunkr or h.endswith("." + bunkr):
            return "bunkr.cr"
    if stripped in ALL_EXTRACTOR_DOMAINS:
        return stripped
    return h


def normalize_url_scheme(raw_url: str) -> str:
    """Lowercase only the HTTP(S) scheme prefix while preserving path/query casing."""
    text = str(raw_url or "").strip()
    if "://" not in text:
        return text
    scheme, rest = text.split("://", 1)
    low_scheme = scheme.lower()
    if low_scheme in ("http", "https"):
        return f"{low_scheme}://{rest}"
    return text


def normalize_media_url(raw_url: str) -> str:
    """Normalize HTTP(S) URL deterministically for comparison and queue metadata."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if not scheme or not host:
        return text
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{port}" if (port and port != default_port) else host_fmt
    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    query = urlencode(sorted(filtered_q), doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def canonicalize_dedup_url(raw_url: str) -> tuple[str, str, str]:
    """Return `(canonical_host, canonical_path, sorted_query)` with mirrors and embeds unified."""
    norm = normalize_media_url(raw_url)
    if not norm:
        return "", "", ""
    parsed = urlsplit(norm)
    host = canonicalize_mirror_host(parsed.hostname or "")
    path = parsed.path or "/"
    q_pairs = parse_qsl(parsed.query, keep_blank_values=False)

    if host in ("pornhub.com", "pornhubpremium.com"):
        m_alt = _PORNHUB_ALT_VIDEO_RE.match(path)
        if m_alt:
            vk = m_alt.group(1)
            return host, "/view_video.php", f"viewkey={vk}"
        if path.lower() == "/view_video.php":
            for k, v in q_pairs:
                if k.lower() == "viewkey" and _PORNHUB_VK_RE.match(v.strip()):
                    return host, "/view_video.php", f"viewkey={v.strip()}"

    if host == "youtu.be":
        m_yt = _YOUTU_BE_RE.match(path)
        if m_yt:
            return "youtube.com", "/watch", f"v={m_yt.group(1)}"

    if host_matches(host, PMVHAVEN_DOMAINS):
        m_pmv = _PMVHAVEN_VIDEO_RE.match(path)
        if m_pmv:
            return "pmvhaven.com", f"/videos/{m_pmv.group('id').lower()}", ""

    query = urlencode(sorted(q_pairs), doseq=True)
    return host, path, query


def dedup_url_key(raw_url: str) -> str:
    """Stable dedup key unifying http/https, www/m/regional subdomains, mirrors, and embeds."""
    host, path, query = canonicalize_dedup_url(raw_url)
    if not host:
        return ""
    canonical = f"{host}{path}?{query}" if query else f"{host}{path}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]
    return f"yturl:{digest}"


_EXTRACTOR_ALIAS_MAP = {
    "pornhub:profile": "pornhub",
    "pornhub_profile": "pornhub",
    "pornhubpagedvideolist": "pornhub",
    "pornhubplaylist": "pornhub",
    "pornhubuser": "pornhub",
    "pornhubuservideosupload": "pornhub",
    "xvideosquickies": "xvideos",
    "xhamsterembed": "xhamster",
    "xhamsteruser": "xhamster",
    "bunkralbum": "bunkr",
    "bunkr:album": "bunkr",
    "bunkr_album": "bunkr",
    "coomer:post": "coomer",
    "coomer_post": "coomer",
    "coomer:profile": "coomer",
    "coomer_profile": "coomer",
    "kemono:post": "kemono",
    "kemono_post": "kemono",
    "kemono:profile": "kemono",
    "kemono_profile": "kemono",
    "pixeldrain:list": "pixeldrain",
    "pixeldrain_list": "pixeldrain",
    "pmvhaven:profile": "pmvhaven",
    "pmvhaven_profile": "pmvhaven",
    "pmvhaven:playlist": "pmvhaven",
    "pmvhaven_playlist": "pmvhaven",
    "pmvhaven:collection": "pmvhaven",
    "pmvhavencollection": "pmvhaven",
}


def canonical_extractor_name(extractor: str) -> str:
    ext = re.sub(r"[^a-z0-9:._-]+", "_", str(extractor or "").strip().lower()).strip("_")
    base = ext.split(":", 1)[0]
    return _EXTRACTOR_ALIAS_MAP.get(ext, _EXTRACTOR_ALIAS_MAP.get(base, ext))


def looks_like_collection_url(raw_url: str) -> bool:
    """Stdlib heuristic detection for playlist/channel/profile/model/album listing URLs."""
    text = str(raw_url or "").strip()
    if not text:
        return False
    parsed = urlsplit(text)
    qkeys = {k.lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=False)}
    if qkeys & _COLLECTION_QUERY_KEYS:
        return True
    if is_manifest_url(text) or is_direct_video_url(text):
        return False
    path = parsed.path or ""
    host = strip_common_subdomains(parsed.hostname or "")

    if host_matches(host, PMVHAVEN_DOMAINS):
        if _PMVHAVEN_VIDEO_RE.match(path):
            return False
        if _PMVHAVEN_COLLECTION_RE.match(path):
            return True

    # Expand Coomer/Kemono multi-attachment posts unless a specific ?att=<idx> is selected.
    if host_matches(host, COOMER_DOMAINS) or host_matches(host, KEMONO_DOMAINS):
        if _COOMER_KEMONO_POST_RE.search(path):
            has_att_selector = any(
                k.lower() == "att" and v.strip().isdigit()
                for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            )
            return not has_att_selector
        if _COOMER_KEMONO_USER_RE.match(path):
            return True

    if _COLLECTION_PATH_RE.search(path):
        return True

    if host_matches(host, BUNKR_DOMAINS) and _BUNKR_ALBUM_PATH_RE.match(path):
        return True
    if host_matches(host, PIXELDRAIN_DOMAINS) and _PIXELDRAIN_LIST_PATH_RE.match(path):
        return True
    if host_matches(host, ("erome.com",)) and _EROME_ALBUM_RE.match(path):
        return True
    if host_matches(host, ("imgur.com",)) and _IMGUR_ALBUM_RE.match(path):
        return True
    if host_matches(host, ("motherless.com",)) and _MOTHERLESS_COLLECTION_RE.match(path):
        return True
    if host_matches(host, ("thisvid.com",)) and _THISVID_COLLECTION_RE.match(path):
        return True
    if host_matches(host, ("xnxx.com", "xnxx2.com", "xnxx3.com", "xnxx.tv")) and _XNXX_SEARCH_RE.match(path):
        return True
    if host_matches(host, CHIBISAFE_DOMAINS) and _CHIBISAFE_ALBUM_RE.match(path):
        return True

    return False


def is_direct_video_url(raw_url: str) -> bool:
    """Return True if the URL path ends in a recognized direct video file extension."""
    path = (urlsplit(str(raw_url or "").strip()).path or "").lower()
    if "." not in path:
        return False
    ext = "." + path.rsplit(".", 1)[-1]
    return ext in DIRECT_VIDEO_EXTS


def is_manifest_url(raw_url: str) -> bool:
    """Return True if the URL path ends in an HLS (.m3u8) or DASH (.mpd) manifest extension."""
    path = (urlsplit(str(raw_url or "").strip()).path or "").lower()
    if "." not in path:
        return False
    ext = "." + path.rsplit(".", 1)[-1]
    return ext in MANIFEST_EXTS


def is_known_extractor_url(raw_url: str) -> bool:
    """Return True when the URL belongs to any Tier 1-5 registry host (excluding direct Catbox blobs)."""
    parsed = urlsplit(str(raw_url or "").strip())
    host = _strip_host(parsed.hostname or "")
    if not host:
        return False
    if host_matches(host, CATBOX_DIRECT_DOMAINS) and is_direct_video_url(raw_url):
        return False
    return host_matches(host, ALL_EXTRACTOR_DOMAINS) or looks_like_collection_url(raw_url)


def classify_host_tier(raw_url: str) -> str:
    host = _strip_host(urlsplit(str(raw_url or "").strip()).hostname or "")
    if not host:
        return "unknown"
    if host_matches(host, CATBOX_DIRECT_DOMAINS):
        return "direct_filehost"
    if host_matches(host, TIER5_FILEHOST_DOMAINS):
        return "tier5_filehost"
    if host_matches(host, TIER1_TUBE_DOMAINS):
        return "tier1_tube"
    if host_matches(host, TIER3_KVS_DOMAINS):
        return "tier3_kvs"
    if host_matches(host, TIER4_SOCIAL_DOMAINS):
        return "tier4_social"
    if host_matches(host, TIER2_TUBE_DOMAINS):
        return "tier2_tube"
    return "unknown"


def get_host_policy(raw_url: str) -> HostPolicy:
    """Return adaptive concurrency, stall watchdog, and header policy for `raw_url`."""
    parsed = urlsplit(str(raw_url or "").strip())
    host = _strip_host(parsed.hostname or "")
    scheme = (parsed.scheme or "https").lower()
    base_origin = f"{scheme}://{parsed.netloc}" if parsed.netloc else None

    # Bunkr & CDN mirrors throttle hard at >2 parallel ranged streams.
    if (
        host_matches(host, BUNKR_DOMAINS)
        or any(host.endswith(sfx) for sfx in _BUNKR_CDN_SUFFIXES)
        or host.startswith("dl.bunkr")
        or "cdn.cr" in host
    ):
        return HostPolicy(
            tier="tier5_bunkr",
            range_connections=2,
            concurrent_fragments=3,
            referer="https://bunkr.cr/",
            origin="https://bunkr.cr",
            throttle_backoff_s=2.0,
            stall_timeout_s=50.0,
        )
    if host_matches(host, GOFILE_DOMAINS):
        return HostPolicy(
            tier="tier5_gofile",
            range_connections=4,
            concurrent_fragments=4,
            referer="https://gofile.io/",
            origin="https://gofile.io",
        )
    if host_matches(host, FILESTER_DOMAINS):
        return HostPolicy(
            tier="tier5_filester",
            range_connections=4,
            concurrent_fragments=4,
            referer=f"https://{host}/" if host in FILESTER_DOMAINS else "https://filester.si/",
            origin=f"https://{host}" if host in FILESTER_DOMAINS else "https://filester.si",
        )
    if host_matches(host, PIXELDRAIN_DOMAINS):
        return HostPolicy(
            tier="tier5_pixeldrain",
            range_connections=4,
            concurrent_fragments=4,
            referer="https://pixeldrain.com/",
            origin="https://pixeldrain.com",
        )
    if host_matches(host, COOMER_DOMAINS):
        return HostPolicy(
            tier="tier5_coomer",
            range_connections=4,
            concurrent_fragments=4,
            referer="https://coomer.st/",
            origin="https://coomer.st",
        )
    if host_matches(host, KEMONO_DOMAINS):
        return HostPolicy(
            tier="tier5_kemono",
            range_connections=4,
            concurrent_fragments=4,
            referer="https://kemono.cr/",
            origin="https://kemono.cr",
        )
    if host_matches(host, CATBOX_DIRECT_DOMAINS):
        return HostPolicy(tier="direct_catbox", range_connections=4, concurrent_fragments=4)
    if host_matches(host, PMVHAVEN_DOMAINS):
        return HostPolicy(
            tier="tier2_pmvhaven",
            range_connections=4,
            concurrent_fragments=6,
            referer="https://pmvhaven.com/",
            origin="https://pmvhaven.com",
            stall_timeout_s=50.0,
        )
    if host_matches(host, ("erome.com",)):
        # Erome video CDNs return 403 when Referer is missing or apex https://erome.com/.
        # Sustained live benchmarks show flat ~0.58 MB/s cap across rc=1..8; rc=1 cuts TTFB & RSS.
        return HostPolicy(
            tier="tier2_tube",
            range_connections=1,
            concurrent_fragments=4,
            referer="https://www.erome.com/",
            origin="https://www.erome.com",
        )
    if host_matches(host, ("archive.org",)):
        # Live benchmark: single stream (11.18 MB/s) beats rc=4 (7.78 MB/s) and rc=6 (3.96 MB/s).
        return HostPolicy(
            tier="direct_archive",
            range_connections=1,
            concurrent_fragments=2,
            referer="https://archive.org/",
            origin="https://archive.org",
        )
    if host_matches(host, ("xbabe.com",)):
        # XBabe serves a short ~3 MB trailer instead of the full video when Referer is omitted.
        # Sustained 12s benchmark: rc=8 lifts 1.90 -> 3.59 MB/s (1.89x), 0 429s, +2.6 MiB RSS.
        return HostPolicy(
            tier="tier2_tube",
            range_connections=8,
            concurrent_fragments=6,
            referer="https://xbabe.com/",
            origin="https://xbabe.com",
        )
    if host_matches(host, ("fullporn.to",)):
        # Sustained 12s benchmark: rc=8 lifts 2.02 -> 3.97 MB/s (1.97x), 0 429s, +2.5 MiB RSS.
        return HostPolicy(
            tier="tier2_tube",
            range_connections=8,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else "https://www.fullporn.to/",
            origin=base_origin or "https://www.fullporn.to",
        )
    if host_matches(host, ("tubedupe.com",)):
        # Sustained 12s benchmark: rc=8 lifts 1.80 -> 3.60 MB/s (2.00x), 0 429s, +2.5 MiB RSS.
        return HostPolicy(
            tier="tier3_kvs",
            range_connections=8,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else "https://tubedupe.com/",
            origin=base_origin or "https://tubedupe.com",
        )
    if host_matches(host, ("josporn.net",)):
        # Sustained 50 MiB benchmark: rc=6 lifts 5.98 -> 7.19 MB/s (1.20x), 0 429s; rc=8 regressed TTFB.
        return HostPolicy(
            tier="tier3_kvs",
            range_connections=6,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else "https://josporn.net/",
            origin=base_origin or "https://josporn.net",
        )
    # Live-verified hosts that serve short trailers or HTTP 403 when Referer/Origin is omitted:
    # alphaporno.com (3.8 MB vs 21.2 MB), hellmoms.com (2.9 MB vs 110.6 MB),
    # hellporno.net (3.4 MB vs 59.1 MB), porn00.tv / charlierose.com / weibo.com (HTTP 403),
    # iframe.mediadelivery.net (BunnyCDN stream embed requires Referer).
    for req_domain, req_tier, req_origin in _REQUIRED_REFERER_POLICIES:
        if host_matches(host, (req_domain,)):
            return HostPolicy(
                tier=req_tier,
                range_connections=4,
                concurrent_fragments=6,
                referer=f"{req_origin}/",
                origin=req_origin,
            )
    if host_matches(host, TIER3_KVS_DOMAINS):
        return HostPolicy(
            tier="tier3_kvs",
            range_connections=4,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin else None,
            origin=base_origin,
        )
    tier = classify_host_tier(raw_url)
    if tier in ("tier1_tube", "tier2_tube", "tier4_social"):
        return HostPolicy(
            tier=tier,
            range_connections=4,
            concurrent_fragments=6,
            referer=f"{base_origin}/" if base_origin and tier == "tier2_tube" else None,
        )
    return HostPolicy(tier=tier, range_connections=4, concurrent_fragments=6)


# ---------------------------------------------------------------------------
# Magic-byte media / HTML challenge sniffers
# ---------------------------------------------------------------------------

_HTML_SIGNATURES = (
    b"<!doctype html",
    b"<html",
    b"<head",
    b"<?xml",
    b"<script",
    b"just a moment",
    b"cf-browser-verification",
    b"attention required",
    b"enable javascript",
)


def looks_like_html_or_error_page(head: bytes) -> bool:
    """Return True if leading response bytes look like HTML, XML, or a JSON error envelope."""
    if not head:
        return False
    stripped = head.lstrip()[:512].lower()
    if any(stripped.startswith(sig) for sig in _HTML_SIGNATURES):
        return True
    if b"<!doctype html" in stripped or b"<html" in stripped[:128]:
        return True
    if stripped.startswith(b"{") and any(
        tok in stripped for tok in (b'"error"', b'"status":"error', b'"status": "error', b'"message"')
    ):
        return True
    return False


def looks_like_media_magic(head: bytes) -> bool:
    """Return True if leading bytes match common public video container signatures."""
    if len(head) < 12:
        return False
    if head[4:8] == b"ftyp":
        return True  # MP4 / M4V / MOV / 3GP
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return True  # Matroska / WebM (EBML)
    if head[:3] == b"FLV" and head[3] == 0x01:
        return True  # FLV
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return True  # AVI
    if head[:4] == b"OggS":
        return True  # Ogg/Ogv
    if head[:4] == b"\x00\x00\x01\xba":
        return True  # MPEG-PS
    if head[:8] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11":
        return True  # ASF / WMV
    # MPEG-TS sync byte 0x47 at 0 and 188 (or 192 for M2TS)
    if head[0] == 0x47 and len(head) >= 377 and head[188] == 0x47 and head[376] == 0x47:
        return True
    if len(head) >= 197 and head[4] == 0x47 and head[196] == 0x47:
        return True
    return False


def looks_like_image_magic(head: bytes) -> bool:
    """Return True if leading bytes match common image formats (JPEG, PNG, GIF, WebP, BMP, SVG)."""
    if not head:
        return False
    if head[:3] == b"\xff\xd8\xff":
        return True  # JPEG
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return True  # PNG
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return True  # GIF
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True  # WebP
    if head[:2] == b"BM":
        return True  # BMP
    stripped = head.lstrip()[:512].lower()
    return stripped.startswith(b"<svg") or (stripped.startswith(b"<?xml") and b"<svg" in stripped)


# ---------------------------------------------------------------------------
# Actionable error classification
# ---------------------------------------------------------------------------


def classify_media_error(message: str = "", detail: str = "", code: str = "") -> dict[str, str]:
    """Map raw extractor/HTTP errors to clean actionable categories for Dashboard & Telegram."""
    low = f"{code} {message} {detail}".lower()

    if code == "auth" or "ssrf" in low or "destination blocked" in low or "private, loopback" in low:
        return {
            "category": "ssrf_blocked",
            "summary": "Blocked by SSRF safety guard (private or invalid destination).",
        }
    if code == "disk" or "disk space" in low or "disk headroom" in low or "no space left" in low:
        return {
            "category": "disk_space",
            "summary": "Insufficient disk space available for this download.",
        }
    if code == "live" or "live stream" in low:
        return {
            "category": "live_stream",
            "summary": "Live streams are not supported.",
        }
    if code == "height" or "intake limits" in low or "height cap" in low:
        return {
            "category": "height_cap",
            "summary": "Video resolution exceeds the requested quality cap.",
        }
    if any(k in low for k in ("geo", "not available in your country", "region", "country block", "blocked in your")):
        return {
            "category": "geo_blocked",
            "summary": "Geo-blocked — this video is unavailable from the server's region.",
        }
    if any(k in low for k in ("just a moment", "cf-mitigated", "cloudflare", "js challenge", "turnstile", "captcha", "ddos-guard", "cdn-challenge", "bunnyshield", "shield-challenge", "establishing a secure connection")):
        return {
            "category": "js_wall",
            "summary": "Protected by a JavaScript/anti-bot challenge (public non-JS links only).",
        }
    if any(k in low for k in ("sign in", "login", "log in", "cookies", "cookie required", "private video", "password-protected", "account required", "members only", "age-restricted", "confirm your age")):
        return {
            "category": "cookie_required",
            "summary": "Cookie, login, or password required — only public non-paywalled videos are supported.",
        }
    if any(k in low for k in ("429", "too many requests", "rate limit", "quota", "bandwidth limit", "503", "service unavailable")):
        return {
            "category": "rate_limited",
            "summary": "Rate-limited or quota exceeded by host — retry shortly.",
        }
    if any(k in low for k in ("404", "not found", "expired", "410", "removed", "deleted", "gone", "does not exist")):
        return {
            "category": "expired_or_404",
            "summary": "Link expired, deleted, or not found (404/410).",
        }
    if re.search(r"\b403\b", low) or "forbidden" in low:
        return {
            "category": "forbidden",
            "summary": "Access forbidden (HTTP 403) — blocked by host anti-bot or datacenter IP policy.",
        }
    if "no video formats found" in low or "no formats found" in low:
        return {
            "category": "extractor_no_formats",
            "summary": "No playable video formats were found on this page (removed media or site layout change).",
        }
    if any(k in low for k in ("not a video", "does not contain a video", "html", "challenge page", "no video files found", "no playable", "non-video")):
        return {
            "category": "non_video",
            "summary": "URL did not return a playable public video file.",
        }
    if any(k in low for k in ("stalled", "timed out", "timeout")):
        return {
            "category": "timeout",
            "summary": "Download timed out or connection stalled.",
        }
    if code == "unsupported" or "unsupported url" in low:
        return {
            "category": "unsupported",
            "summary": "Unsupported URL or no playable extractor matched.",
        }
    clean_fallback = " ".join(str(message or detail or "Media fetch failed").split())[:220]
    return {"category": "failed", "summary": clean_fallback}
