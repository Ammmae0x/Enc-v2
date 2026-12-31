"""Pure-stdlib smart, safe video naming, sanitization, provisional derivation, and hydration.

Zero external or `bot` imports so web intake, Telegram handlers, downloaders, and the
isolated `python3 -I` worker (`ytdlp_worker.py`) can share one deterministic naming contract.
"""

from __future__ import annotations

import hashlib
import html
import ntpath
import posixpath
import re
import unicodedata
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

MAX_STEM_BYTES = 150

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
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

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_HTML_ENTITY_RE = re.compile(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")
_CONTROL_BIDI_ZW_RE = re.compile(
    r"[\x00-\x1f\x7f\u061c\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]"
)
_FS_UNSAFE_RE = re.compile(r'[<>:"/\\|?*]+')
_WS_RE = re.compile(r"\s+")
_WORD_START_RE = re.compile(r"(?:^|[\s(\[])([a-z])")

_PURE_DIGITS_RE = re.compile(r"^\d+$")
_PURE_HEX_RE = re.compile(r"^[0-9a-fA-F]{6,}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SYNTHETIC_PLACEHOLDER_RE = re.compile(
    r"^(?:video|direct)_[0-9a-fA-F]{4,}(?:_[0-9a-fA-F]+)?$",
    re.IGNORECASE,
)
_RES_TOKEN_RE = re.compile(r"^(?:\d{3,4}p|[248]k|uhd|fhd|hd|sd|lq|hq)$", re.IGNORECASE)
_PMVHAVEN_SLUG_ID_RE = re.compile(r"^(.+?)_[0-9a-fA-F]{24}$")
_XVIDEOS_ID_SEG_RE = re.compile(r"^video[.-]([A-Za-z0-9]+)$", re.IGNORECASE)
_VK_VIDEO_PATH_RE = re.compile(r"^/video-?(\d+_\d+)/?$", re.IGNORECASE)
_ID_ROUTE_SEGMENTS: frozenset[str] = frozenset(
    {"a", "f", "v", "d", "u", "l", "watch", "embed", "shorties", "shorts", "status", "post", "videos"}
)

_MEANINGLESS_SEGMENTS: frozenset[str] = frozenset(
    {
        "a",
        "amp",
        "clip",
        "clips",
        "contents",
        "d",
        "data",
        "download",
        "downloads",
        "embed",
        "en",
        "de",
        "es",
        "fr",
        "it",
        "pt",
        "ru",
        "jp",
        "f",
        "file",
        "file_premium",
        "free",
        "gallery",
        "get_file",
        "get_video",
        "hd",
        "hls",
        "home",
        "index",
        "l",
        "m",
        "master",
        "media",
        "movie",
        "movies",
        "page",
        "play",
        "player",
        "playlist",
        "playlists",
        "porn",
        "post",
        "posts",
        "sex-video-online",
        "shorties",
        "shorts",
        "show",
        "status",
        "stream",
        "u",
        "v",
        "video",
        "videos",
        "videos_screenshots",
        "view",
        "view_video",
        "view_video.php",
        "vod",
        "watch",
    }
)

_GARBAGE_TITLES: frozenset[str] = frozenset(
    {
        "403",
        "404",
        "410",
        "500",
        "502",
        "503",
        "access denied",
        "attention required",
        "bunnyshield",
        "challenge",
        "clip",
        "cloudflare",
        "default",
        "download",
        "embed",
        "enable javascript",
        "error",
        "establishing a secure connection",
        "file",
        "forbidden",
        "get_file",
        "home",
        "index",
        "just a moment",
        "loading",
        "master",
        "media",
        "movie",
        "none",
        "not found",
        "null",
        "page",
        "play",
        "player",
        "please wait",
        "playlist",
        "redirect",
        "stream",
        "unknown",
        "untitled",
        "untitled video",
        "v",
        "video",
        "video player",
        "videos",
        "watch",
    }
)

# Trailing site-branding suffixes stripped cleanly only when separated by `-`, `|`, `–`, or `—`.
_SITE_BRANDING_SUFFIX_RE = re.compile(
    r"\s+(?:[-–—|])\s*(?:"
    r"pornhub(?:\.com|\.org|\.net)?|"
    r"xvideos(?:\d+)?(?:\.com|\.es)?|"
    r"xnxx(?:\d+)?(?:\.com|\.tv)?|"
    r"xhamster(?:\d+)?(?:\.com|\.desi)?|"
    r"spankbang(?:\.com|\.party)?|"
    r"eporner(?:\.com)?|"
    r"redtube(?:\.com)?|"
    r"youporn(?:\.com)?|"
    r"tube8(?:\.com)?|"
    r"hqporner(?:\.com)?|"
    r"motherless(?:\.com)?|"
    r"porntrex(?:\.com)?|"
    r"erome(?:\.com)?|"
    r"pmvhaven(?:\.com)?|"
    r"rexporn(?:\.pro)?|"
    r"fullporn(?:\.to)?(?:\s*\([^)]{1,40}fullporn[^)]{0,40}\))?|"
    r"youjizz(?:\.com)?|"
    r"xbabe(?:\.com)?(?:\s+video)?|"
    r"noodlemagazine(?:\.com)?|"
    r"josporn(?:\.net)?|"
    r"tubedupe(?:\.com)?|"
    r"camstreams(?:\.tv)?|"
    r"hdzog(?:\.com|\.tube)?|"
    r"vxxx(?:\.com)?|"
    r"pervertium(?:\.com)?|"
    r"squirting\.world|"
    r"3movs(?:\.com)?|"
    r"alpha\s*porno(?:\.com)?|"
    r"bravoporn(?:\.com)?|"
    r"camwhores(?:bay)?(?:\.(?:tv|biz|film|lol|shop|video|ws|org))?|"
    r"cumlouder(?:\.com)?|"
    r"hdsex(?:\.org)?|"
    r"homemoviestube(?:\.com)?|"
    r"iceporn(?:\.(?:com|club))?|"
    r"peekvids(?:\.com)?|"
    r"porn00(?:\.(?:org|tv))?|"
    r"pornwhite(?:\.com)?|"
    r"sex\.com|"
    r"shameless(?:\.com)?|"
    r"thothub(?:\.(?:to|is|lol|mx|org|ru|vip))?\.?|"
    r"ultra\s+hd\s+porn\s+at\s+anysex(?:\.com)?|"
    r"anysex(?:\.com)?|"
    r"ebony\s*8(?:\.com)?|"
    r"fetish\s*shrine(?:\.com)?|"
    r"infoq(?:\.com)?|"
    r"littv(?:\.com)?|"
    r"porngem(?:\.com)?|"
    r"xshemale(?:\.tv)?|"
    r"vikiporn(?:\.com)?|"
    r"vporno(?:\.tv)?|"
    r"youtube|"
    r"facebook(?:\.com)?|"
    r"instagram(?:\.com)?|"
    r"instagr\.am|"
    r"threads(?:\.(?:net|com))?|"
    r"pinterest(?:\.com)?|"
    r"twitter(?:\.com)?|"
    r"bluesky|bsky(?:\.app)?|"
    r"snapchat(?:\.com)?|"
    r"9gag(?:\.com)?|"
    r"streamable(?:\.com)?|"
    r"imgur(?:\.com)?|"
    r"tumblr(?:\.com)?|"
    r"flickr(?:\.com)?|"
    r"niconico(?:\s+video)?|"
    r"ok\.ru|"
    r"kick(?:\.com)?|"
    r"vk(?:\.com|\.ru|video\.ru)?|"
    r"reddit|"
    r"dailymotion|"
    r"vimeo|"
    r"rumble|"
    r"tiktok|"
    r"twitch|"
    r"bilibili(?:\.(?:com|tv))?|"
    r"daftsex(?:\.app)?|"
    r"fullxcinema(?:\.com)?|"
    r"gaytube(?:\.com)?|"
    r"megatube(?:\.xxx)?|"
    r"nuvid(?:\.(?:com|tv|org))?|"
    r"pornlib(?:\.com)?|"
    r"proporn(?:\.com)?|"
    r"shemale6(?:\.com)?|"
    r"shemalestube(?:\.com)?|"
    r"trannytube(?:\.(?:tv|net))?|"
    r"zbporn(?:\.(?:com|tv))?|"
    r"derpibooru(?:\.org)?|"
    r"bunkr(?:\.[a-z0-9]+)?|"
    r"gofile(?:\.io)?|"
    r"filester(?:\.(?:si|me))?|"
    r"pixeldrain(?:\.(?:com|net))?|"
    r"mediafire(?:\.com)?|"
    r"dropbox(?:\.com)?|"
    r"sendvid(?:\.com)?|"
    r"turbo\.cr|"
    r"free\s+hd\s+porn|"
    r"free\s+gay\s+porn(?:\s+video)?|"
    r"free\s+stock\s+video\s+footage|"
    r"coverr(?:\.co)?|"
    r"ifunny(?:\.co)?|"
    r"manporn(?:\.xxx)?|"
    r"mygaytube(?:\.com)?|"
    r"rule\s*34\s*(?:world|xyz)|"
    r"xxxvogue(?:\.net)?|"
    r"bogmedia(?:\.org)?|"
    r"metro\.cz|"
    r"open\s+beelden|"
    r"pervclips(?:\.com)?|"
    r"shooshtime(?:\.com)?|"
    r"youix(?:\.com)?|"
    r"heavy\s*fetish(?:\.com)?|"
    r"porndroids(?:\.com)?|"
    r"rule\s*34(?:\s+tube|\.tube)|"
    r"gayporn(?:\.name)?|"
    r"pornhd(?:\.cc)?|"
    r"tabooporn(?:\.xxx)?|"
    r"vrsmash(?:\.com)?|"
    r"fapguru(?:\.com)?|"
    r"mylust(?:\.com)?|"
    r"pornoflix(?:\.com)?|"
    r"pornorama(?:\.com)?|"
    r"porntry(?:\.com)?|"
    r"taboodude(?:\.com)?|"
    r"youramateurporn(?:\.com)?|"
    r"efukt(?:\.com)?|"
    r"cam4(?:\.com)?|"
    r"picarto(?:\.tv)?|"
    r"soop(?:\s*live)?(?:\.(?:com|co\.kr))?|"
    r"chzzk|"
    r"mastodon(?:\.(?:social|cloud|de|top))?|"
    r"ok\.(?:xxx|porn)|"
    r"letsporn(?:\.com)?|"
    r"xgroovy(?:\.com)?|"
    r"yesporn\.vip|"
    r"theyarehuge(?:\.com)?|"
    r"yourlesbians(?:\.com)?|"
    r"youramateurtube(?:\.com)?|"
    r"tubewolf(?:\.com)?|"
    r"sleazyneasy(?:\.com)?|"
    r"katestube(?:\.com)?|"
    r"ah-me(?:\.com)?|"
    r"hdtube\.porn|"
    r"hello\.porn|"
    r"homo\.xxx|"
    r"just\.xxx|"
    r"rat\.xxx|"
    r"fpo\.xxx|"
    r"tgirls\.xxx|"
    r"perfectgirls(?:\.xxx)?|"
    r"porndrake(?:\.com)?|"
    r"pornmike(?:\.com)?|"
    r"pornbeaver(?:\.com)?|"
    r"pornohammer(?:\.com)?|"
    r"pornwereld(?:\.com)?|"
    r"pornogemist(?:\.nl)?|"
    r"porncharlie(?:\.com)?|"
    r"pornid(?:\.(?:xxx|tv))?|"
    r"sexvid(?:\.(?:xxx|pro|ws))?|"
    r"hentai-moon(?:\.com)?|"
    r"hentai0day(?:\.com)?|"
    r"hentaied(?:\.com)?|"
    r"oppai\.stream|"
    r"onlyrule34(?:\.com)?|"
    r"ruleporn(?:\.com)?|"
    r"zzcartoon(?:\.com)?|"
    r"zzgays(?:\.com)?|"
    r"gayporno\.fm|"
    r"gaymenring(?:\.com)?|"
    r"erothots(?:\.(?:co|is))?|"
    r"xxbrits(?:\.(?:com|tv))?|"
    r"draftsex\.porn|"
    r"vrpornseek(?:\.com)?|"
    r"xtoks(?:\.com)?|"
    r"xcum(?:\.com)?|"
    r"xlilith(?:\.com)?|"
    r"zeenite(?:\.com)?|"
    r"desiporn\.one|"
    r"outdoorporn\.one|"
    r"fapbraze(?:\.com)?|"
    r"fapdig(?:\.com)?|"
    r"erogarga(?:\.com)?|"
    r"dirtydirtyangels(?:\.com)?|"
    r"sexsaoy(?:\.com)?|"
    r"sexetag(?:\.com)?|"
    r"12milf(?:\.com)?|"
    r"arabxn(?:\.com)?|"
    r"mixputaria(?:\.com)?|"
    r"porndd(?:\.com)?|"
    r"usersporn(?:\.com)?|"
    r"handjobhub(?:\.com)?|"
    r"hcbdsm(?:\.com)?|"
    r"femdomhd(?:\.net)?|"
    r"damplips(?:\.com)?|"
    r"dyketube(?:\.com)?|"
    r"cuckold69(?:\.com)?|"
    r"bigassporn\.tv|"
    r"koreanpornmovie(?:\.com)?|"
    r"javsiri(?:\.cc)?|"
    r"ikisoda(?:\.com)?|"
    r"serviporno(?:\.com)?|"
    r"filmy69(?:\.pl)?|"
    r"fyxxr(?:\.to)?|"
    r"poldertube(?:\.nl)?|"
    r"sextube(?:\.(?:nl|video))?|"
    r"transdoe(?:\.com)?|"
    r"transfap(?:\.com)?|"
    r"transflix(?:\.net)?|"
    r"thetranny(?:\.com)?|"
    r"watch-my-gf(?:\.com)?|"
    r"watch-hentai(?:\.com)?|"
    r"watchanime\.video|"
    r"x-fetish\.tube|"
    r"anyporn(?:\.com)?|"
    r"ashemaletv(?:\.com)?|"
    r"aznude(?:\.(?:com|net))?|"
    r"boafoda(?:\.com)?|"
    r"bravotube(?:\.net)?|"
    r"crocotube(?:\.com)?|"
    r"daleporno(?:\.com)?|"
    r"doeda\.video|"
    r"fapality(?:\.com)?|"
    r"filmesporno(?:\.(?:com\.br|xxx))?|"
    r"fuxxx\.co|"
    r"fyptt\.to|"
    r"hentaihorizon(?:\.com)?|"
    r"hentaivideo\.tube|"
    r"iporno\.xxx|"
    r"javenspanish(?:\.com)?|"
    r"javstudio(?:\.net)?|"
    r"javsubbed(?:\.net)?|"
    r"jizzberry(?:\.com)?|"
    r"malina\.xxx|"
    r"mansurfer(?:\.com)?|"
    r"matureclub(?:\.com)?|"
    r"mrpornogratis(?:\.it)?|"
    r"musasporno(?:\.com)?|"
    r"porn300(?:\.(?:com|net))?|"
    r"porncz(?:\.com)?|"
    r"pornditt(?:\.com)?|"
    r"porndr(?:\.com)?|"
    r"pornes\.xxx|"
    r"pornicom(?:\.com)?|"
    r"pornjk(?:\.com)?|"
    r"pornlandia\.xxx|"
    r"pornoitaliano(?:\.com)?|"
    r"pornokrol(?:\.com)?|"
    r"pornopizza(?:\.it)?|"
    r"pornototale(?:\.com)?|"
    r"pornxp(?:\.eu)?|"
    r"pvideo\.cz|"
    r"redwap\.sex|"
    r"solopornoitaliani(?:\.xxx)?|"
    r"suptube(?:\.com)?|"
    r"titshub(?:\.com)?|"
    r"topstransbrasil(?:\.com\.br)?|"
    r"trahkino(?:\.me)?|"
    r"veporn(?:\.com)?|"
    r"watch\.porn|"
    r"worldsex(?:\.com)?|"
    r"xcafe(?:\.com)?|"
    r"xmissy(?:\.nl)?|"
    r"xtits\.xxx|"
    r"xxxpenguin(?:\.com)?|"
    r"yufap(?:\.com)?|"
    r"zapzapdosexo(?:\.com)?|"
    r"zenra(?:\.net)?|"
    r"zoig(?:\.com)?|"
    r"brighteon(?:\.com)?|"
    r"dubz(?:\.(?:co|link|live))?|"
    r"mediacms(?:\.io)?|"
    r"mediathek-sh(?:\.de)?|"
    r"wirtube(?:\.de)?|"
    r"blackgay\.top|"
    r"bucetaflix(?:\.com)?|"
    r"cordobagay\.ar|"
    r"daddies\.top|"
    r"daddygaymovies\.com|"
    r"ebalkino(?:\.org)?|"
    r"ebuchka(?:\.cc)?|"
    r"ecoporno\.cc|"
    r"eroticmv(?:\.cc)?|"
    r"fapabelno(?:\.com)?|"
    r"fapguru(?:\.pro)?|"
    r"gotanynudes\.com|"
    r"hornyfap\.net|"
    r"javuncensored\.tv|"
    r"kantotflix(?:\.ph)?|"
    r"katorsex(?:\.me)?|"
    r"kingbokep(?:\.cc)?|"
    r"lalamasa(?:\.org)?|"
    r"lootedpinay\.com|"
    r"milfclit\.com|"
    r"milfnut(?:\.com)?|"
    r"milkgay\.com|"
    r"mixedwrestling\.com|"
    r"multporn(?:\.com)?|"
    r"myxxx\.tube|"
    r"nudeshare(?:\.cc)?|"
    r"olderfinger\.com|"
    r"oldermommy\.com|"
    r"olderwanker\.com|"
    r"pinayhunter\.org|"
    r"pinaysource\.tv|"
    r"porn6\.vip|"
    r"pornaar(?:\.com)?|"
    r"pornclips\.top|"
    r"porngosh(?:\.com)?|"
    r"porno\-rus\.com|"
    r"pornobomba(?:\.net)?|"
    r"pornodevki\.com|"
    r"pornokino\.tv|"
    r"pornolegendado(?:\.net)?|"
    r"pornooblako\.space|"
    r"punci(?:\.tv)?|"
    r"pussiesgif\.com|"
    r"r18hub(?:\.com)?|"
    r"rule34vault(?:\.com)?|"
    r"rule34video\.co|"
    r"rusporno\-tv\.com|"
    r"smutindia\.com|"
    r"spicy\-box\.com|"
    r"thethothub(?:\.com)?|"
    r"tikporno\.net|"
    r"tikxvideo\.com|"
    r"x\-x\-x\.tube|"
    r"xmoviesforyou\.top|"
    r"xvideosonly\.net|"
    r"44porno(?:\.com)?|"
    r"al\s*jazeera(?:\.com)?|"
    r"alpenrammler(?:\.com)?|"
    r"asiansgif(?:\.com)?|"
    r"azeraseks\.online|"
    r"deporno(?:\.net)?|"
    r"doublegif(?:\.com)?|"
    r"erotikaweb(?:\.hu)?|"
    r"euronews(?:\.com)?|"
    r"fapfans\.net|"
    r"filmeporno\.tv|"
    r"filmepornox(?:\.org)?|"
    r"filmesporno\.net\.br|"
    r"filmexxl(?:\.org)?|"
    r"filmexxx\.mobi|"
    r"hentai\.movie|"
    r"ingyenporno\.tv|"
    r"javcalientexhub(?:\.com)?|"
    r"javmix(?:\.com)?|"
    r"javporn24(?:\.com)?|"
    r"jopaonline\.mobi|"
    r"kosexy(?:\.com)?|"
    r"latinagif(?:\.com)?|"
    r"milfxporn\.net|"
    r"nenyda(?:\.com)?|"
    r"nezyda(?:\.com)?|"
    r"nochesporno(?:\.com)?|"
    r"onlynuas(?:\.com)?|"
    r"pornafilm\.de|"
    r"pornocalcinha(?:\.com)?|"
    r"pornofilmek\.tv|"
    r"pornopeak\.net|"
    r"pornorusi(?:\.org)?|"
    r"pornwitch(?:\.com)?|"
    r"retroflix(?:\.org)?|"
    r"sexarab\.art|"
    r"sexarab\.vip|"
    r"sexybunny\.cc|"
    r"sky\s*news\s*arabia(?:\.com)?|"
    r"streetmeatasia(?:\.com)?|"
    r"szexbook\.hu|"
    r"szexvideok\.me|"
    r"transexporno(?:\.com)?|"
    r"transxxxtube\.de|"
    r"trt\s*world(?:\.com)?|"
    r"videosdesexo\.com\.br|"
    r"xxxarab\.org|"
    r"youxxxtube\.de|"
    r"arabporn\.(?:fun|online)|"
    r"asiantitsporno(?:\.com)?|"
    r"cbs58(?:\.com)?|"
    r"clickondetroit(?:\.com)?|"
    r"clickorlando(?:\.com)?|"
    r"europaplustv(?:\.com)?|"
    r"fox26houston(?:\.com)?|"
    r"fox29(?:\.com)?|"
    r"fox32chicago(?:\.com)?|"
    r"fox35orlando(?:\.com)?|"
    r"fox4news(?:\.com)?|"
    r"gifinterracial(?:\.com)?|"
    r"hawaiinewsnow(?:\.com)?|"
    r"javhdz(?:\.tv)?|"
    r"knesset\.tv|"
    r"omgjav(?:\.com)?|"
    r"pinayporn\.xxx|"
    r"rmc\s*sport(?:\.tv)?|"
    r"setantasports(?:\.com)?|"
    r"sovsekretno(?:\.tv)?|"
    r"telemundo31(?:\.com)?|"
    r"telemundo51(?:\.com)?|"
    r"tv8\.md|"
    r"tvcine(?:\.pt)?|"
    r"tvrain(?:\.tv)?|"
    r"tvrmoldova(?:\.md)?|"
    r"yiddish24(?:\.com)?|"
    r"youxxxtube\.(?:dk|es|it|nl|pl|se)|"
    r"ziggosport(?:\.nl)?|"
    r"free porn videos?|"
    r"porn movies?|"
    r"hd porn(?: video)?"
    r")(?:\s*\(\d+\))?\s*$",
    re.IGNORECASE,
)

# Trailing social attribution phrases without dash/pipe separators (e.g. ` on TikTok`, ` / X`).
_SOCIAL_TRAILING_BRAND_RE = re.compile(
    r"(?:\s+on\s+(?:tiktok|x|twitter|instagram|facebook|threads|pinterest|reddit|youtube|bluesky|bsky|mastodon|twitch|kick|snapchat|tumblr|likee|kwai|douyin|bilibili|dailymotion|vimeo)"
    r"|\s+/\s+x)(?:\s*\(\d+\))?\s*$",
    re.IGNORECASE,
)

# Leading social boilerplate (e.g. `@alice on X: Cool clip`, `bob on TikTok: Recipe`) stripped only when a title remains.
_SOCIAL_LEADING_PREFIX_RE = re.compile(
    r"^\s*(?:@?[A-Za-z0-9_.-]{1,64}\s+on\s+"
    r"(?:x|twitter|tiktok|instagram|facebook|threads|pinterest|reddit|youtube|bluesky|bsky|mastodon|twitch|kick|snapchat|tumblr|likee|kwai|douyin|bilibili|dailymotion|vimeo)"
    r"|video\s+by\s+@?[A-Za-z0-9_.-]{1,64})\s*:\s*",
    re.IGNORECASE,
)

# Canonical short site prefixes used for `<site>_<id>.mkv` synthetic fallbacks.
_KNOWN_SITE_PREFIXES: tuple[str, ...] = (
    "pornhub",
    "redtube",
    "youporn",
    "tube8",
    "thumbzilla",
    "xvideos",
    "xnxx",
    "xhamster",
    "spankbang",
    "eporner",
    "hqporner",
    "motherless",
    "rule34video",
    "beeg",
    "drtuber",
    "nuvid",
    "sunporno",
    "porntrex",
    "pornone",
    "pornflip",
    "porntop",
    "sexu",
    "tnaflix",
    "empflix",
    "heavy-r",
    "sxyprn",
    "thisvid",
    "camwhores",
    "gotporn",
    "fuq",
    "pornhd",
    "porndig",
    "pornhat",
    "porngo",
    "vporn",
    "xozilla",
    "xfreehd",
    "anysex",
    "tubegalore",
    "pornkai",
    "4tube",
    "fux",
    "pornerbros",
    "slutload",
    "hellporno",
    "xxxbunker",
    "fapello",
    "erome",
    "iwara",
    "hanime",
    "pmvhaven",
    "rexporn",
    "fullporn",
    "youjizz",
    "xbabe",
    "noodlemagazine",
    "txxx",
    "hclips",
    "upornia",
    "hotmovs",
    "voyeurhit",
    "tubepornclassic",
    "vjav",
    "shemalez",
    "thegay",
    "inporn",
    "pornzog",
    "manysex",
    "uiporn",
    "pervertium",
    "squirting",
    "josporn",
    "camstreams",
    "hdzog",
    "tubedupe",
    "vxxx",
    "redgifs",
    "reddit",
    "imgur",
    "streamable",
    "vimeo",
    "dailymotion",
    "rumble",
    "youtube",
    "tiktok",
    "twitch",
    "kick",
    "bilibili",
    "nicovideo",
    "facebook",
    "instagram",
    "pinterest",
    "bluesky",
    "threads",
    "daftsex",
    "fullxcinema",
    "gaytube",
    "pornlib",
    "proporn",
    "shemale6",
    "shemalestube",
    "trannytube",
    "derpibooru",
    "ok",
    "vk",
    "coub",
    "giphy",
    "tenor",
    "bunkr",
    "gofile",
    "filester",
    "pixeldrain",
    "coomer",
    "kemono",
    "mediafire",
    "catbox",
    "sendvid",
    "turbo",
    "yourupload",
    "cyberfile",
    "video",
    "direct",
)

_SITE_ID_NAME_RE = re.compile(
    r"^(" + "|".join(re.escape(p) for p in _KNOWN_SITE_PREFIXES) + r")_([A-Za-z0-9._-]+)$",
    re.IGNORECASE,
)

_CD_FILENAME_STAR_RE = re.compile(r"""filename\*\s*=\s*([^;]+)""", re.IGNORECASE)
_CD_FILENAME_RE = re.compile(r"""filename\s*=\s*(?:"([^"\\]*(?:\\.[^"\\]*)*)"|([^;\s]+))""", re.IGNORECASE)


def decode_semicolon_html_entities(text: str) -> str:
    """Decode only semicolon-terminated HTML entities so query-like `&timestamp=` stays intact."""
    if "&" not in text:
        return text
    return _HTML_ENTITY_RE.sub(lambda m: html.unescape(m.group(0)), text)


def strip_site_branding_suffix(text: str) -> str:
    """Remove noisy leading `@handle on Platform:` and trailing site-branding suffixes safely."""
    cur = str(text or "").strip()
    m_lead = _SOCIAL_LEADING_PREFIX_RE.match(cur)
    if m_lead:
        rem = cur[m_lead.end() :].strip(" -–—|")
        if len(rem) >= 3 and rem.casefold() not in _GARBAGE_TITLES:
            cur = rem
    for _ in range(2):
        updated = _SITE_BRANDING_SUFFIX_RE.sub("", cur).strip(" -–—|")
        if updated == cur:
            updated = _SOCIAL_TRAILING_BRAND_RE.sub("", cur).strip(" -–—|")
        if updated == cur or len(updated) < 3:
            break
        cur = updated
    return cur


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate `text` safely on UTF-8 character boundaries without exceeding `max_bytes`."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _strip_media_ext(text: str) -> tuple[str, str]:
    """Split trailing recognized video extension, returning `(stem, ext_lower_or_empty)`."""
    base, ext = posixpath.splitext(text)
    if ext.lower() in VIDEO_EXTENSIONS:
        return base, ext.lower()
    return text, ""


def _guard_windows_reserved(stem: str) -> str:
    if not stem:
        return ""
    head = stem.split(".", 1)[0].strip().upper()
    if head in _WINDOWS_RESERVED_NAMES:
        return f"media_{stem}"
    return stem


def _normalize_ext(ext: str | None, fallback: str = ".mkv") -> str:
    raw = str(ext or "").strip().lower()
    if not raw:
        return fallback
    if not raw.startswith("."):
        raw = "." + raw
    return raw if raw in VIDEO_EXTENSIONS else fallback


def is_garbage_title(raw: str | None, *, video_id: str | None = None) -> bool:
    """Return True if `raw` is empty, generic, an error page title, or an opaque numeric/hex ID."""
    if raw is None:
        return True
    cleaned = unicodedata.normalize("NFC", str(raw))
    cleaned = decode_semicolon_html_entities(cleaned)
    cleaned = _CONTROL_BIDI_ZW_RE.sub(" ", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip(" ._-")
    if not cleaned:
        return True
    stem, _ = _strip_media_ext(cleaned)
    stem = stem.strip(" ._-")
    if not stem:
        return True
    low = stem.casefold()
    if low in _GARBAGE_TITLES:
        return True
    if any(
        low.startswith(prefix)
        for prefix in ("just a moment", "attention required", "access denied", "establishing a secure connection")
    ):
        return True
    if _PURE_DIGITS_RE.match(stem) or _PURE_HEX_RE.match(stem) or _UUID_RE.match(stem):
        return True
    if _SYNTHETIC_PLACEHOLDER_RE.match(stem):
        return True
    if video_id:
        vid_clean = str(video_id).strip()
        if vid_clean and low == vid_clean.casefold():
            return True
    return False


def sanitize_title_stem(
    raw: Any,
    *,
    unquote_url: bool = False,
    strip_site_suffix: bool = True,
    max_stem_bytes: int = MAX_STEM_BYTES,
    allow_ext_strip: bool = True,
) -> str:
    """Sanitize a raw title or filename into a safe filesystem stem capped in UTF-8 bytes."""
    text = str(raw if raw is not None else "")
    if unquote_url:
        text = unquote(text)
    text = decode_semicolon_html_entities(text)
    text = unicodedata.normalize("NFC", text)
    text = _CONTROL_BIDI_ZW_RE.sub(" ", text)
    if strip_site_suffix:
        text = strip_site_branding_suffix(text)
    # Remove Windows drive prefixes (e.g. C:\) and path separators / traversal.
    text = text.replace("\\", "/")
    _, text = ntpath.splitdrive(text)
    text = text.replace("/", " ")
    while ".." in text:
        text = text.replace("..", " ")
    text = _FS_UNSAFE_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    if strip_site_suffix:
        text = strip_site_branding_suffix(text)
    if allow_ext_strip:
        text, _ = _strip_media_ext(text)
    text = text.strip(" ._-")
    if not text:
        return ""
    text = _guard_windows_reserved(text)
    text = truncate_utf8_bytes(text, max_stem_bytes).strip(" ._-")
    return _guard_windows_reserved(text)


def sanitize_explicit_rename(
    raw_rename: str,
    *,
    default_ext: str = ".mkv",
    max_stem_bytes: int = MAX_STEM_BYTES,
) -> str:
    """Sanitize an explicit user rename (`force_name`), preserving user intent and extension."""
    raw = str(raw_rename or "")
    raw = unicodedata.normalize("NFC", raw)
    raw = _CONTROL_BIDI_ZW_RE.sub("", raw)
    raw = raw.replace("\\", "/")
    _, raw = ntpath.splitdrive(raw)
    leaf = posixpath.basename(raw).strip()
    while ".." in leaf:
        leaf = leaf.replace("..", "")
    leaf = _FS_UNSAFE_RE.sub(" ", leaf)
    leaf = _WS_RE.sub(" ", leaf).strip()
    if not leaf or leaf in (".", ".."):
        return ""
    stem_part, ext_part = _strip_media_ext(leaf)
    ext = ext_part if ext_part else _normalize_ext(default_ext, fallback="")
    stem = _guard_windows_reserved(stem_part.strip(" .") or "")
    if not stem:
        return ""
    stem = truncate_utf8_bytes(stem, max_stem_bytes).strip(" .")
    stem = _guard_windows_reserved(stem)
    return f"{stem}{ext}" if ext else stem


def parse_content_disposition_filename(header_val: str | None) -> str | None:
    """Extract a filename from an HTTP `Content-Disposition` header (RFC 5987 `filename*` preferred)."""
    raw = str(header_val or "").strip()
    if not raw:
        return None
    m_star = _CD_FILENAME_STAR_RE.search(raw)
    if m_star:
        spec = m_star.group(1).strip().strip('"')
        # Format: charset'lang'percent-encoded-value
        parts = spec.split("'", 2)
        if len(parts) == 3:
            charset = parts[0].strip() or "utf-8"
            encoded_val = parts[2].strip()
            try:
                decoded = unquote(encoded_val, encoding=charset, errors="replace")
            except LookupError:
                decoded = unquote(encoded_val, encoding="utf-8", errors="replace")
            if decoded.strip():
                return decoded.strip()
    m_plain = _CD_FILENAME_RE.search(raw)
    if m_plain:
        val = m_plain.group(1) if m_plain.group(1) is not None else m_plain.group(2)
        if val:
            cleaned = re.sub(r"\\(.)", r"\1", val).strip()
            if cleaned:
                return cleaned
    return None


def _humanize_slug(segment: str) -> str:
    text = unquote(segment)
    text = decode_semicolon_html_entities(text)
    text = re.sub(r"\.(?:html?|php|aspx?|jsp)$", "", text, flags=re.IGNORECASE)
    text, _ = _strip_media_ext(text)
    m_pmv = _PMVHAVEN_SLUG_ID_RE.match(text)
    if m_pmv:
        text = m_pmv.group(1)
    # Strip trailing numeric IDs only when preceded by a rich slug (e.g. `my-clip-123456`).
    text = text.replace("_", " ").replace("-", " ")
    # Convert dots acting as word separators (e.g. `My.Awesome.Video`) without breaking `2.0`.
    text = re.sub(r"(?<=[A-Za-z])\.(?=[A-Za-z])", " ", text)
    text = _WS_RE.sub(" ", text).strip(" ._-")
    if not text:
        return ""
    if text.islower():
        text = _WORD_START_RE.sub(lambda m: m.group(0).upper(), text)
    return text


def _is_opaque_id_segment(seg: str) -> bool:
    s = seg.strip()
    if not s:
        return True
    low = s.casefold()
    if low in _MEANINGLESS_SEGMENTS or _RES_TOKEN_RE.match(s):
        return True
    if _PURE_DIGITS_RE.match(s) or _PURE_HEX_RE.match(s) or _UUID_RE.match(s):
        return True
    if _XVIDEOS_ID_SEG_RE.match(s):
        return True
    # Opaque single-token ID (e.g., `dQw4w9WgXcQ`, `OQ8iyu4O`, `bJ4urNailtbua`) with no word separators.
    if not any(ch in s for ch in "-_ ") and re.fullmatch(r"[A-Za-z0-9]+", s):
        has_digit = any(ch.isdigit() for ch in s)
        has_upper = any(ch.isupper() for ch in s)
        has_lower = any(ch.islower() for ch in s)
        if has_digit and has_upper and has_lower:
            return True
        if len(s) >= 8 and has_digit and len(re.findall(r"[aeiouAEIOU]", s)) <= 1:
            return True
        if len(s) <= 12 and has_digit and not re.search(r"[a-z]{4,}", s):
            return True
    return False


def extract_url_slug_title(raw_url: str) -> str:
    """Derive a clean human-readable provisional title from a URL path slug, or `""`."""
    try:
        parsed = urlsplit(str(raw_url or "").strip())
    except ValueError:
        return ""
    path = parsed.path or ""
    raw_segs = [seg for seg in path.split("/") if seg]
    if not raw_segs:
        return ""

    # Skip known `/videos/<id>/...`, `/a/<id>`, `/f/<id>`, `/d/<id>`, `/u/<id>` routes.
    for idx in range(len(raw_segs) - 1, -1, -1):
        seg_raw = unquote(raw_segs[idx]).strip()
        prev_low = unquote(raw_segs[idx - 1]).strip().casefold() if idx > 0 else ""
        if prev_low in ("a", "f", "v", "d", "u", "l", "embed", "shorties", "shorts", "status", "post"):
            # ID segment on filehost/social/embed routes — never treat an opaque ID as a slug.
            if not any(ch in seg_raw for ch in "-_ ") or _PURE_HEX_RE.match(seg_raw) or _PURE_DIGITS_RE.match(seg_raw):
                continue
        if prev_low == "watch" and _PURE_DIGITS_RE.match(seg_raw):
            continue
        if _VK_VIDEO_PATH_RE.match("/" + seg_raw):
            continue
        stripped_seg = re.sub(r"\.(?:html?|php|aspx?|jsp)$", "", seg_raw, flags=re.IGNORECASE)
        stripped_seg, _ = _strip_media_ext(stripped_seg)
        if _is_opaque_id_segment(stripped_seg):
            continue
        if _PMVHAVEN_SLUG_ID_RE.match(stripped_seg):
            human = _humanize_slug(stripped_seg)
            clean = sanitize_title_stem(human, unquote_url=False, strip_site_suffix=True)
            if clean and not is_garbage_title(clean):
                return clean
            continue
        if _is_opaque_id_segment(seg_raw):
            continue
        # Require at least 2 ASCII/Unicode letters so fragments like `x1` aren't treated as slugs.
        if sum(1 for ch in stripped_seg if ch.isalpha()) < 3:
            continue
        human = _humanize_slug(seg_raw)
        clean = sanitize_title_stem(human, unquote_url=False, strip_site_suffix=True)
        if clean and not is_garbage_title(clean):
            return clean
    return ""


def _canonical_site_label(host: str) -> str:
    h = (host or "").strip().lower().rstrip(".")
    for prefix in ("www.", "m.", "mobile."):
        if h.startswith(prefix) and len(h) > len(prefix) + 3:
            h = h[len(prefix) :]
            break
    if h == "youtu.be" or h.endswith(".youtu.be"):
        return "youtube"
    if h in ("vk.ru", "vkvideo.ru") or h.endswith((".vk.ru", ".vkvideo.ru")):
        return "vk"
    if h == "twitter.com" or h.endswith(".twitter.com"):
        return "x"
    if "bunkr" in h:
        return "bunkr"
    if "pornhub" in h:
        return "pornhub"
    if "xvideos" in h:
        return "xvideos"
    if "xnxx" in h:
        return "xnxx"
    if "xhamster" in h:
        return "xhamster"
    if "pixeldrain" in h:
        return "pixeldrain"
    if "filester" in h:
        return "filester"
    if "coomer" in h:
        return "coomer"
    if "kemono" in h:
        return "kemono"
    if "catbox" in h:
        return "catbox"
    parts = [p for p in h.split(".") if p]
    if len(parts) >= 2:
        # Handle multi-part host like `files.catbox.moe` or `v92.erome.com`.
        label = parts[-2]
        if label in ("co", "com", "org", "net") and len(parts) >= 3:
            label = parts[-3]
        clean = re.sub(r"[^a-z0-9-]+", "", label)
        return clean or "video"
    return re.sub(r"[^a-z0-9-]+", "", h) or "video"


def extract_site_and_video_id(raw_url: str) -> tuple[str, str]:
    """Return `(canonical_site, video_id)` extracted deterministically from `raw_url`."""
    try:
        parsed = urlsplit(str(raw_url or "").strip())
    except ValueError:
        return "", ""
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "", ""
    site = _canonical_site_label(host)
    path = parsed.path or ""
    q_pairs = parse_qsl(parsed.query, keep_blank_values=False)

    # Query-based IDs
    for k, v in q_pairs:
        kl = k.lower()
        val = v.strip()
        if not val:
            continue
        if site == "youtube" and kl == "v" and re.fullmatch(r"[A-Za-z0-9_-]{6,20}", val):
            return site, val
        if site == "pornhub" and kl == "viewkey" and re.fullmatch(r"[A-Za-z0-9]{4,40}", val):
            return site, val
        if kl in ("id", "video_id", "vid") and re.fullmatch(r"[A-Za-z0-9_-]{3,40}", val):
            return site, val

    # Path-based IDs
    m_vk = _VK_VIDEO_PATH_RE.match(path)
    if m_vk:
        return "vk", m_vk.group(1)

    if site == "youtube":
        m_yt = re.match(r"^/(?:shorts/|embed/|live/)?([A-Za-z0-9_-]{6,20})/?$", path)
        if m_yt and m_yt.group(1).lower() not in _MEANINGLESS_SEGMENTS:
            return "youtube", m_yt.group(1)

    if site == "mediafire":
        m_mf = re.match(r"^/file(?:_premium)?/([A-Za-z0-9]+)", path, re.IGNORECASE)
        if m_mf:
            return "mediafire", m_mf.group(1)
        if parsed.query and re.fullmatch(r"[A-Za-z0-9]{8,24}", parsed.query.strip()):
            return "mediafire", parsed.query.strip()

    if site == "pmvhaven":
        m_pmv = re.match(r"^/(?:video/(?:[^/?#]*_)?|videos/)([0-9a-fA-F]{24})/?$", path, re.IGNORECASE)
        if m_pmv:
            return "pmvhaven", m_pmv.group(1).lower()

    segs = [unquote(s).strip() for s in path.split("/") if s]
    for idx in range(len(segs)):
        sl = segs[idx].casefold()
        if sl in _ID_ROUTE_SEGMENTS and idx + 1 < len(segs):
            cand = re.sub(r"\.(?:html?|php)$", "", segs[idx + 1], flags=re.IGNORECASE)
            cand, _ = _strip_media_ext(cand)
            if cand and re.fullmatch(r"[A-Za-z0-9_-]{3,48}", cand) and cand.casefold() not in _MEANINGLESS_SEGMENTS:
                return site, cand

    for seg in segs:
        m_xv = _XVIDEOS_ID_SEG_RE.match(seg)
        if m_xv:
            return site, m_xv.group(1)

    # Trailing numeric/hex/alnum leaf (e.g. `catbox.moe/abc123.mp4` or `/get_file/.../8670.mp4`).
    if segs:
        leaf = re.sub(r"\.(?:html?|php)$", "", segs[-1], flags=re.IGNORECASE)
        leaf, _ = _strip_media_ext(leaf)
        if leaf and re.fullmatch(r"[A-Za-z0-9_-]{3,40}", leaf) and leaf.casefold() not in _MEANINGLESS_SEGMENTS:
            return site, leaf

    return site, ""


def disambiguate_filename(
    stem: str,
    ext: str,
    existing_names: set[str] | None = None,
    *,
    video_id: str | None = None,
    max_stem_bytes: int = MAX_STEM_BYTES,
    suffix_counters: dict[tuple[str, str, int], int] | None = None,
) -> str:
    """Return a unique `<stem><ext>` using deterministic `Title (2).mkv` collision suffixes."""
    norm_ext = _normalize_ext(ext, fallback=".mkv")
    safe_stem = _guard_windows_reserved(truncate_utf8_bytes(stem, max_stem_bytes).strip(" ._-") or "video")
    candidate = f"{safe_stem}{norm_ext}"
    if not existing_names or candidate not in existing_names:
        return candidate

    key = (safe_stem, norm_ext, max_stem_bytes)
    start = suffix_counters.get(key, 2) if suffix_counters is not None else 2
    for idx in range(start, 10000):
        suffix = f" ({idx})"
        budget = max(8, max_stem_bytes - len(suffix.encode("utf-8")))
        base = truncate_utf8_bytes(safe_stem, budget).strip(" ._-") or "video"
        alt = f"{_guard_windows_reserved(base)}{suffix}{norm_ext}"
        if alt not in existing_names:
            if suffix_counters is not None:
                suffix_counters[key] = idx + 1
            return alt

    tag_src = str(video_id or safe_stem)
    short = hashlib.sha256(tag_src.encode("utf-8", errors="ignore")).hexdigest()[:6]
    suffix = f" [{short}]"
    budget = max(8, max_stem_bytes - len(suffix.encode("utf-8")))
    base = truncate_utf8_bytes(safe_stem, budget).strip(" ._-") or "video"
    alt = f"{_guard_windows_reserved(base)}{suffix}{norm_ext}"
    if alt not in existing_names:
        if suffix_counters is not None:
            suffix_counters[key] = max(10000, start)
        return alt
    idx = max(10000, start)
    while True:
        suffix = f" ({idx})"
        budget = max(8, max_stem_bytes - len(suffix))
        base = truncate_utf8_bytes(safe_stem, budget).strip(" ._-") or "video"
        alt = f"{_guard_windows_reserved(base)}{suffix}{norm_ext}"
        if alt not in existing_names:
            if suffix_counters is not None:
                suffix_counters[key] = idx + 1
            return alt
        idx += 1


def derive_provisional_filename(
    raw_url: str,
    *,
    known_title: str | None = None,
    content_disposition: str | None = None,
    ext: str = ".mkv",
    existing_names: set[str] | None = None,
    prefer_direct_leaf: bool = True,
    max_stem_bytes: int = MAX_STEM_BYTES,
    suffix_counters: dict[tuple[str, str, int], int] | None = None,
) -> tuple[str, bool]:
    """Derive `(filename, is_provisional)` using Priority 2 naming cascade with zero network I/O."""
    url = str(raw_url or "").strip()
    site, vid = extract_site_and_video_id(url)
    norm_ext = _normalize_ext(ext, fallback=".mkv")

    def unique_name(stem, extension, identity=vid):
        return disambiguate_filename(
            stem, extension, existing_names, video_id=identity,
            max_stem_bytes=max_stem_bytes, suffix_counters=suffix_counters,
        )

    # 2a. Already-known real title (collection item title, RSS entry title).
    if known_title and not is_garbage_title(known_title, video_id=vid or None):
        stem = sanitize_title_stem(known_title, unquote_url=False, max_stem_bytes=max_stem_bytes)
        if stem and not is_garbage_title(stem, video_id=vid or None):
            return unique_name(stem, norm_ext), False

    # 2b. HTTP Content-Disposition header (if already known from probe).
    cd_name = parse_content_disposition_filename(content_disposition)
    if cd_name:
        cd_stem_raw, cd_ext = _strip_media_ext(cd_name)
        eff_ext = cd_ext or norm_ext
        if not is_garbage_title(cd_stem_raw, video_id=vid or None):
            stem = sanitize_title_stem(cd_stem_raw, unquote_url=False, max_stem_bytes=max_stem_bytes)
            if stem and not is_garbage_title(stem, video_id=vid or None):
                return unique_name(stem, eff_ext), False

    # 2c. Direct video URL leaf filename (when meaningful, preserve its container extension).
    if prefer_direct_leaf:
        try:
            leaf = posixpath.basename(unquote(urlsplit(url).path or "")).strip()
        except ValueError:
            leaf = ""
        if leaf:
            leaf_stem_raw, leaf_ext = _strip_media_ext(leaf)
            if leaf_ext:
                norm_ext = leaf_ext
                if not is_garbage_title(leaf_stem_raw) and not _is_opaque_id_segment(leaf_stem_raw):
                    stem = sanitize_title_stem(leaf_stem_raw, unquote_url=False, max_stem_bytes=max_stem_bytes)
                    if stem and not is_garbage_title(stem):
                        return (
                            unique_name(stem, leaf_ext),
                            False,
                        )

    # 2d. Clean human-readable slug from URL path (marked provisional so real title hydrates later).
    slug_title = extract_url_slug_title(url)
    if slug_title:
        return (
            unique_name(slug_title, norm_ext),
            True,
        )

    # 2e. `<canonical_site>_<video_id>.<ext>` provisional fallback.
    if site and vid:
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", vid).strip("._-")[:64]
        if safe_id:
            stem = sanitize_title_stem(
                f"{site}_{safe_id}",
                unquote_url=False,
                strip_site_suffix=False,
                max_stem_bytes=max_stem_bytes,
                allow_ext_strip=False,
            )
            if stem:
                return (
                    unique_name(stem, norm_ext),
                    True,
                )

    # 2f. Absolute last resort: deterministic `video_<short_hash>.<ext>`.
    short_hash = hashlib.sha256(url.encode("utf-8", errors="ignore")).hexdigest()[:10]
    fallback_stem = f"video_{short_hash}"
    return (
        unique_name(fallback_stem, norm_ext, short_hash),
        True,
    )


def is_provisional_name(name: str | None, meta: dict[str, Any] | None = None) -> bool:
    """Return True if `name` is synthetic/provisional and eligible for real-title hydration."""
    if isinstance(meta, dict):
        if meta.get("name_provisional") is True:
            return True
    raw = str(name or "").strip()
    if not raw:
        return True
    stem, _ = _strip_media_ext(raw)
    stem = stem.strip()
    # Strip trailing collision suffix like ` (2)` when checking synthetic patterns.
    stem_base = re.sub(r"\s+\(\d+\)$", "", stem).strip()
    if _SYNTHETIC_PLACEHOLDER_RE.match(stem_base):
        return True
    if is_garbage_title(stem_base):
        return True
    m_site = _SITE_ID_NAME_RE.match(stem_base)
    if m_site:
        return True
    return False


def resolve_hydrated_filename(
    current_name: str,
    *,
    force_name: str | None = None,
    meta: dict[str, Any] | None = None,
    extracted_title: str | None = None,
    content_disposition: str | None = None,
    extractor: str | None = None,  # noqa: ARG001
    video_id: str | None = None,
    media_ext: str | None = None,
    existing_names: set[str] | None = None,
    max_stem_bytes: int = MAX_STEM_BYTES,
) -> str | None:
    """Promote a provisional/synthetic filename to the authoritative real title, or return `None`."""
    if force_name:
        return None
    if not is_provisional_name(current_name, meta):
        return None

    _, cur_ext = _strip_media_ext(str(current_name or ""))
    best_stem = ""
    best_ext = _normalize_ext(media_ext, fallback=cur_ext or ".mkv")

    # Prefer yt-dlp / extractor real title when meaningful and not just the bare video ID.
    if extracted_title and not is_garbage_title(extracted_title, video_id=video_id):
        cand = sanitize_title_stem(extracted_title, unquote_url=False, max_stem_bytes=max_stem_bytes)
        if cand and not is_garbage_title(cand, video_id=video_id):
            best_stem = cand

    # Fall back to HTTP Content-Disposition header if extractor title was missing/garbage.
    if not best_stem and content_disposition:
        cd_raw = parse_content_disposition_filename(content_disposition)
        if cd_raw:
            cd_stem_raw, cd_ext = _strip_media_ext(cd_raw)
            if not is_garbage_title(cd_stem_raw, video_id=video_id):
                cand = sanitize_title_stem(cd_stem_raw, unquote_url=False, max_stem_bytes=max_stem_bytes)
                if cand and not is_garbage_title(cand, video_id=video_id):
                    best_stem = cand
                    if not media_ext and cd_ext:
                        best_ext = cd_ext

    if not best_stem:
        return None

    other_names = {n for n in (existing_names or set()) if n != current_name}
    hydrated = disambiguate_filename(
        best_stem,
        best_ext,
        other_names,
        video_id=video_id,
        max_stem_bytes=max_stem_bytes,
    )
    if hydrated == current_name:
        return None
    return hydrated
