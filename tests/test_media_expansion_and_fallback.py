"""Offline deterministic tests for expanded media registry, policies, naming, and generic KVS/HTML5 fallback."""

from __future__ import annotations

import ast
import io
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from yt_dlp.networking.exceptions import HTTPError as YdlHTTPError
from yt_dlp.utils import DownloadError, ExtractorError, UnsupportedError

from bot.utils import engine_adapters as ea
from bot.utils import media_naming as mn
from bot.utils import media_registry as mr
from bot.utils import ytdlp_worker as yw

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Pure-stdlib AST + isolated `python3 -I` loader guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_pure_stdlib_ast_and_isolated_loader(rel_path: str):
    path = REPO_ROOT / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    stdlib = sys.stdlib_module_names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top in stdlib, f"Non-stdlib import {alias.name!r} in {rel_path}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Relative import in {rel_path}"
            assert node.module is not None
            top = node.module.split(".", 1)[0]
            assert top in stdlib, f"Non-stdlib from-import {node.module!r} in {rel_path}"

    # Verify isolated load under `python3 -I` with explicit sys.modules registration.
    mod_name = path.stem
    cmd = [
        sys.executable,
        "-I",
        "-c",
        (
            "import importlib.util, sys; "
            f"spec = importlib.util.spec_from_file_location({mod_name!r}, {str(path)!r}); "
            "mod = importlib.util.module_from_spec(spec); "
            f"sys.modules[{mod_name!r}] = mod; "
            "spec.loader.exec_module(mod); "
            "print('OK')"
        ),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
    assert proc.returncode == 0, f"Isolated load failed for {rel_path}: {proc.stderr}"
    assert proc.stdout.strip() == "OK"


# ---------------------------------------------------------------------------
# 2. Registry integrity, mirrors, counts, and anti-spoof HostPolicy checks
# ---------------------------------------------------------------------------


def test_registry_tiers_disjoint_unique_and_counts():
    tiers = {
        "tier1_tube": mr.TIER1_TUBE_DOMAINS,
        "tier2_tube": mr.TIER2_TUBE_DOMAINS,
        "tier3_kvs": mr.TIER3_KVS_DOMAINS,
        "tier4_social": mr.TIER4_SOCIAL_DOMAINS,
        "tier5_filehost": mr.TIER5_FILEHOST_DOMAINS,
    }
    seen_all: dict[str, str] = {}
    for tier_name, domains in tiers.items():
        assert len(domains) == len(set(domains)), f"Duplicate entries inside {tier_name}"
        for d in domains:
            assert d == d.lower().strip(), f"Unnormalized domain {d!r} in {tier_name}"
            assert not d.startswith("www."), f"Unexpected www prefix on {d!r}"
            assert d not in seen_all, f"Domain {d!r} duplicated across {seen_all[d]} and {tier_name}"
            seen_all[d] = tier_name

    assert set(seen_all) == set(mr.ALL_EXTRACTOR_DOMAINS)
    assert len(mr.ALL_EXTRACTOR_DOMAINS) == 5849
    assert len(mr.TIER1_TUBE_DOMAINS) == 242
    assert len(mr.TIER2_TUBE_DOMAINS) == 2739
    assert len(mr.TIER3_KVS_DOMAINS) == 388
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 2306
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 174
    assert "archive.org" in mr.TIER4_SOCIAL_DOMAINS
    assert "dropbox.com" in mr.TIER5_FILEHOST_DOMAINS
    assert "drive.google.com" in mr.TIER5_FILEHOST_DOMAINS
    assert "bunkr.sx" in mr.BUNKR_DOMAINS
    # Pruned dead/DRM/preview-only/CF/piracy domains must stay excluded
    for pruned in (
        "iceporn.com", "iceporn.club", "nuvid.tv", "nuvid.org", "pornlib.com", "proporn.com",
        "javtiful.com", "trannytube.tv", "trannytube.net", "hentaihaven.red", "porndig.com",
        "sex.com", "365.rtvslo.si", "gaia.com", "medici.tv", "c.brightcove.com",
        "video.antopie.org", "peertube-ktgou-u11537.vm.elestio.app", "peertube.martiabernathey.com",
        "tube.ar.hn", "videos.kuoushi.com", "peertube.gegeweb.eu", "player.ojamajo.moe",
        "sxyprn.com", "yourupload.com",
    ):
        assert pruned not in mr.ALL_EXTRACTOR_DOMAINS, f"Pruned domain {pruned} unexpectedly present"


def test_mirror_map_integrity_and_dedup():
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Mirror alias {alias!r} missing from ALL_EXTRACTOR_DOMAINS"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Mirror target {target!r} missing from ALL_EXTRACTOR_DOMAINS"

    # xHamster mirrors
    for host in (
        "xhamster1.desi",
        "xhamster2.desi",
        "xhamster3.desi",
        "xhamster4.desi",
        "xhamster7.desi",
        "xhamster8.desi",
        "xhamster18.desi",
        "xhamster19.desi",
        "xhamster20.desi",
        "xhamster42.desi",
        "xhamster43.desi",
        "xhamster44.desi",
        "xhamster5.com",
        "xhamster8.com",
        "xhamster12.com",
        "xhamster13.com",
        "xhamster17.com",
        "xhamster18.com",
        "xhms.pro",
        "xhvid.com",
        "xhchannel.com",
        "xhofficial.com",
        "xhopen.com",
        "xhspot.com",
        "xhtotal.com",
        "xhwebsite.com",
        "xhwide.com",
    ):
        assert mr.canonicalize_mirror_host(host) == "xhamster.com"
        assert mr.classify_host_tier(f"https://{host}/videos/sample-123") == "tier1_tube"

    # WGCZ, Aylo, CamWhores, Thothub, TXXX .tube, Mainstream aliases
    assert mr.canonicalize_mirror_host("xvideos9.com") == "xvideos.com"
    assert mr.canonicalize_mirror_host("xv-ru.com") == "xvideos.com"
    assert mr.canonicalize_mirror_host("xvideos-ar.com") == "xvideos.com"
    assert mr.canonicalize_mirror_host("redtube.net") == "redtube.com"
    for host in (
        "camwhores.biz",
        "camwhores.film",
        "camwhores.lol",
        "camwhores.shop",
        "camwhores.video",
        "camwhores.ws",
        "camwhoresbay.org",
        "camwhores.art",
        "camwhores.cc",
        "camwhores.cloud",
        "camwhores.dev",
        "camwhores.io",
        "camwhores.vip",
        "camwhoresbay.net",
        "camwhoresbay.tv",
    ):
        assert mr.canonicalize_mirror_host(host) == "camwhores.tv"
        assert mr.dedup_url_key(f"https://{host}/videos/17542451/sample/") == mr.dedup_url_key(
            "https://camwhores.tv/videos/17542451/sample/"
        )

    for host in ("thothub.is", "thothub.lol", "thothub.mx", "thothub.org", "thothub.ru"):
        assert mr.canonicalize_mirror_host(host) == "thothub.to"

    for base in ("txxx", "hdzog", "hotmovs", "upornia", "vjav", "voyeurhit"):
        assert mr.canonicalize_mirror_host(f"{base}.tube") == f"{base}.com"
        assert mr.dedup_url_key(f"https://{base}.tube/videos/42/demo/") == mr.dedup_url_key(
            f"https://{base}.com/videos/42/demo/"
        )

    assert mr.canonicalize_mirror_host("lbry.tv") == "odysee.com"
    assert mr.canonicalize_mirror_host("zen.yandex.ru") == "dzen.ru"
    assert mr.canonicalize_mirror_host("bbc.co.uk") == "bbc.com"
    assert mr.canonicalize_mirror_host("gem.cbc.ca") == "cbc.ca"
    assert mr.canonicalize_mirror_host("video.foxnews.com") == "foxnews.com"
    assert mr.canonicalize_mirror_host("xmegadrive.tv") == "xmegadrive.com"
    assert mr.canonicalize_mirror_host("xozilla.xxx") == "xozilla.com"
    assert mr.canonicalize_mirror_host("hellporno.net") == "hellporno.com"
    assert mr.canonicalize_mirror_host("pornv.org") == "pornv.xxx"
    assert mr.canonicalize_mirror_host("zbporn.tv") == "zbporn.com"
    assert mr.canonicalize_mirror_host("beeg.tv") == "beeg.com"
    assert mr.canonicalize_mirror_host("weibo.cn") == "weibo.com"

    # Zero chained mirrors (A -> B -> C)
    for alias, target in mr._MIRROR_MAP.items():
        if alias != target:
            assert target not in mr._MIRROR_MAP or mr._MIRROR_MAP[target] == target, (
                f"Chained mirror {alias} -> {target} -> {mr._MIRROR_MAP[target]}"
            )

    # erome.tv is an independent video tube, NOT an alias of erome.com album host.
    assert mr.canonicalize_mirror_host("erome.tv") == "erome.tv"
    assert mr.dedup_url_key("https://erome.tv/video/581846/clip") != mr.dedup_url_key(
        "https://erome.com/video/581846/clip"
    )


def test_social_aliases_shortlinks_canonical_dedup_and_o1_host_matches():
    social_cases = {
        "vm.tiktok.com": "tiktok.com",
        "vt.tiktok.com": "tiktok.com",
        "m.tiktok.com": "tiktok.com",
        "m.facebook.com": "facebook.com",
        "web.facebook.com": "facebook.com",
        "fb.com": "facebook.com",
        "instagr.am": "instagram.com",
        "pin.it": "pinterest.com",
        "old.reddit.com": "reddit.com",
        "np.reddit.com": "reddit.com",
        "v.redd.it": "reddit.com",
        "redd.it": "reddit.com",
        "m.youtube.com": "youtube.com",
        "music.youtube.com": "youtube.com",
        "youtube-nocookie.com": "youtube.com",
        "b23.tv": "bilibili.com",
        "dai.ly": "dailymotion.com",
        "clips.twitch.tv": "twitch.tv",
        "m.twitch.tv": "twitch.tv",
        "player.vimeo.com": "vimeo.com",
        "sp.nicovideo.jp": "nicovideo.jp",
        "nico.ms": "nicovideo.jp",
        "m.vk.com": "vk.com",
        "m.ok.ru": "ok.ru",
        "mobile.twitter.com": "x.com",
        "mobile.x.com": "x.com",
    }
    for alias, expected in social_cases.items():
        assert mr.canonicalize_mirror_host(alias) == expected, f"{alias} -> {expected}"

    # Short-link and embed path unification for canonical deduplication
    assert mr.dedup_url_key("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ") == mr.dedup_url_key(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert mr.dedup_url_key("https://youtu.be/dQw4w9WgXcQ") == mr.dedup_url_key(
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert mr.dedup_url_key("https://dai.ly/x2jvvep") == mr.dedup_url_key(
        "https://www.dailymotion.com/video/x2jvvep"
    )
    assert mr.dedup_url_key("https://b23.tv/BV13x41117TL") == mr.dedup_url_key(
        "https://www.bilibili.com/video/BV13x41117TL/"
    )
    assert mr.dedup_url_key("https://nico.ms/sm9") == mr.dedup_url_key(
        "https://sp.nicovideo.jp/watch/sm9"
    )
    assert mr.dedup_url_key("https://player.vimeo.com/video/76979871") == mr.dedup_url_key(
        "https://vimeo.com/76979871"
    )
    assert mr.dedup_url_key("https://instagr.am/reel/C0abc123/") == mr.dedup_url_key(
        "https://www.instagram.com/reel/C0abc123/"
    )
    assert mr.dedup_url_key("https://old.reddit.com/r/videos/comments/abc123/test/") == mr.dedup_url_key(
        "https://np.reddit.com/r/videos/comments/abc123/test/"
    )

    # O(1) frozenset suffix-walking correctness and anti-spoof checks
    assert mr.host_matches("xvideos.com", mr.ALL_EXTRACTOR_DOMAINS) is True
    assert mr.host_matches("www.fr.sub.xvideos.com", mr.ALL_EXTRACTOR_DOMAINS) is True
    assert mr.host_matches("evilxvideos.com", mr.ALL_EXTRACTOR_DOMAINS) is False
    assert mr.host_matches("faketiktok.com", mr.ALL_EXTRACTOR_DOMAINS) is False
    assert mr.host_matches("evilvideo.igem.org", mr.ALL_EXTRACTOR_DOMAINS) is False
    assert mr.host_matches("sub.video.igem.org", mr.ALL_EXTRACTOR_DOMAINS) is True
    assert mr.host_matches("", mr.ALL_EXTRACTOR_DOMAINS) is False
    assert mr.host_matches("sub.drive.google.com", mr.TIER5_FILEHOST_DOMAINS_SET) is True
    assert mr.host_matches("google.com", mr.TIER5_FILEHOST_DOMAINS_SET) is False
    # Bunkr CDN anti-spoof checks
    assert mr.get_host_policy("https://evilcdn.cr.example.com/v.mp4").tier == "unknown"
    assert mr.get_host_policy("https://dl.bunkr-evil.com/v.mp4").tier == "unknown"
    assert mr.get_host_policy("https://fsc2.cdn.cr/v.mp4").tier == "tier5_bunkr"
    assert mr.get_host_policy("https://dl.bunkr.cr/v.mp4").tier == "tier5_bunkr"


def test_required_referer_host_policies_and_archive_preservation():
    expected = {
        "alphaporno.com": ("tier2_tube", "https://www.alphaporno.com"),
        "hellmoms.com": ("tier2_tube", "https://hellmoms.com"),
        "hellporno.com": ("tier3_kvs", "https://hellporno.com"),
        "hellporno.net": ("tier3_kvs", "https://hellporno.net"),
        "porn00.tv": ("tier2_tube", "https://porn00.tv"),
        "charlierose.com": ("tier4_social", "https://charlierose.com"),
        "iframe.mediadelivery.net": ("tier4_social", "https://iframe.mediadelivery.net"),
        "weibo.com": ("tier4_social", "https://weibo.com"),
        "sovietscloset.com": ("tier4_social", "https://sovietscloset.com"),
        "video.igem.org": ("tier4_social", "https://video.igem.org"),
        "vidyard.com": ("tier4_social", "https://embed.vidyard.com"),
        "weibo.cn": ("tier4_social", "https://m.weibo.cn"),
    }
    for domain, (tier, origin) in expected.items():
        pol = mr.get_host_policy(f"https://{domain}/sample")
        assert pol == mr.HostPolicy(
            tier=tier,
            range_connections=4,
            concurrent_fragments=6,
            referer=f"{origin}/",
            origin=origin,
        )
        assert mr.host_matches(f"evil{domain}", (domain,)) is False
        sub_pol = mr.get_host_policy(f"https://www.{domain}/sample")
        assert sub_pol.referer == f"{origin}/"
        assert sub_pol.origin == origin

    # yespornplease.sexy stepped down to rc=2 after reproducible HTTP 503 at rc=4
    ypp = mr.get_host_policy("https://www.yespornplease.sexy/video/12345.html")
    assert ypp.tier == "tier2_tube"
    assert ypp.range_connections == 2
    assert ypp.concurrent_fragments == 4
    assert ypp.throttle_backoff_s == 2.0

    # archive.org stays direct_archive with rc=1 even though registered in TIER4_SOCIAL_DOMAINS.
    arch = mr.get_host_policy("https://archive.org/details/sample")
    assert arch.tier == "direct_archive"
    assert arch.range_connections == 1
    assert arch.concurrent_fragments == 2
    assert arch.referer == "https://archive.org/"
    assert mr.is_known_extractor_url("https://archive.org/details/sample") is True
    assert mr.is_known_extractor_url("https://www.dropbox.com/scl/fi/abc123/video.mp4?dl=0") is True


def test_kvs_fallback_domains_list_integrity():
    expected_new = (
        "alphaporno.com",
        "alotporn.com",
        "hdporn.video",
        "hdsex.org",
        "lovehomeporn.com",
        "peekvids.com",
        "playvids.com",
        "tabootube.xxx",
        "theclassicporn.com",
        "zbporn.com",
        "livestreamfails.com",
        "loom.com",
        "megatv.com",
        "teachertube.com",
        "video.lastampa.it",
        "video.sky.it",
        "videolectures.net",
        "winsports.co",
        # Wave 2 additions
        "daftsex.app",
        "fullxcinema.com",
        "gaytube.com",
        "megatube.xxx",
        "shemale6.com",
        "shemalestube.com",
        "strip2.co",
        "zbporn.tv",
    )
    for host in expected_new:
        assert host in ea._KVS_FALLBACK_DOMAINS
        assert host in mr.ALL_EXTRACTOR_DOMAINS
        assert ea.KvsHtml5AdapterIE.suitable(f"https://{host}/video/123/demo")

    for protected in (
        "pervertium.com",
        "squirting.world",
        "camstreams.tv",
        "hdzog.com",
        "vxxx.com",
        "txxx.tube",
        "xhamster1.desi",
        "bravoporn.com",
        "camwhores.art",
        "drive.google.com",
        "iceporn.com",
        "nuvid.tv",
        "javtiful.com",
        "pornlib.com",
        "proporn.com",
        "trannytube.tv",
        "trannytube.net",
    ):
        assert protected not in ea._KVS_FALLBACK_DOMAINS


# ---------------------------------------------------------------------------
# 3. Smart naming suffix stripping for newly observed live suffixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("Thick Latina Face Fucked - Porn Movies - 3Movs", "Thick Latina Face Fucked"),
        ("Sensual Striptease - Alpha Porno", "Sensual Striptease"),
        ("Queen Katerina Threesome | BravoPorn (1)", "Queen Katerina Threesome"),
        ("Marnie Victoria Solo - CamWhores", "Marnie Victoria Solo"),
        ("Great Live Show | Cumlouder.com (1)", "Great Live Show"),
        ("Czech Blonde - HDSex.org (1)", "Czech Blonde"),
        ("Amateur Couple - HomeMoviesTube (1)", "Amateur Couple"),
        ("Lealia Priestess - IcePorn.com", "Lealia Priestess"),
        ("Cute Redhead - PeekVids", "Cute Redhead"),
        ("Double Trouble - Porn00", "Double Trouble"),
        ("Rosie Scene - pornwhite.com", "Rosie Scene"),
        ("Giselle Leon | Sex.com (1)", "Giselle Leon"),
        ("Fake Taxi Scene - Shameless.com", "Fake Taxi Scene"),
        ("First Blowjob Video - Thothub", "First Blowjob Video"),
        ("French Brunette 36666 - vikiporn.com", "French Brunette 36666"),
        ("Cette Milf - Vporno.tv (1)", "Cette Milf"),
        ("Small Tits Blonde | Free HD Porn (1)", "Small Tits Blonde"),
        # Wave 2 social & short-form branding suffixes
        ("Viral Dance Clip | Facebook", "Viral Dance Clip"),
        ("Cool Cat Video on TikTok", "Cool Cat Video"),
        ("Launch Highlight on X", "Launch Highlight"),
        ("Breaking Thread / X", "Breaking Thread"),
        ("Morning Coffee | Instagram", "Morning Coffee"),
        ("Weekend Recap | Threads", "Weekend Recap"),
        ("DIY Origami | Pinterest", "DIY Origami"),
        ("Funny Dog Gif - 9GAG", "Funny Dog Gif"),
        ("Indie Game Devlog - Niconico Video", "Indie Game Devlog"),
        ("Anime Clip - bilibili.tv", "Anime Clip"),
        # Forensic audit leftover branding cleanups
        ("Stunning 4K Sex Videos - Ultra HD Porn at Anysex.com", "Stunning 4K Sex Videos"),
        ("Sample Clip - Ebony 8", "Sample Clip"),
        ("Sample Compilation - fetishshrine.com - Fetish Shrine", "Sample Compilation"),
        ("A Few of My Favorite [Python] Things - InfoQ", "A Few of My Favorite [Python] Things"),
        ("How To Give a Tutorial - LitTV", "How To Give a Tutorial"),
        ("Delightful Clip | PornGem", "Delightful Clip"),
        ("POV Selfie | Thothub.", "POV Selfie"),
        ("TS Scene | xShemale.tv", "TS Scene"),
    ],
)
def test_newly_observed_site_branding_suffix_stripping(raw_title: str, expected: str):
    assert mn.strip_site_branding_suffix(raw_title) == expected


# ---------------------------------------------------------------------------
# 4. Pillar 2: Safe generic KVS/HTML5 post-failure fallback
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(
        self,
        body: bytes,
        *,
        url: str,
        status: int = 200,
        reason: str = "OK",
        headers: dict[str, str] | None = None,
        chunk_size: int = 0,
    ):
        self._buf = io.BytesIO(body)
        self.url = url
        self.status = status
        self.reason = reason
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
        self._chunk_size = chunk_size
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        if self._chunk_size and (n < 0 or n > self._chunk_size):
            n = self._chunk_size
        return self._buf.read(n)

    def close(self) -> None:
        self.closed = True


class _FakeYdl:
    def __init__(self, resp_factory):
        self.params = {"http_headers": {"User-Agent": "TestUA/1.0"}}
        self._resp_factory = resp_factory
        self.requests = []

    def urlopen(self, req):
        self.requests.append(req)
        return self._resp_factory(req)


def test_generic_fallback_extracts_unlisted_kvs_html5_and_mpd():
    html_kvs = (
        '<meta property="og:title" content="Unlisted KVS Video"/>'
        "<script>var flashvars = {"
        "video_url: 'https://cdn.unlisted-tube.example/media/clip_720p.mp4?token=abc', "
        "video_url_text: '720p'"
        "};</script>"
    ).encode()
    resp = _FakeResp(html_kvs, url="https://www.unlisted-tube.example/videos/99/clip/")
    ydl = _FakeYdl(lambda req: resp)

    info = ea.extract_generic_kvs_html5(ydl, "https://unlisted-tube.example/videos/99/clip/")
    assert resp.closed is True
    assert info["extractor"] == "generic:kvs_html5"
    assert info["title"] == "Unlisted KVS Video"
    assert info["http_headers"] == {
        "User-Agent": "TestUA/1.0",
        "Referer": "https://www.unlisted-tube.example/",
        "Origin": "https://www.unlisted-tube.example",
    }
    assert info["formats"][0]["url"] == "https://cdn.unlisted-tube.example/media/clip_720p.mp4?token=abc"
    assert info["formats"][0]["height"] == 720
    assert info["formats"][0]["http_headers"] == info["http_headers"]

    # Also verify HTML5 <video><source> and embedded .mpd DASH manifest regex extraction.
    dash_html = '<title>Dash Sample</title><script>var manifest = "https://cdn.dash.example/live/stream.mpd";</script>'
    dash_parsed = ea.extract_html5_or_kvs_sources(dash_html, "https://dash.example/watch/1")
    assert len(dash_parsed["formats"]) == 1
    assert dash_parsed["formats"][0]["protocol"] == "http_dash_segments"
    assert dash_parsed["formats"][0]["url"] == "https://cdn.dash.example/live/stream.mpd"


def test_generic_fallback_decodes_kvs_function_zero_and_json_ld():
    page_html = (
        '<script type="application/ld+json">'
        '{"@type":"VideoObject","name":"JSON-LD Clip","duration":"PT1M30S",'
        '"contentUrl":"https://cdn.example.org/ld_480p.mp4"}'
        "</script>"
        "<script>var flashvars = {"
        "license_code: '$624178720592748', "
        "video_url: 'function/0/https://cdn.example.org/kvs_1080p.mp4', "
        "video_url_text: '1080p'"
        "};</script>"
    )
    parsed = ea.extract_html5_or_kvs_sources(page_html, "https://example.org/v/1")
    assert parsed["title"] == "JSON-LD Clip"
    assert parsed["duration"] == 90.0
    assert len(parsed["formats"]) == 2
    assert parsed["formats"][-1]["height"] == 1080


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/video",
        "http://10.0.0.5/video",
        "http://172.16.0.1/video",
        "http://192.168.1.10/video",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/video",
        "http://[::ffff:127.0.0.1]/video",
        "http://localhost/video",
        "http://foo.localhost/video",
        "http://metadata.google.internal/",
        "http://service.internal/video",
        "file:///etc/passwd",
        "ftp://example.com/video.mp4",
        "https://user:pass@example.com/video",
    ],
)
def test_generic_fallback_blocks_ssrf_and_invalid_urls(bad_url: str):
    called = []
    ydl = _FakeYdl(lambda req: called.append(req))
    with pytest.raises(PermissionError, match="Destination blocked"):
        ea.extract_generic_kvs_html5(ydl, bad_url)
    assert called == []


def test_generic_fallback_blocks_private_redirect_and_private_media_url():
    # Private redirect target
    redir_resp = _FakeResp(b"<html></html>", url="http://127.0.0.1:8080/internal")
    ydl_redir = _FakeYdl(lambda req: redir_resp)
    with pytest.raises(PermissionError, match="Destination blocked"):
        ea.extract_generic_kvs_html5(ydl_redir, "https://public.example/watch/1")
    assert redir_resp.closed is True

    # Private media URL embedded in public HTML
    evil_html = b'<video><source src="http://169.254.169.254/secret.mp4" type="video/mp4"></video>'
    evil_resp = _FakeResp(evil_html, url="https://public.example/watch/2")
    ydl_evil = _FakeYdl(lambda req: evil_resp)
    with pytest.raises(PermissionError, match="Destination blocked"):
        ea.extract_generic_kvs_html5(ydl_evil, "https://public.example/watch/2")
    assert evil_resp.closed is True


def test_generic_fallback_detects_cloudflare_and_bunnyshield_js_walls():
    # 1. Body-based CF challenge
    cf_resp = _FakeResp(b"<html><title>Just a moment...</title></html>", url="https://cf.example/v/1")
    with pytest.raises(ExtractorError, match="Cloudflare/JS challenge"):
        ea.extract_generic_kvs_html5(_FakeYdl(lambda r: cf_resp), "https://cf.example/v/1")
    assert cf_resp.closed is True

    # 2. Header-only BunnyShield challenge on 200
    bs_resp = _FakeResp(b"<html></html>", url="https://bs.example/v/1", headers={"Content-Type": "text/html", "CDN-Challenge": "true"})
    with pytest.raises(ExtractorError, match="Cloudflare/JS challenge"):
        ea.extract_generic_kvs_html5(_FakeYdl(lambda r: bs_resp), "https://bs.example/v/1")
    assert bs_resp.closed is True

    # 3. HTTP 403 BunnyShield / CF challenge error response
    err_resp = _FakeResp(
        b"<html><script src='/shield-challenge.js'></script></html>",
        url="https://bs403.example/v/1",
        status=403,
        reason="Forbidden",
        headers={"Content-Type": "text/html", "CF-Mitigated": "challenge"},
    )

    def _raise_403(req):
        raise YdlHTTPError(err_resp)

    with pytest.raises(ExtractorError, match="Cloudflare/JS challenge"):
        ea.extract_generic_kvs_html5(_FakeYdl(_raise_403), "https://bs403.example/v/1")
    assert err_resp.closed is True


def test_generic_fallback_enforces_html_size_caps_and_content_type():
    # Oversized Content-Length rejected before body buffering
    cl_resp = _FakeResp(b"x" * 100, url="https://big.example/v/1", headers={"Content-Type": "text/html", "Content-Length": str(ea.MAX_GENERIC_HTML_BYTES + 1)})
    with pytest.raises(ExtractorError, match="maximum allowed HTML size"):
        ea.extract_generic_kvs_html5(_FakeYdl(lambda r: cl_resp), "https://big.example/v/1")
    assert cl_resp.closed is True

    # Streaming body exceeding custom cap rejected during bounded read
    stream_resp = _FakeResp(b"a" * 5000, url="https://stream.example/v/1", chunk_size=1024)
    with pytest.raises(ExtractorError, match="maximum allowed HTML size"):
        ea.extract_generic_kvs_html5(_FakeYdl(lambda r: stream_resp), "https://stream.example/v/1", max_html_bytes=2048)
    assert stream_resp.closed is True

    # Non-HTML Content-Type rejected cleanly
    bin_resp = _FakeResp(b"\x00\x00\x00\x18ftypmp42", url="https://bin.example/v/1", headers={"Content-Type": "application/octet-stream"})
    with pytest.raises(ExtractorError, match="did not return an HTML page"):
        ea.extract_generic_kvs_html5(_FakeYdl(lambda r: bin_resp), "https://bin.example/v/1")
    assert bin_resp.closed is True


def test_generic_fallback_eligibility_and_worker_no_override():
    assert ea.is_generic_fallback_eligible(UnsupportedError("https://unlisted.example/v/1")) is True
    assert ea.is_generic_fallback_eligible(UnsupportedError("https://unlisted.example/george/video-4040")) is True
    assert ea.is_generic_fallback_eligible(UnsupportedError("https://unlisted.example/regional/clip-4291")) is True
    assert ea.is_generic_fallback_eligible(
        DownloadError("ERROR: [generic] Unable to extract flashvars from https://unlisted.example/item-4100/george/")
    ) is True
    assert ea.is_generic_fallback_eligible(DownloadError("ERROR: No video formats found!")) is True
    assert ea.is_generic_fallback_eligible(DownloadError("ERROR: [generic] Unable to extract flashvars")) is True

    for blocked in (
        PermissionError("Destination blocked"),
        DownloadError("ERROR: Live streams are not supported"),
        DownloadError("ERROR: Stream exceeds intake limits"),
        DownloadError("ERROR: Requested format is not available"),
        DownloadError("ERROR: Sign in to confirm you're not a bot"),
        DownloadError("ERROR: HTTP Error 404: Not Found"),
        DownloadError("ERROR: HTTP 404"),
        DownloadError("ERROR: HTTP Error 410: Gone"),
        DownloadError("ERROR: HTTP Error 429: Too Many Requests"),
        DownloadError("ERROR: status 429"),
        DownloadError("ERROR: This video is geo-restricted in your country"),
        DownloadError("ERROR: Video is geoblocked"),
        DownloadError("ERROR: not available in your region"),
        DownloadError("ERROR: Protected by Cloudflare challenge"),
        DownloadError("ERROR: DRM-protected stream"),
    ):
        assert ea.is_generic_fallback_eligible(blocked) is False

    # Worker _run_extract must NOT invoke fallback when a built-in extractor succeeds.
    events = []

    class _WorkingBuiltinDL:
        def __init__(self, opts):
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {
                "id": "abc",
                "title": "Built-in Video",
                "extractor": "YouTube",
                "webpage_url": url,
                "formats": [{"url": "https://cdn.example/ok.mp4", "ext": "mp4"}],
            }

    with (
        patch.object(yw, "emit_event", side_effect=lambda t, p, **kw: events.append((t, p))),
        patch.object(ea, "extract_generic_kvs_html5", side_effect=AssertionError("Must not override builtin")),
    ):
        yw._run_extract(_WorkingBuiltinDL, {"url": "https://www.youtube.com/watch?v=abc"})
    assert events and events[0][0] == "result"
    assert events[0][1]["items"][0]["title"] == "Built-in Video"

    # Worker _run_extract invokes fallback on UnsupportedError and returns extracted result.
    fb_events = []

    class _MissingDL:
        def __init__(self, opts):
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            raise UnsupportedError(url)

        def urlopen(self, req):
            return _FakeResp(
                b'<meta property="og:title" content="Fallback Hit"/><video><source src="https://cdn.unlisted.example/a.mp4" type="video/mp4"></video>',
                url="https://unlisted.example/v/1",
            )

    with patch.object(yw, "emit_event", side_effect=lambda t, p, **kw: fb_events.append((t, p))):
        yw._run_extract(_MissingDL, {"url": "https://unlisted.example/v/1"})
    assert fb_events and fb_events[0][0] == "result"
    assert fb_events[0][1]["extractor"] == "generic:kvs_html5"
    assert fb_events[0][1]["items"][0]["title"] == "Fallback Hit"
    assert fb_events[0][1]["items"][0]["url"] == "https://unlisted.example/v/1"

    # Worker _run_extract surfaces js_wall as DownloadError instead of hiding it.
    class _JsWallDL(_MissingDL):
        def urlopen(self, req):
            return _FakeResp(
                b"<html><title>Establishing a secure connection</title></html>",
                url="https://wall.example/v/1",
                headers={"Content-Type": "text/html", "CDN-Challenge": "true"},
            )

    with pytest.raises(DownloadError, match="Cloudflare/JS challenge"):
        yw._run_extract(_JsWallDL, {"url": "https://wall.example/v/1"})


def test_generic_fallback_run_download_invokes_process_ie_result(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "media.mp4"
    out_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    events = []
    processed = []

    class _DlFallback:
        def __init__(self, opts):
            self.params = opts
            self.recorded_meta = {}
            self.recorded_formats = []
            self.deferred_merge_files = []
            self._download_mode = "http-stream"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def download(self, urls):
            raise UnsupportedError(urls[0])

        def urlopen(self, req):
            return _FakeResp(
                b'<meta property="og:title" content="DL Fallback Hit"/><video><source src="https://cdn.unlisted.example/b.mp4" type="video/mp4"></video>',
                url="https://unlisted.example/v/2",
            )

        def process_ie_result(self, info, download=True):
            assert download is True
            processed.append(info)
            self.recorded_meta = {"id": info["id"], "extractor": info["extractor"], "title": info["title"], "uploader": "", "duration": None, "height": 0}
            self.recorded_formats = [{"format_id": "http-0", "ext": "mp4", "vcodec": "", "acodec": "", "protocol": "https", "height": 0}]
            return info

    with patch.object(yw, "emit_event", side_effect=lambda t, p, **kw: events.append((t, p))):
        yw._run_download(_DlFallback, {"url": "https://unlisted.example/v/2", "height": "best"})

    assert len(processed) == 1
    assert processed[0]["extractor"] == "generic:kvs_html5"
    assert processed[0]["http_headers"]["Referer"] == "https://unlisted.example/"
    assert processed[0]["http_headers"]["Origin"] == "https://unlisted.example"
    assert events and events[0][0] == "result"
    assert events[0][1]["title"] == "DL Fallback Hit"


# ---------------------------------------------------------------------------
# 5. Forensic QA regression tests (preview loops, path heights, SSRF, headers)
# ---------------------------------------------------------------------------


def test_extract_html5_filters_preview_loops_and_ignores_fake_path_heights():
    page_html = (
        '<title>Full HD Video</title>'
        '<video src="https://g0.cdn.example/media/videos/tmb/4602973/4602973.mp4"></video>'
        '<script>'
        'var p1 = "https://cdn.example/25789/preview/3812a2a3934537f23395996dba1e5063.mp4";'
        'var p2 = "https://image-cdn.example/previewclips/2025/04/547715/clips/547715_1.mp4";'
        'var p3 = "https://thumb.example/xc/AB/heat-preview/fh_heatmap_preview_v6.mp4";'
        'var p4 = "https://preview.example/543000/543810/543810_pr640.mp4";'
        'var p5 = "https://cdn.example/storage/2026/12/10/item/preview.mp4";'
        'var p6 = "https://cdn.example/254470/preview_240p.mp4";'
        'var real1 = "https://cdn.example/censored/2026/338599_REBD-788.mp4";'
        'var real2 = {video_url: "https://cdn.example/get_file/28/tok/606000/606293/606293_720.mp4/?v-acctoken=1"};'
        'var hls = "https://cdn.example/stream/1080p/index.m3u8";'
        '</script>'
    )
    parsed = ea.extract_html5_or_kvs_sources(page_html, "https://example.org/videos/1")
    urls = [f["url"] for f in parsed["formats"]]
    # All hover/preview/tmb/heat-preview loops must be dropped.
    assert not any(
        bad in u
        for u in urls
        for bad in ("/tmb/", "/preview/", "/previewclips/", "heat-preview", "preview.example", "preview.mp4", "preview_240p")
    )
    by_url = {f["url"]: f for f in parsed["formats"]}
    # Year `2026` and JAV code `788` must NOT become fake video height.
    assert "height" not in by_url["https://cdn.example/censored/2026/338599_REBD-788.mp4"]
    # Explicit leaf height `_720.mp4` and `1080p` HLS token still parse accurately.
    assert by_url["https://cdn.example/get_file/28/tok/606000/606293/606293_720.mp4/?v-acctoken=1"]["height"] == 720
    assert by_url["https://cdn.example/stream/1080p/index.m3u8"]["height"] == 1080
    assert parsed["formats"][-1]["height"] == 1080


def test_adapter_ssrf_and_scheme_hardening():
    # ChibisafeAlbumIE._parse_api_album must reject non-HTTP(S) and private/loopback URLs.
    ie = ea.ChibisafeAlbumIE.__new__(ea.ChibisafeAlbumIE)
    ie._downloader = None
    payload = {
        "name": "Mixed",
        "files": [
            {"url": "javascript:alert(1).mp4", "name": "evil.mp4"},
            {"url": "file:///etc/passwd.mp4", "name": "file.mp4"},
            {"url": "http://127.0.0.1:8080/internal.mp4", "name": "local.mp4"},
            {"url": "https://cdn.safe.moe/ok_clip.mp4", "name": "ok_clip.mp4"},
        ],
    }
    res = ie._parse_api_album(payload, "safe.moe", "ALB1")
    assert res is not None
    assert [e["url"] for e in res["entries"]] == ["https://cdn.safe.moe/ok_clip.mp4"]

    # _archive_video_attachments must reject protocol-relative // and private IPs, allow uppercase HTTPS.
    post = {
        "file": {"path": "//evil.example/a.mp4", "name": "bad1.mp4"},
        "attachments": [
            {"path": "http://169.254.169.254/latest.mp4", "name": "bad2.mp4"},
            {"server": "HTTPS://n1.coomer.st", "path": "/data/ab/cd/ok.mp4", "name": "ok.mp4"},
        ],
    }
    atts = ea._archive_video_attachments(post, "coomer.st")
    assert [a["url"] for a in atts] == ["HTTPS://n1.coomer.st/data/ab/cd/ok.mp4"]

    # MediaFireIE must raise PermissionError if page injects a private download link.
    mf = ea.MediaFireIE.__new__(ea.MediaFireIE)
    mf._downloader = None
    mf.get_param = lambda k, default=None: {}
    mf._download_webpage = lambda *a, **kw: '<a id="downloadButton" href="http://127.0.0.1/secret.mp4">Download</a>'
    with pytest.raises(PermissionError, match="Destination blocked"):
        mf._real_extract("https://www.mediafire.com/file/abc123def/secret.mp4/file")


def test_worker_forwards_host_policy_referer_and_origin_in_extract_and_download(tmp_path, monkeypatch):
    # Built-in extractor short-video-ID failure is eligible for safe KVS/HTML5 fallback.
    assert ea.is_generic_fallback_eligible(
        DownloadError("ERROR: [PeekVids] BSyLMbN0YCd: Unable to extract short video ID")
    ) is True

    # _run_extract must forward BOTH Referer and Origin from HostPolicy (e.g. hellporno.com).
    seen_extract_opts = []

    class _ExtractDL:
        def __init__(self, opts):
            seen_extract_opts.append(opts)
            self.params = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {
                "id": "hp1",
                "title": "Sample",
                "extractor": "HellPorno",
                "webpage_url": url,
                "formats": [{"url": "https://cdn.example/hp.mp4", "ext": "mp4"}],
            }

    with patch.object(yw, "emit_event"):
        yw._run_extract(_ExtractDL, {"url": "https://hellporno.com/videos/sample-1/"})
    assert seen_extract_opts[0]["http_headers"]["Referer"] == "https://hellporno.com/"
    assert seen_extract_opts[0]["http_headers"]["Origin"] == "https://hellporno.com"

    # _run_download must also forward Origin alongside Referer.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "media.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    seen_dl_opts = []

    class _DlOptsSpy:
        def __init__(self, opts):
            seen_dl_opts.append(opts)
            self.params = opts
            self.recorded_meta = {"id": "hp1", "extractor": "HellPorno", "title": "Sample", "uploader": "", "duration": None, "height": 720}
            self.recorded_formats = [{"format_id": "http-720", "ext": "mp4", "vcodec": "h264", "acodec": "aac", "protocol": "https", "height": 720}]
            self.deferred_merge_files = []
            self._download_mode = "http-stream"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def download(self, urls):
            return 0

    with patch.object(yw, "emit_event"):
        yw._run_download(_DlOptsSpy, {"url": "https://hellporno.com/videos/sample-1/", "height": "best"})
    assert seen_dl_opts[0]["http_headers"]["Referer"] == "https://hellporno.com/"
    assert seen_dl_opts[0]["http_headers"]["Origin"] == "https://hellporno.com"
