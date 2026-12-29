"""100% offline regression suite for Wave 6 Adult 2x Expansion (3,074 domains, Tier 1+2: 625)."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from yt_dlp.utils import ExtractorError

from bot.utils import engine_adapters as ea
from bot.utils import filehost_extractors as fe
from bot.utils import media_naming as mn
from bot.utils import media_registry as mr
from bot.utils import ytdlp_worker as worker

REPO_ROOT = Path(__file__).resolve().parent.parent
_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


# ---------------------------------------------------------------------------
# 1. Pure-stdlib AST + isolated `python3 -I -S` import invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_wave6_pure_stdlib_and_isolated_import(rel_path: str):
    path = REPO_ROOT / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    stdlib = sys.stdlib_module_names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] in stdlib, f"Non-stdlib import {alias.name!r}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert node.module is not None
            assert node.module.split(".", 1)[0] in stdlib, f"Non-stdlib import {node.module!r}"

    mod_name = path.stem
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            (
                "import importlib.util, sys; "
                f"spec = importlib.util.spec_from_file_location({mod_name!r}, {str(path)!r}); "
                "mod = importlib.util.module_from_spec(spec); "
                f"sys.modules[{mod_name!r}] = mod; "
                "spec.loader.exec_module(mod); "
                "print('OK')"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


# ---------------------------------------------------------------------------
# 2. Registry integrity, Wave 6 counts, flat mirrors & strict exclusions
# ---------------------------------------------------------------------------


def test_wave6_registry_disjoint_valid_hostnames_and_counts():
    tiers = {
        "tier1_tube": mr.TIER1_TUBE_DOMAINS,
        "tier2_tube": mr.TIER2_TUBE_DOMAINS,
        "tier3_kvs": mr.TIER3_KVS_DOMAINS,
        "tier4_social": mr.TIER4_SOCIAL_DOMAINS,
        "tier5_filehost": mr.TIER5_FILEHOST_DOMAINS,
    }
    seen: dict[str, str] = {}
    for tier_name, domains in tiers.items():
        assert len(domains) == len(set(domains)), f"Duplicate inside {tier_name}"
        for d in domains:
            assert d == d.lower().strip()
            assert not d.startswith("www.")
            assert _HOSTNAME_RE.match(d), f"Malformed hostname {d!r} in {tier_name}"
            assert d not in seen, f"Duplicate {d!r} across {seen[d]} and {tier_name}"
            seen[d] = tier_name

    assert set(seen) == set(mr.ALL_EXTRACTOR_DOMAINS)
    assert len(mr.ALL_EXTRACTOR_DOMAINS) == 7118
    assert len(mr.TIER1_TUBE_DOMAINS) == 252
    assert len(mr.TIER2_TUBE_DOMAINS) == 2890
    assert len(mr.TIER1_TUBE_DOMAINS) + len(mr.TIER2_TUBE_DOMAINS) == 3142
    assert len(mr.TIER3_KVS_DOMAINS) == 455
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 3238
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 283
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert mr.BALBUMS_DOMAINS == fe.BALBUMS_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31

    # Excluded non-adult SaaS, escort, shock, AI/game, clone, spoof, unsafe, and dead domains stay absent.
    for excluded in (
        "osano.com",
        "redlights.be",
        "sickjunk.com",
        "girlsgonewild.com",
        "vrporn.com",
        "menshealth.com",
        "clips4sale.com",
        "faphouse.com",
        "dreamgf.ai",
        "eroplay.ai",
        "nsfw.tools",
        "secretwaifu.com",
        "theanimalporn.com",
        "dogporn.net",
        "slaveporno.com",
        "brutal-porno.com",
        "bunkr.is",
        "bunkr.lu",
        "bunkr.info",
        "xvideos79.com",
        "tube8.es",
        "tube8.fr",
        "xnxx4.com",
        "xnxx62.com",
        "xnxx90.com",
        "de.pornwhite.com",
        "es.anysex.com",
        "fr.hdsex.org",
    ):
        assert excluded not in mr.ALL_EXTRACTOR_DOMAINS, f"Excluded host {excluded!r} leaked"


def test_wave6_mirror_map_flat_and_official_mirrors():
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        if alias != target:
            assert target not in mr._MIRROR_MAP or mr._MIRROR_MAP[target] == target, (
                f"Chained mirror detected: {alias} -> {target} -> {mr._MIRROR_MAP[target]}"
            )
    assert len(mr._MIRROR_MAP) == 924

    for domain in ("xhamster.best", "xhstream.com"):
        assert mr.canonicalize_mirror_host(domain) == "xhamster.com"
    for domain in ("xnxx105.com", "xnxx107.com", "xnxx111.com", "xnxx116.com"):
        assert mr.canonicalize_mirror_host(domain) == "xnxx.com"
    for domain in ("pornhub.it", "pornhub.live", "pornhub.me", "pornhub.pro", "pornhub.tube", "pornhub.tv"):
        assert mr.canonicalize_mirror_host(domain) == "pornhub.com"
    for domain in ("redtube.cc", "redtube.de", "redtube.es", "redtube.fr", "redtube.it", "redtube.me", "redtube.org", "redtube.pl", "redtube.pro", "redtube.tube", "redtube.tv", "redtube.vip"):
        assert mr.canonicalize_mirror_host(domain) == "redtube.com"
    assert mr.canonicalize_mirror_host("youporn.tube") == "youporn.com"
    for domain in ("tube8.cc", "tube8.it", "tube8.org", "tube8.tube"):
        assert mr.canonicalize_mirror_host(domain) == "tube8.com"
    assert mr.canonicalize_mirror_host("okxxx1.com") == "ok.xxx"
    assert mr.canonicalize_mirror_host("perfektdamen.co") == "perfectgirls.xxx"
    assert mr.canonicalize_mirror_host("sexvid.pro") == "sexvid.xxx"
    assert mr.canonicalize_mirror_host("pornid.tv") == "pornid.xxx"


# ---------------------------------------------------------------------------
# 3. Track 1: Upgraded KVS, FluidPlayer, JWPlayer, Video.js, Plyr & JSON-LD
# ---------------------------------------------------------------------------


def test_wave6_kvs_decoder_variable_get_file_offset():
    lc = "$1234567890123456"
    obf_std = "function/0/https://cdn.example.org/get_file/1/0123456789abcdef0123456789abcdef/100/100/100_720p.mp4?rnd=42"
    obf_prefixed = "function/0/https://cdn.example.org/videos/get_file/1/0123456789abcdef0123456789abcdef/100/100/100_720p.mp4?rnd=42"
    dec_std = ea._kvs_decode_stdlib(obf_std, lc)
    dec_prefixed = ea._kvs_decode_stdlib(obf_prefixed, lc)
    assert dec_std.endswith("?rnd=42")
    assert dec_prefixed.endswith("?rnd=42")
    assert dec_std.split("/get_file/1/")[1] == dec_prefixed.split("/get_file/1/")[1]


def test_wave6_fluid_jw_videojs_plyr_jsonld_and_ad_skip():
    page_html = """
    <html>
    <head>
      <title>Wave 6 Feature</title>
      <meta property="og:video:secure_url" content="https://cdn.example.org/og_360p.mp4" />
      <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "VideoObject",
        "name": "Wave 6 LD",
        "encoding": [
          {"@type": "MediaObject", "contentUrl": "https://cdn.example.org/ld_enc.mp4", "height": 540, "encodingFormat": "video/mp4"}
        ]
      }
      </script>
    </head>
    <body>
      <video data-options='{"sources":[{"src":"https://cdn.example.org/plyr_opt.mp4","size":480,"type":"video/mp4"}]}'>
        <source src="https://cdn.example.org/fluid/main_no_label.mp4" data-fluid-hd type="video/mp4" />
        <source src="https://cdn.example.org/fluid/ad_preview.mp4" data-preview="1" type="video/mp4" />
      </video>
      <script>
        kt_player('kt_player', 'kt_player.swf', {
          license_code: '$1234567890123456',
          video_url: 'https://cdn.example.org/kvs/full_video.mp4',
          video_url_text: '720p',
          video_alt_url4: 'https://cdn.example.org/kvs/ultra.mp4',
          video_alt_url4_text: '1080p HD'
        });
        fluidPlayer('my-video', {
          vastOptions: {
            adList: [{roll: 'preRoll', vastTag: 'https://ads.example.org/vast/preroll.mp4'}]
          },
          layoutControls: {
            sources: [{src: 'https://cdn.example.org/fluid/js_hd.mp4', label: '720p'}]
          }
        });
        jwplayer('player').setup({
          advertising: {
            client: 'vast',
            tag: 'https://cdn.example.org/vast/midroll.mp4'
          },
          sources: [{file: 'https://cdn.example.org/jw/stream.m3u8', label: '720p'}]
        });
        videojs('vjs', {
          sources: [{src: 'https://cdn.example.org/vjs/alt.webm', res: '480p'}]
        });
      </script>
    </body>
    </html>
    """
    parsed = ea.extract_html5_or_kvs_sources(page_html, "https://example.org/video/99")
    urls = [f["url"] for f in parsed["formats"]]
    assert not any("vast" in u or "preroll" in u or "midroll" in u or "ad_preview" in u for u in urls)
    assert "https://cdn.example.org/ld_enc.mp4" in urls
    assert "https://cdn.example.org/plyr_opt.mp4" in urls
    assert "https://cdn.example.org/fluid/main_no_label.mp4" in urls
    assert "https://cdn.example.org/fluid/js_hd.mp4" in urls
    assert "https://cdn.example.org/jw/stream.m3u8" in urls
    assert "https://cdn.example.org/vjs/alt.webm" in urls
    assert parsed["formats"][-1]["url"] == "https://cdn.example.org/kvs/ultra.mp4"
    assert parsed["formats"][-1]["height"] == 1080


def test_wave6_trailer_paywall_and_js_wall_guards():
    # Preview-only page raises preview/trailer error instead of returning teaser clip.
    preview_html = """
    <html><body>
      <video><source src="https://cdn.faphouse.com/trailer/12345_preview.mp4" type="video/mp4" /></video>
    </body></html>
    """
    extracted, ssrf, saw_preview_only = ea._extract_html5_or_kvs_detail(preview_html, "https://example.org/v/1")
    assert extracted["formats"] == []
    assert ssrf is None
    assert saw_preview_only is True
    with pytest.raises(ExtractorError, match="preview/trailer"):
        ea._check_login_or_paywall(preview_html, "example.org", saw_preview_only=saw_preview_only)

    # Paywall / login stub classified cleanly as cookie_required.
    paywall_html = "<html><body><p>Watch full video on FapHouse to continue.</p></body></html>"
    with pytest.raises(ExtractorError, match="paywall") as exc_info:
        ea._check_login_or_paywall(paywall_html, "example.org", saw_preview_only=False)
    assert mr.classify_media_error(str(exc_info.value))["category"] == "cookie_required"

    # DDoS-Guard and Turnstile walls emit js_wall category.
    with pytest.raises(ExtractorError, match="DDoS-Guard"):
        ea._check_js_wall("<html><title>DDoS-Guard</title></html>", "example.org", headers={"Server": "ddos-guard"})
    with pytest.raises(ExtractorError, match="Cloudflare/JS"):
        ea._check_js_wall("<div class='cf-turnstile'>Verify you are human</div>", "example.org")
    assert mr.classify_media_error("Verify you are human (Turnstile)")["category"] == "js_wall"
    assert mr.classify_media_error("returned only a preview/trailer clip")["category"] == "non_video"


# ---------------------------------------------------------------------------
# 4. Header overrides, O(labels) suitable(), naming & live-stream worker guard
# ---------------------------------------------------------------------------


def test_wave6_kvs_fallback_and_header_policies():
    assert len(ea._KVS_FALLBACK_DOMAINS) == 3087
    assert len(mr._REQUIRED_REFERER_POLICIES) == 116
    assert "pornwereld.com" in ea._NO_REFERER_DOMAINS
    assert "zenporn.com" in ea._NO_REFERER_DOMAINS

    assert ea.KvsHtml5AdapterIE.suitable("https://www.letsporn.com/video/123/test")
    assert ea.KvsHtml5AdapterIE.suitable("https://ok.xxx/video/123/")
    assert not ea.KvsHtml5AdapterIE.suitable("https://evil-letsporn.com/video/123/")
    assert not ea.KvsHtml5AdapterIE.suitable("https://letsporn.com/")

    # Referer-forbidden host omits Referer in both KvsHtml5AdapterIE and HostPolicy.
    pw_pol = mr.get_host_policy("https://pornwereld.com/video/42")
    assert pw_pol.tier == "tier2_tube"
    assert pw_pol.referer is None
    assert pw_pol.origin is None

    ie = ea.KvsHtml5AdapterIE()
    ie.set_downloader(SimpleNamespace(params={"http_headers": {}}))
    ie._download_webpage = lambda *a, **kw: '<video><source src="https://cdn.example.org/full_720p.mp4" type="video/mp4"/></video>'
    info = ie._real_extract("https://pornwereld.com/video/42")
    assert "Referer" not in info["http_headers"]

    # Referer-required HTTP hosts
    for url, expected_origin in (
        ("https://www.tubewolf.com/video/1", "https://www.tubewolf.com"),
        ("https://xcum.com/videos/1", "https://xcum.com"),
        ("https://www.sexetag.com/video/1", "https://www.sexetag.com"),
        ("https://www.vrpornseek.com/video/1", "https://www.vrpornseek.com"),
        ("https://porndd.com/video/1", "https://porndd.com"),
        ("https://www.xtoks.com/video/1", "https://www.xtoks.com"),
    ):
        pol = mr.get_host_policy(url)
        assert pol.referer == f"{expected_origin}/"
        assert pol.origin == expected_origin

    # Referer-required HLS hosts stay capped safely at rc<=2, cf<=4.
    for url, expected_origin in (
        ("https://filmepornonline.org/video/1", "https://filmepornonline.org"),
        ("https://pornobrand.com/video/1", "https://pornobrand.com"),
    ):
        pol = mr.get_host_policy(url)
        assert pol.referer == f"{expected_origin}/"
        assert pol.origin == expected_origin
        assert pol.range_connections <= 2
        assert pol.concurrent_fragments <= 4


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("Scene Title - Ok.xxx", "Scene Title"),
        ("Scene Title | LetsPorn.com", "Scene Title"),
        ("Scene Title - XGroovy", "Scene Title"),
        ("Scene Title | TubeWolf.com", "Scene Title"),
        ("Scene Title - PornWereld.com", "Scene Title"),
        ("Scene Title | Hentai-Moon.com", "Scene Title"),
        ("Scene Title - ZZCartoon.com", "Scene Title"),
        ("Scene Title | GayPorno.fm", "Scene Title"),
        ("Scene Title - DraftSex.porn", "Scene Title"),
        ("Scene Title | SexVid.xxx", "Scene Title"),
    ],
)
def test_wave6_site_naming_hygiene(raw_title: str, expected: str):
    assert mn.strip_site_branding_suffix(raw_title) == expected


def test_wave6_worker_blocks_upcoming_and_live_requested_formats():
    class StubRedirect:
        def redirect_request(self, *args, **kwargs):
            return None

    class StubBase:
        def __init__(self, params=None):
            self.params = params or {}

        def dl(self, name, info, subtitle=False, test=False):
            return True

        def process_info(self, info):
            return info

    Guarded = worker._make_guarded_cls(StubRedirect, object, StubBase, height_cap=None, mode="download")
    dl = Guarded({})
    with pytest.raises(ValueError, match="Live"):
        dl.process_info({"id": "u1", "live_status": "is_upcoming", "url": "https://cdn.example.org/u.m3u8"})
    with pytest.raises(ValueError, match="Live"):
        dl.dl("media.mp4", {"id": "u2", "live_status": "is_upcoming", "protocol": "m3u8_native"})
    with pytest.raises(ValueError, match="Live"):
        dl.process_info({
            "id": "u3",
            "requested_formats": [
                {"format_id": "v", "is_live": True, "url": "https://cdn.example.org/v.m3u8"},
            ],
        })


def test_wave6_lookup_performance_sanity():
    sample_urls = [
        "https://www.pornhub.com/view_video.php?viewkey=abc",
        "https://www.xvideos.com/video.abc/demo",
        "https://tubewolf.com/video/123",
        "https://pornwereld.com/video/42",
        "https://filmepornonline.org/video/1",
        "https://bunkr.cr/f/abc",
        "https://unlisted.example.org/watch/1",
    ]
    n_iters = 5000
    t0 = time.perf_counter()
    for i in range(n_iters):
        mr.get_host_policy(sample_urls[i % len(sample_urls)])
    gp_us = (time.perf_counter() - t0) * 1e6 / n_iters
    assert gp_us < 25.0, f"get_host_policy regression: {gp_us:.2f} µs/call"
