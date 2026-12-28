"""100% offline regression suite for Wave 8a Filehosts, Embeds & Engine Unlocks."""

from __future__ import annotations

import ast
import base64
import json
import re
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.utils import engine_adapters as ea
from bot.utils import filehost_extractors as fe
from bot.utils import media_naming as mn
from bot.utils import media_registry as mr

REPO_ROOT = Path(__file__).resolve().parent.parent
_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


# ---------------------------------------------------------------------------
# 1. Pure-stdlib, isolated import & zero eval/exec/compile/__import__ AST check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_wave8a_pure_stdlib_and_isolated_import(rel_path: str):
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

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            (
                "import importlib.util, sys; "
                f"s = importlib.util.spec_from_file_location({path.stem!r}, {str(path)!r}); "
                "m = importlib.util.module_from_spec(s); "
                "sys.modules[s.name] = m; "
                "s.loader.exec_module(m); "
                "print('OK')"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated import failed for {rel_path}: {proc.stderr}"
    assert proc.stdout.strip() == "OK"


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/engine_adapters.py",
        "bot/utils/filehost_extractors.py",
    ],
)
def test_wave8a_no_eval_exec_compile_or_dunder_import(rel_path: str):
    path = REPO_ROOT / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = {"eval", "exec", "compile", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden, (
                f"Forbidden call {node.func.id}() at {rel_path}:{node.lineno}"
            )


# ---------------------------------------------------------------------------
# 2. Tier 5 registry expansion, mirror integrity, policies & naming
# ---------------------------------------------------------------------------


def test_wave8a_registry_counts_disjoint_and_valid():
    tiers = {
        "tier1": mr.TIER1_TUBE_DOMAINS,
        "tier2": mr.TIER2_TUBE_DOMAINS,
        "tier3": mr.TIER3_KVS_DOMAINS,
        "tier4": mr.TIER4_SOCIAL_DOMAINS,
        "tier5": mr.TIER5_FILEHOST_DOMAINS,
    }
    seen: dict[str, str] = {}
    for tier_name, doms in tiers.items():
        for d in doms:
            assert d == d.lower()
            assert not d.startswith("www.")
            assert _HOSTNAME_RE.match(d), f"Invalid hostname {d!r} in {tier_name}"
            assert d not in seen, f"Duplicate domain {d!r} in {seen[d]} and {tier_name}"
            seen[d] = tier_name

    assert set(seen) == set(mr.ALL_EXTRACTOR_DOMAINS)
    assert len(mr.ALL_EXTRACTOR_DOMAINS) == 3865
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 146
    assert len(mr.TIER5_FILEHOST_DOMAINS) >= 140
    assert len(mr.WAVE8A_PEERTUBE_DOMAINS) == 57
    assert len(mr.WAVE8A_OWNCAST_DOMAINS) == 8
    assert len(mr.WAVE8A_MEDIACMS_DOMAINS) == 6
    assert len(mr.WAVE8A_CLIP_AND_OPEN_VIDEO_DOMAINS) == 20
    assert set(mr.BUNKR_DOMAINS) == set(fe.BUNKR_DOMAINS)
    assert len(ea._KVS_FALLBACK_DOMAINS) == 1053
    assert len(mr._REQUIRED_REFERER_POLICIES) == 73

    # Excluded unsafe/adult/spam/dead/test-excluded domains must stay absent.
    for excluded in (
        "s.vnshow.vip",
        "s1.vnchich.vip",
        "vn.zohup.net",
        "vnshow.top",
        "hypnotube.shinymetal.app",
        "cdn01.tilvids.com",
        "tube.gayfr.online",
        "video.greenmycity.eu",
        "video.bb-content.media",
        "nicecrew.tv",
        "peertube-docker.cpy.re",
        "bunkr.su",
        "bunkrrr.si",
        "bunkrr.cr",
        "bunkr.st",
        "bunkrr.org",
        "pixeldrain.co",
        "filechan.org",
        "vgembed.com",
    ):
        assert excluded not in mr.ALL_EXTRACTOR_DOMAINS, f"Excluded domain {excluded!r} present"

    for h in (
        "videos.cern.ch",
        "images.nasa.gov",
        "dubz.co",
        "dubz.link",
        "dubz.live",
        "brighteon.com",
        "demo.mediacms.io",
        "mediacms.preyer.net",
        "video.ktu.lt",
        "media.huettinger.de",
        "mediathek-sh.de",
        "media.uvt.tn",
        "peertube.devol.it",
        "wirtube.de",
        "videos.wirtube.de",
        "samplelib.com",
        "download.samplelib.com",
    ):
        assert h in mr.TIER5_FILEHOST_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/video/1") == "tier5_filehost"


def test_wave8a_mirror_map_flat_and_canonicalizes():
    assert len(mr._MIRROR_MAP) == 322
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS
        assert target in mr.ALL_EXTRACTOR_DOMAINS
        chained = mr._MIRROR_MAP.get(target)
        assert chained is None or chained == target, (
            f"Mirror chain detected: {alias} -> {target} -> {chained}"
        )

    assert mr._MIRROR_MAP["dubz.link"] == "dubz.co"
    assert mr._MIRROR_MAP["dubz.live"] == "dubz.co"
    assert mr._MIRROR_MAP["download.samplelib.com"] == "samplelib.com"
    assert mr._MIRROR_MAP["peertube.devol.it"] == "peertube.uno"
    assert mr._MIRROR_MAP["videos.wirtube.de"] == "wirtube.de"
    for alias, target in (
        ("dubz.link", "dubz.co"),
        ("dubz.live", "dubz.co"),
        ("download.samplelib.com", "samplelib.com"),
        ("peertube.devol.it", "peertube.uno"),
        ("videos.wirtube.de", "wirtube.de"),
    ):
        assert mr.canonicalize_mirror_host(alias) == target
    assert mr.canonicalize_dedup_url("https://dubz.link/c/cb3e74") == mr.canonicalize_dedup_url(
        "https://dubz.co/c/cb3e74"
    )
    assert mr.canonicalize_dedup_url("https://dubz.live/c/cb3e74") == mr.canonicalize_dedup_url(
        "https://dubz.co/c/cb3e74"
    )


def test_wave8a_hls_policies_and_lookup_latency():
    for dom in (*mr.WAVE8A_OWNCAST_DOMAINS, "brighteon.com"):
        pol = mr.get_host_policy(f"https://{dom}/hls/stream.m3u8")
        assert pol.tier == "tier5_filehost"
        assert pol.range_connections == 2
        assert pol.concurrent_fragments == 4
        assert pol.throttle_backoff_s == 2.0

    # Quick latency sanity check matching earlier waves (< 25 us/call on average).
    t0 = time.perf_counter()
    for _ in range(2000):
        mr.get_host_policy("https://tv.theindiebeat.fm/hls/stream.m3u8")
        mr.get_host_policy("https://videos.cern.ch/record/3026651")
    elapsed_us = (time.perf_counter() - t0) * 1e6 / 4000
    assert elapsed_us < 25.0, f"get_host_policy too slow: {elapsed_us:.2f} us/call"


def test_wave8a_naming_suffix_strips():
    assert mn.strip_site_branding_suffix("Sample Clip - Dubz.co") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Space Launch | Brighteon.com") == "Space Launch"
    assert mn.strip_site_branding_suffix("Museum Tour - MediaCMS.io") == "Museum Tour"
    assert mn.strip_site_branding_suffix("Local Broadcast - Mediathek-SH.de") == "Local Broadcast"
    assert mn.strip_site_branding_suffix("Freidenker Talk | WirTube.de") == "Freidenker Talk"


# ---------------------------------------------------------------------------
# 3. Track 1 — SPA JSON-state, JSON-LD embedUrl, player & obfuscation unlocks
# ---------------------------------------------------------------------------


def test_track1_next_data_nuxt_initial_state_and_json_ld_embed():
    next_payload = {
        "props": {
            "pageProps": {
                "title": "Next Launch Film",
                "video": {
                    "contentUrl": "https://cdn.example.com/media/launch_720p.mp4",
                    "fileSizeBytes": 2_500_000,
                },
                "advertising": {
                    "contentUrl": "https://cdn.example.com/ads/preroll.mp4",
                },
                "decoy": {
                    "contentUrl": "https://cdn.example.com/media/tiny.mp4",
                    "fileSizeBytes": 120_000,
                },
            }
        }
    }
    html_next = (
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>'
    )
    res_next = ea.extract_html5_or_kvs_sources(html_next, "https://example.com/watch/1")
    urls_next = [f["url"] for f in res_next["formats"]]
    assert "https://cdn.example.com/media/launch_720p.mp4" in urls_next
    assert "https://cdn.example.com/ads/preroll.mp4" not in urls_next
    assert "https://cdn.example.com/media/tiny.mp4" not in urls_next

    html_nuxt = (
        "<script>window.__NUXT__ = {\"stream\": {\"hlsUrl\": \"https://cdn.example.com/live/master.m3u8\"}};</script>"
    )
    res_nuxt = ea.extract_html5_or_kvs_sources(html_nuxt, "https://example.com/watch/2")
    assert any(f["url"] == "https://cdn.example.com/live/master.m3u8" for f in res_nuxt["formats"])

    html_init = (
        "<script>window.__INITIAL_STATE__ = {\"player\": {\"mp4\": \"https://cdn.example.com/v/init_1080p.mp4\"}};</script>"
    )
    res_init = ea.extract_html5_or_kvs_sources(html_init, "https://example.com/watch/3")
    assert any(f["url"] == "https://cdn.example.com/v/init_1080p.mp4" for f in res_init["formats"])

    ld = {
        "@context": "https://schema.org",
        "@type": "VideoObject",
        "name": "Embedded Video",
        "embedUrl": "https://example.com/embed/abc123",
    }
    html_ld = f'<script type="application/ld+json">{json.dumps(ld)}</script>'
    cands = ea.extract_embed_iframe_candidates(html_ld, "https://example.com/watch/abc123")
    assert cands == ["https://example.com/embed/abc123"]


def test_track1_xfs_packed_plyr_hls_and_src_parsers():
    # Double-layer Dean Edwards packed XFS snippet (zero eval/exec).
    inner = "eval(function(p,a,c,k,e,d){while(c--)if(k[c])p=p.replace(new RegExp('\\\\b'+c.toString(a)+'\\\\b','g'),k[c]);return p}('0([{1:\"2://3.4.5/6.7\"}])',8,8,'sources|file|https|cdn|example|com|xfs_video|m3u8'.split('|'),0,{}))"
    html_packed = f"<script>{inner}</script>"
    res_packed = ea.extract_html5_or_kvs_sources(html_packed, "https://example.com/e/1")
    assert any(f["url"] == "https://cdn.example.com/xfs_video.m3u8" for f in res_packed["formats"])

    html_players = """
    <script>
      hls.loadSource('https://cdn.example.com/stream/hls_load.m3u8');
      player.source = { type: 'video', sources: [{ src: 'https://cdn.example.com/plyr_720p.mp4', type: 'video/mp4', size: 720 }] };
      vid.src("https://cdn.example.com/direct_src.mp4");
      var jw = { hls4: "https://cdn.example.com/xfs_hls4.m3u8", hls2: "https://cdn.example.com/xfs_hls2.m3u8" };
    </script>
    """
    res_p = ea.extract_html5_or_kvs_sources(html_players, "https://example.com/watch/players")
    urls_p = {f["url"] for f in res_p["formats"]}
    assert "https://cdn.example.com/stream/hls_load.m3u8" in urls_p
    assert "https://cdn.example.com/plyr_720p.mp4" in urls_p
    assert "https://cdn.example.com/direct_src.mp4" in urls_p
    assert "https://cdn.example.com/xfs_hls4.m3u8" in urls_p
    assert "https://cdn.example.com/xfs_hls2.m3u8" in urls_p


def test_track1_obfuscated_decoders_and_ssrf_rejection():
    b64_ok = base64.b64encode(b"https://cdn.example.com/b64_ok.mp4").decode("ascii")
    b64_ssrf = base64.b64encode(b"http://127.0.0.1/secret.mp4").decode("ascii")
    raw_hex_ok = b"https://cdn.example.com/rawhex.mp4".hex()
    esc_hex_ok = "".join(f"\\x{b:02x}" for b in b"https://cdn.example.com/eschex.mp4")
    uni_hex_ok = "".join(f"\\u00{b:02x}" for b in b"https://cdn.example.com/unihex.mp4")
    rev_ok = "https://cdn.example.com/rev_join.mp4"[::-1]
    strrev_ok = "https://cdn.example.com/strrev_ok.m3u8"[::-1]

    html = (
        f'<script>var a = atob("{b64_ok}"); var b = Base64.decode("{b64_ssrf}"); '
        f'var c = "{raw_hex_ok}"; var d = "{esc_hex_ok}"; var e = "{uni_hex_ok}"; '
        f"var f = '{rev_ok}'.split('').reverse().join(''); "
        f"var g = strrev('{strrev_ok}'); "
        f"var h = 'http://169.254.169.254/latest/meta-data.mp4';</script>"
    )
    res = ea.extract_html5_or_kvs_sources(html, "https://example.com/obf")
    urls = {f["url"] for f in res["formats"]}
    assert "https://cdn.example.com/b64_ok.mp4" in urls
    assert "https://cdn.example.com/rawhex.mp4" in urls
    assert "https://cdn.example.com/eschex.mp4" in urls
    assert "https://cdn.example.com/unihex.mp4" in urls
    assert "https://cdn.example.com/rev_join.mp4" in urls
    assert "https://cdn.example.com/strrev_ok.m3u8" in urls
    assert "http://127.0.0.1/secret.mp4" not in urls
    assert "http://169.254.169.254/latest/meta-data.mp4" not in urls


# ---------------------------------------------------------------------------
# 4. Track 1 — Bounded 1-hop same-origin JSON/AJAX config resolution
# ---------------------------------------------------------------------------


def _fake_http_response(body: bytes, url: str, content_type: str):
    class _Resp(BytesIO):
        def __init__(self):
            super().__init__(body)
            self.headers = {"Content-Type": content_type}
            self.status = 200
            self.url = url

        def geturl(self):
            return self.url

    return _Resp()


def test_track1_config_endpoint_selection_and_same_origin_guard():
    html = """
    <div id="player" data-config="https://evil.example.net/player/config?id=1"
         data-player-url="/api/video/login"
         data-video-config="/player/config?id=42"
         data-ajax-url="/player/config?id=99"></div>
    """
    eps = ea.extract_player_config_endpoints(html, "https://example.com/watch/42")
    assert eps == ["https://example.com/player/config?id=42"]


@pytest.mark.parametrize(
    ("ctype", "final_url", "body", "expect_ok"),
    [
        (
            "application/json; charset=utf-8",
            "https://example.com/player/config?id=42",
            json.dumps({"hlsUrl": "https://cdn.example.com/from_cfg.m3u8"}).encode(),
            True,
        ),
        (
            "text/plain",
            "https://example.com/player/config?id=42",
            b"https://cdn.example.com/plain_cfg.mp4",
            True,
        ),
        (
            "text/html",
            "https://example.com/player/config?id=42",
            b'{"hlsUrl": "https://cdn.example.com/should_reject.m3u8"}',
            False,
        ),
        (
            "application/json",
            "https://other.example.net/player/config?id=42",
            json.dumps({"hlsUrl": "https://cdn.example.com/cross_origin.m3u8"}).encode(),
            False,
        ),
        (
            "application/json",
            "http://127.0.0.1/player/config?id=42",
            json.dumps({"hlsUrl": "https://cdn.example.com/private_redir.m3u8"}).encode(),
            False,
        ),
        (
            "application/json",
            "https://example.com/player/config?id=42",
            b" " * (ea.MAX_CONFIG_JSON_BYTES + 16),
            False,
        ),
    ],
)
def test_track1_generic_kvs_1hop_config_resolution(
    ctype: str,
    final_url: str,
    body: bytes,
    expect_ok: bool,
):
    calls: list[str] = []
    page_html = '<div id="v" data-config="/player/config?id=42"></div>'

    def fake_urlopen(req):
        u = req.url if hasattr(req, "url") else str(req)
        calls.append(u)
        if "/watch/" in u:
            return _fake_http_response(page_html.encode(), u, "text/html")
        return _fake_http_response(body, final_url, ctype)

    fake_ydl = SimpleNamespace(params={}, urlopen=fake_urlopen)
    if expect_ok:
        result = ea.extract_generic_kvs_html5(fake_ydl, "https://example.com/watch/42")
        assert result.get("formats")
    else:
        with pytest.raises((ea.ExtractorError, PermissionError)):
            ea.extract_generic_kvs_html5(fake_ydl, "https://example.com/watch/42")
    assert len(calls) == 2, f"Expected strictly 1 page + 1 config request, got {calls}"


def test_track1_kvs_adapter_1hop_config_respects_single_request_cap():
    seen_urls: list[str] = []
    page_html = (
        '<div data-config="/player/config?id=7"></div>'
        '<div data-ajax-url="/player/config?id=8"></div>'
    )
    cfg_body = json.dumps({"mp4": "https://cdn.example.com/adapter_cfg.mp4"}).encode()

    class _FakeIE(ea.KvsHtml5AdapterIE):
        def _download_webpage_handle(self, url_or_request, video_id, *args, **kwargs):
            u = url_or_request.url if hasattr(url_or_request, "url") else str(url_or_request)
            seen_urls.append(u)
            if "/watch/" in u:
                return page_html, SimpleNamespace(url=u, headers={"Content-Type": "text/html"})
            return cfg_body.decode(), SimpleNamespace(
                url=u,
                headers={"Content-Type": "application/json"},
            )

    ie = _FakeIE()
    info = ie._real_extract("https://dubz.co/watch/7")
    assert len(seen_urls) == 2
    assert any(f["url"] == "https://cdn.example.com/adapter_cfg.mp4" for f in info["formats"])


# ---------------------------------------------------------------------------
# 5. Track 1 — Ad, decoy & <500 KB clip hardening
# ---------------------------------------------------------------------------


def test_track1_ad_decoy_and_min_size_hardening():
    assert ea.is_decoy_media_size(100_000) is True
    assert ea.is_decoy_media_size(ea.MIN_PROGRESSIVE_MEDIA_BYTES - 1) is True
    assert ea.is_decoy_media_size(ea.MIN_PROGRESSIVE_MEDIA_BYTES) is False
    assert ea.is_decoy_media_size(100_000, is_manifest=True) is False
    assert ea.is_decoy_media_size(True) is False

    html = """
    <video>
      <source src="https://highperformanceformat.com/ad/video.mp4" type="video/mp4">
      <source src="https://cdn.example.com/media/blank.mp4" type="video/mp4">
      <source src="https://cdn.example.com/media/decoy_clip.mp4" type="video/mp4">
      <source src="https://cdn.example.com/media/preroll.mp4" type="video/mp4">
      <source src="https://cdn.example.com/media/real_feature_1080p.mp4" type="video/mp4">
    </video>
    """
    res = ea.extract_html5_or_kvs_sources(html, "https://example.com/watch/clean")
    urls = [f["url"] for f in res["formats"]]
    assert urls == ["https://cdn.example.com/media/real_feature_1080p.mp4"]
