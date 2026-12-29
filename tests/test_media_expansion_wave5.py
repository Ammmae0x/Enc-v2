"""100% offline regression suite for Wave 5 Deep Expansion (2,752 domains, generic players, live safety)."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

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
# 1. Pure-stdlib AST + isolated `python3 -I -S` loader invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_wave5_pure_stdlib_and_isolated_import(rel_path: str):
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
# 2. Registry integrity, Wave 5 counts, mirrors, Bunkr sync & exclusions
# ---------------------------------------------------------------------------


def test_wave5_registry_disjoint_valid_hostnames_and_counts():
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
    assert len(mr.TIER3_KVS_DOMAINS) == 455
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 3238
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 283
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert mr.BALBUMS_DOMAINS == fe.BALBUMS_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31

    # Forensically rejected JS-wall, spoof, trailer, login, affiliate-redirect, and dead hosts stay absent
    for excluded in (
        "fapster.xxx",
        "bunkr.to",
        "bunkrr.io",
        "bunkrrr.ac",
        "bunkr.space",
        "balbums.online",
        "balbums.org",
        "filester.app",
        "kemono.ac",
        "coomer.cc",
        "coomer.me",
        "thothub.fun",
        "vxxx.tv",
        "flyflv.com",
        "pornsauce.com",
        "hentaihaven.red",
        "manyvids.tv",
        "x-art.com",
        "shemaletubevideos.com",
        "pornheed.com",
        "pornbaze.com",
        "hdporntubes.com",
        "tube8.es",
        "tube8.fr",
        "xvideos79.com",
        "bongacams.com",
        "camsoda.com",
        "livejasmin.com",
        "dlive.tv",
        "twitcasting.tv",
        "flextv.co.kr",
        "pinterest.se",
    ):
        assert excluded not in mr.ALL_EXTRACTOR_DOMAINS, f"Excluded host {excluded!r} leaked into registry"


def test_wave5_mirror_map_flat_and_filehost_sync():
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        if alias != target:
            assert target not in mr._MIRROR_MAP or mr._MIRROR_MAP[target] == target, (
                f"Chained mirror detected: {alias} -> {target} -> {mr._MIRROR_MAP[target]}"
            )
    assert len(mr._MIRROR_MAP) == 924

    for domain in ("xhaccess.com", "xhamster.me", "xhamster.org"):
        assert mr.canonicalize_mirror_host(domain) == "xhamster.com"
    for domain in ("xnxx.health", "xnxx100.com", "xnxx101.com", "xnxx103.com", "xnxx104.com"):
        assert mr.canonicalize_mirror_host(domain) == "xnxx.com"
    for domain in ("xvideos91.com", "xvideos92.com"):
        assert mr.canonicalize_mirror_host(domain) == "xvideos.com"
    for domain in ("camwhores.adult", "camwhores.bz", "camwhores.id", "camwhoresbay.porn", "camwhoresbay.sex"):
        assert mr.canonicalize_mirror_host(domain) == "camwhores.tv"
    assert mr.canonicalize_mirror_host("thothub.tube") == "thothub.to"
    assert mr.canonicalize_mirror_host("vimeopro.com") == "vimeo.com"
    assert mr.canonicalize_mirror_host("sooplive.co.kr") == "sooplive.com"

    for domain in ("pinterest.de", "pinterest.fr", "pinterest.co.uk", "pinterest.jp", "pinterest.co.in", "pinterest.com.au"):
        assert mr.canonicalize_mirror_host(domain) == "pinterest.com"
        assert mr.dedup_url_key(f"https://{domain}/pin/123456/") == mr.dedup_url_key(
            "https://www.pinterest.com/pin/123456/"
        )

    for domain in ("filester.gg", "filester.sh"):
        assert domain in mr.FILESTER_DOMAINS
        assert mr.canonicalize_mirror_host(domain) == "filester.si"
        assert fe.FilesterIE.suitable(f"https://{domain}/d/abc123")
        pol = mr.get_host_policy(f"https://{domain}/d/abc123")
        assert pol.tier == "tier5_filester"
        assert pol.origin == f"https://{domain}"

    assert "pixeldrain.dev" in mr.PIXELDRAIN_DOMAINS
    assert "pixeldrain.dev" in ea._PIXELDRAIN_DOMAINS
    assert mr.canonicalize_mirror_host("pixeldrain.dev") == "pixeldrain.com"
    assert ea.PixeldrainIE.suitable("https://pixeldrain.dev/u/abc123")
    assert ea.PixeldrainListIE.suitable("https://pixeldrain.dev/l/list123")


# ---------------------------------------------------------------------------
# 3. Track A.1: Upgraded generic KVS/HTML5/player configs, preview & SSRF guards
# ---------------------------------------------------------------------------


def test_wave5_stdlib_kvs_decoder_matches_ytdlp():
    from yt_dlp.extractor.generic import GenericIE

    lc = "$1234567890123456"
    obf = "function/0/https://cdn.example.org/get_file/1/0123456789abcdef0123456789abcdef/100/100/100_720p.mp4"
    expected = GenericIE._kvs_get_real_url(obf, lc)
    assert ea._kvs_decode_stdlib(obf, lc) == expected
    assert ea.decode_kvs_url(obf, lc) == expected
    # Malformed license codes fail closed to un-obfuscated path without crashing.
    assert ea._kvs_decode_stdlib(obf, "bad") == obf[len("function/0/") :]


def test_wave5_generic_player_extraction_configs_and_ranking():
    page_html = """
    <html>
    <head>
      <title>Sample Full Feature</title>
      <meta property="og:video" content="https://cdn.example.org/fallback_360p.mp4" />
      <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "VideoObject",
        "name": "LD Feature",
        "thumbnailUrl": ["https://cdn.example.org/thumb.jpg"],
        "duration": "PT4M15S",
        "embedUrl": "https://cdn.example.org/embed/direct_480p.mp4"
      }
      </script>
    </head>
    <body>
      <video data-setup='{"sources":[{"src":"https://cdn.example.org/vjs/stream_a.mp4","type":"video/mp4","res":"540p"}]}'>
        <source src="https://cdn.example.org/plyr/clip.mp4" size="720" type="video/mp4" />
        <source src="https://cdn.example.org/bad/trailer_720p.mp4" size="720" type="video/mp4" />
        <source src="http://127.0.0.1/internal.mp4" size="2160" type="video/mp4" />
        <source src="http://169.254.169.254/meta.mp4" size="2160" type="video/mp4" />
        <source src="https://user:pass@cdn.example.org/secret.mp4" size="2160" type="video/mp4" />
      </video>
      <script>
        var flashvars = {
          video_url: 'https://cdn.example.org/trailer/teaser.mp4',
          video_alt_url3: 'https://cdn.example.org/kvs/main_hd.mp4',
          video_alt_url3_text: '1080p HD'
        };
        var jwCfg = {
          sources: [{file: "https:\\/\\/cdn.example.org\\/jw\\/alt_video.webm", label: "720p"}]
        };
      </script>
    </body>
    </html>
    """
    parsed = ea.extract_html5_or_kvs_sources(page_html, "https://example.org/videos/42")
    urls = [f["url"] for f in parsed["formats"]]

    # Trailer/teaser/preview URLs rejected across ALL source ranks (including KVS rank 3).
    assert not any("trailer" in u or "teaser" in u for u in urls)
    # SSRF / credentialed URLs dropped strictly inside extract_html5_or_kvs_sources.
    assert not any("127.0.0.1" in u or "169.254.169.254" in u or "user:pass" in u for u in urls)

    assert parsed["thumbnail"] == "https://cdn.example.org/thumb.jpg"
    assert parsed["duration"] == 255.0

    by_url = {f["url"]: f for f in parsed["formats"]}
    assert by_url["https://cdn.example.org/embed/direct_480p.mp4"]["height"] == 480
    assert by_url["https://cdn.example.org/vjs/stream_a.mp4"]["height"] == 540
    assert by_url["https://cdn.example.org/plyr/clip.mp4"]["height"] == 720
    assert by_url["https://cdn.example.org/jw/alt_video.webm"]["height"] == 720
    assert by_url["https://cdn.example.org/kvs/main_hd.mp4"]["height"] == 1080
    # Highest real KVS/HTML5 source wins.
    assert parsed["formats"][-1]["url"] == "https://cdn.example.org/kvs/main_hd.mp4"


def test_wave5_kvs_fallback_and_required_referer_domains():
    assert len(ea._KVS_FALLBACK_DOMAINS) == 3087
    for host in ("daftsex.porn", "hornyfap.com", "pornorama.com", "xdporn.com"):
        assert host in ea._KVS_FALLBACK_DOMAINS
        assert host in mr.ALL_EXTRACTOR_DOMAINS
        assert ea.KvsHtml5AdapterIE.suitable(f"https://{host}/video/123/sample")

    assert len(mr._REQUIRED_REFERER_POLICIES) == 116
    xd = mr.get_host_policy("https://xdporn.com/video/11727-sample")
    assert xd.tier == "tier2_tube"
    assert xd.referer == "https://xdporn.com/"
    assert xd.origin == "https://xdporn.com"
    assert xd.range_connections <= 2
    assert xd.concurrent_fragments <= 4

    xp = mr.get_host_policy("https://www.xporntv.com/video/101095/sample/")
    assert xp.tier == "tier2_tube"
    assert xp.referer == "https://www.xporntv.com/"
    assert xp.origin == "https://www.xporntv.com"


# ---------------------------------------------------------------------------
# 4. Track B: Social naming hygiene & Wave 5 site-branding suffixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("@alice on X: Amazing goal highlight", "Amazing goal highlight"),
        ("creator_1 on TikTok: Morning coffee routine - TikTok", "Morning coffee routine"),
        ("video by @bob: Quick repair tip | Vimeo", "Quick repair tip"),
        # Preserve boilerplate when no real title follows the colon.
        ("@alice on X:", "@alice on X:"),
        ("@alice on X: hi", "@alice on X: hi"),
        ("Sample Scene | HeavyFetish", "Sample Scene"),
        ("Clip Example - PORNDROIDS.COM (1)", "Clip Example"),
        ("Animated Clip | Rule34 Tube", "Animated Clip"),
        ("Match VOD - SOOP Live", "Match VOD"),
        ("Stream VOD | CHZZK", "Stream VOD"),
        ("Art Session - Picarto.tv", "Art Session"),
        ("Public Post | Mastodon.social", "Public Post"),
        ("Demo Clip - VRSmash.com", "Demo Clip"),
    ],
)
def test_wave5_social_and_site_naming_hygiene(raw_title: str, expected: str):
    assert mn.strip_site_branding_suffix(raw_title) == expected


def test_wave5_sanitize_title_stem_strips_leading_social_prefix_before_colon():
    assert mn.sanitize_title_stem("@alice on X: Amazing goal highlight") == "Amazing goal highlight"


# ---------------------------------------------------------------------------
# 5. Track D: Live/VOD/Cam HLS safe concurrency & bounded live-capture guard
# ---------------------------------------------------------------------------


def test_wave5_live_and_cam_hls_policies_use_shared_singletons():
    gen_hosts = (
        "https://www.twitch.tv/summit1g",
        "https://kick.com/xqc",
        "https://chzzk.naver.com/live/abc",
        "https://picarto.tv/demo",
        "https://play.sooplive.co.kr/user/123",
        "https://sooplive.com/user",
        "https://watch.owncast.online/",
        "https://vkplay.live/demo",
    )
    for url in gen_hosts:
        pol = mr.get_host_policy(url)
        assert pol is mr._LIVE_VOD_HLS_POLICY
        assert pol.range_connections <= 2
        assert pol.concurrent_fragments <= 4

    cam_pol = mr.get_host_policy("https://www.cam4.com/demo")
    assert cam_pol is mr._ADULT_CAM_HLS_POLICY
    assert cam_pol.tier == "tier2_tube"
    assert cam_pol.range_connections <= 2
    assert cam_pol.concurrent_fragments <= 4


def test_wave5_guarded_dl_blocks_live_streams_and_live_status():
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
        dl.process_info({"id": "l1", "is_live": True, "url": "https://cdn.example.org/l.m3u8"})
    with pytest.raises(ValueError, match="Live"):
        dl.process_info({"id": "l2", "live_status": "is_live", "url": "https://cdn.example.org/l.m3u8"})
    with pytest.raises(ValueError, match="Live"):
        dl.dl("media.mp4", {"id": "l3", "is_live": True, "protocol": "m3u8_native"})
    with pytest.raises(ValueError, match="Live"):
        dl.dl("media.mp4", {"id": "l4", "live_status": "is_live", "protocol": "m3u8_native"})
    # Non-live VOD / post_live recording remains allowed.
    assert dl.dl("media.mp4", {"id": "v1", "is_live": False, "live_status": "was_live", "protocol": "m3u8_native"}) is True


# ---------------------------------------------------------------------------
# 6. O(1) lookup latency sanity check at 2,752 domains
# ---------------------------------------------------------------------------


def test_wave5_lookup_performance_sanity():
    sample_urls = [
        "https://www.xvideos.com/video.abc/demo",
        "https://www.twitch.tv/summit1g",
        "https://www.cam4.com/demo",
        "https://xdporn.com/video/11727-sample",
        "https://filester.gg/d/abc123",
        "https://pixeldrain.dev/u/abc123",
        "https://unlisted.example.org/watch/1",
    ]
    n_iters = 5000
    t0 = time.perf_counter()
    for i in range(n_iters):
        mr.get_host_policy(sample_urls[i % len(sample_urls)])
    gp_us = (time.perf_counter() - t0) * 1e6 / n_iters
    # Strict <= 6 µs/call verified in standalone micro-benchmark; keep CI-safe bound here.
    assert gp_us < 25.0, f"get_host_policy regression: {gp_us:.2f} µs/call"
