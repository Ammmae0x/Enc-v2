"""100% offline regression suite for Wave 7 Adult 2x Expansion (3,774 domains, Tier 1+2: 1,325)."""

from __future__ import annotations

import ast
import base64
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
# 1. Pure-stdlib, isolated import & zero eval/exec AST invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_wave7_pure_stdlib_and_isolated_import(rel_path: str):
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


def test_wave7_engine_adapters_zero_eval_or_exec():
    path = REPO_ROOT / "bot/utils/engine_adapters.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad_calls: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
                bad_calls.append((node.lineno, node.func.id))
            elif isinstance(node.func, ast.Attribute) and node.func.attr in ("eval", "exec"):
                bad_calls.append((node.lineno, node.func.attr))
    assert bad_calls == [], f"Forbidden eval/exec calls found: {bad_calls}"


# ---------------------------------------------------------------------------
# 2. Registry integrity, Wave 7 counts, flat mirrors & strict exclusions
# ---------------------------------------------------------------------------


def test_wave7_registry_disjoint_valid_hostnames_and_counts():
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
    assert len(mr.TIER1_TUBE_DOMAINS) + len(mr.TIER2_TUBE_DOMAINS) >= 1200
    assert len(mr.TIER3_KVS_DOMAINS) == 455
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 3238
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 283
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert mr.BALBUMS_DOMAINS == fe.BALBUMS_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31

    # Excluded safety, non-tube, infra, escort, AI, paid-studio, clone-farm, and legacy excluded hosts stay absent.
    for excluded in (
        "bunny.net",
        "bizarroporno.com",
        "arabsex1.com",
        "sexarabx.com",
        "fckhub.com",
        "desipapa.tv",
        "euttube.com",
        "huntermoorexxx.com",
        "influencersgonewild.org",
        "inhumanity.com",
        "isitmaal.com",
        "sexshawaz.com",
        "sisterporn.tv",
        "sexyscope.online",
        "sick-r.com",
        "capitalsexy.com.br",
        "clubmodel.com.br",
        "desire-resort.com",
        "passwordsz.com",
        "wifeporn.cc",
        "porncrash.net",
        "pornstreams.co",
        "slivslivov.com",
        "slitaya.info",
        "azeriporno.org",
        "czechcasting.com",
        "pornohexen.com",
        "vrporn.com",
        "osano.com",
        "redlights.be",
        "sickjunk.com",
        "theanimalporn.com",
        "dogporn.net",
        "slaveporno.com",
        "bunkr.is",
        "bunkr.lu",
        "bunkr.info",
        "xvideos79.com",
        "tube8.es",
        "tube8.fr",
    ):
        assert excluded not in mr.ALL_EXTRACTOR_DOMAINS, f"Excluded host {excluded!r} leaked"


def test_wave7_mirror_map_flat_and_new_official_mirrors():
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        if alias != target:
            assert target not in mr._MIRROR_MAP or mr._MIRROR_MAP[target] == target, (
                f"Chained mirror detected: {alias} -> {target} -> {mr._MIRROR_MAP[target]}"
            )
    assert len(mr._MIRROR_MAP) == 924

    expected_mirrors = {
        "perfectgirls.net": "perfectgirls.xxx",
        "transfap.org": "transfap.com",
        "porn300.net": "porn300.com",
        "aznude.net": "aznude.com",
        "bestsexpositions.net": "bestsexpositions.com",
        "bestsexpositions.org": "bestsexpositions.com",
        "checkporno.me": "checkporno.com",
        "checkporno.org": "checkporno.com",
    }
    for alias, target in expected_mirrors.items():
        assert mr.canonicalize_mirror_host(alias) == target


# ---------------------------------------------------------------------------
# 3. Track 1: 1-hop SSRF-safe iframe embed, p,a,c,k,e,d, atob() & CMS parsers
# ---------------------------------------------------------------------------


def test_wave7_iframe_candidate_extraction_and_kvs_fallback():
    html = """
    <html><body>
      <iframe src="https://ads.exosrv.com/iframe.php?id=1"></iframe>
      <iframe src="https://www.googletagmanager.com/ns.html?id=GTM-1"></iframe>
      <iframe src="https://challenges.cloudflare.com/turnstile"></iframe>
      <iframe src="https://www.facebook.com/plugins/like.php"></iframe>
      <iframe data-src="https://example.org/embed/player-99"></iframe>
      <iframe src="https://embed.example.net/v/12345"></iframe>
    </body></html>
    """
    cands = ea.extract_embed_iframe_candidates(
        html,
        "https://example.org/video/998877/sample-slug/",
        max_candidates=3,
    )
    assert not any(
        bad in c
        for c in cands
        for bad in ("exosrv", "googletagmanager", "cloudflare", "facebook")
    )
    assert "https://example.org/embed/player-99" in cands
    assert "https://example.org/embed/998877" in cands
    assert len(cands) <= 3


def test_wave7_kvs_adapter_one_hop_iframe_and_ssrf_guard():
    # Valid 1-hop iframe resolves stream while preserving parent title.
    ie = ea.KvsHtml5AdapterIE()
    ie.set_downloader(SimpleNamespace(params={"http_headers": {}}))
    pages = {
        "https://anyporn.com/videos/42/demo/": (
            '<html><head><title>Parent Feature</title></head>'
            '<body><iframe src="https://player.example.org/embed/42"></iframe></body></html>'
        ),
        "https://player.example.org/embed/42": (
            '<html><body><video><source src="https://cdn.example.org/embed_720p.mp4" '
            'label="720p" type="video/mp4"/></video></body></html>'
        ),
    }
    ie._download_webpage = lambda url, *a, **kw: pages.get(url, "")
    info = ie._real_extract("https://anyporn.com/videos/42/demo/")
    assert info["title"] == "Parent Feature"
    assert info["formats"][-1]["url"] == "https://cdn.example.org/embed_720p.mp4"

    # Private / loopback iframe is blocked by SSRF guard before fetching.
    fetched: list[str] = []
    ssrf_pages = {
        "https://anyporn.com/videos/99/ssrf/": (
            '<html><body><iframe src="http://127.0.0.1:8080/embed/secret"></iframe>'
            '<iframe src="http://169.254.169.254/latest/meta-data/"></iframe></body></html>'
        ),
    }

    def _spy(url, *a, **kw):
        fetched.append(url)
        return ssrf_pages.get(url, "")

    ie._download_webpage = _spy
    with pytest.raises(ea.ExtractorError):
        ie._real_extract("https://anyporn.com/videos/99/ssrf/")
    assert not any("127.0.0.1" in u or "169.254.169.254" in u for u in fetched)
    assert fetched == ["https://anyporn.com/videos/99/ssrf/", "https://anyporn.com/embed/99"]


def test_wave7_generic_kvs_html5_one_hop_iframe_fallback():
    class _FakeResp:
        def __init__(self, url: str, body: bytes, ctype: str = "text/html; charset=utf-8"):
            self.url = url
            self.headers = {"Content-Type": ctype}
            self._buf = BytesIO(body)

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def close(self) -> None:
            pass

    html_parent = (
        b"<html><head><title>Nested Generic</title></head>"
        b'<body><iframe src="https://embed.example.org/embed/77"></iframe></body></html>'
    )
    html_embed = (
        b'<html><body><video><source src="https://cdn.example.org/nested_1080p.mp4" '
        b'label="1080p" type="video/mp4"/></video></body></html>'
    )
    responses = {
        "https://example.org/watch/77": lambda: _FakeResp("https://example.org/watch/77", html_parent),
        "https://embed.example.org/embed/77": lambda: _FakeResp("https://embed.example.org/embed/77", html_embed),
    }
    seen_urls: list[str] = []

    class _FakeYdl:
        def __init__(self):
            self.params = {}

        def urlopen(self, req):
            url = req.url
            seen_urls.append(url)
            if url not in responses:
                raise OSError(f"unexpected {url}")
            return responses[url]()

    info = ea.extract_generic_kvs_html5(_FakeYdl(), "https://example.org/watch/77")
    assert info["title"] == "Nested Generic"
    assert info["formats"][-1]["url"] == "https://cdn.example.org/nested_1080p.mp4"
    assert seen_urls == ["https://example.org/watch/77", "https://embed.example.org/embed/77"]


def test_wave7_dean_edwards_unpacker_and_atob_media_decoding():
    packed = (
        "eval(function(p,a,c,k,e,d){e=function(c){return c};return p}"
        "('0 1={2:\"3://4.5.6/7/8.9\"};',10,10,"
        "'var|cfg|videoUrl|https|cdn|example|org|packed|full_720p|mp4'.split('|'),0,{}))"
    )
    unpacked = ea._unpack_dean_edwards_packed(packed)
    assert len(unpacked) == 1
    assert 'https://cdn.example.org/packed/full_720p.mp4' in unpacked[0]

    # Oversized count (>4096) rejected safely without looping.
    huge = "eval(function(p,a,c,k,e,d){}('x',36,5000,'a|b'.split('|'),0,{}))"
    assert ea._unpack_dean_edwards_packed(huge) == []

    good_b64 = base64.b64encode(b"https://cdn.example.org/b64/stream.m3u8").decode()
    ssrf_b64 = base64.b64encode(b"http://127.0.0.1/internal/video.mp4").decode()
    non_media_b64 = base64.b64encode(b"https://example.org/page.html").decode()
    html = f"""
    <html><body>
      <script>
        {packed}
        var u1 = atob("{good_b64}");
        var u2 = atob("{ssrf_b64}");
        var u3 = atob("{non_media_b64}");
      </script>
    </body></html>
    """
    extracted = ea.extract_html5_or_kvs_sources(html, "https://example.org/v/packed")
    urls = [f["url"] for f in extracted["formats"]]
    assert "https://cdn.example.org/packed/full_720p.mp4" in urls
    assert "https://cdn.example.org/b64/stream.m3u8" in urls
    assert not any("127.0.0.1" in u or "page.html" in u for u in urls)


def test_wave7_clappr_dplayer_artplayer_flowplayer_avs_mechbunny_and_ad_skip():
    page_html = r"""
    <html><body>
      <div class="player"
           data-video-url="https://cdn.example.org/attr/video_url.mp4"
           data-hls="https://cdn.example.org/attr/hls_stream.m3u8"
           data-mp4="https://cdn.example.org/attr/mp4_hd.mp4"
           data-file="https://ads.exosrv.com/vast/preroll.mp4"></div>
      <script>
        new Clappr.Player({source: "https:\/\/cdn.example.org\/clappr\/main.m3u8"});
        new DPlayer({video: {url: "https://cdn.example.org/dplayer/clip.mp4"}});
        new Artplayer({url: "https://cdn.example.org/artplayer/feature.mp4"});
        flowplayer("#fp", {clip: {sources: [{src: "https://cdn.example.org/flow/v.mp4", type: "video/mp4"}]}});
        var mp4_url = "https://cdn.example.org/avs/sd.mp4";
        var hd_url = "https://cdn.example.org/mechbunny/hd_1080p.mp4";
        var hlsUrl = "https://cdn.example.org/wpscript/master.m3u8";
        var ad_url = "https://cdn.realsrv.com/ad/midroll.mp4";
        var preview_url = "https://cdn.example.org/storyboard/preview.mp4";
        var mag_url = "https://cdn.magsrv.com/promo/ad.mp4";
        var adst_url = "https://cdn.adsterra.com/clip.mp4";
      </script>
    </body></html>
    """
    parsed = ea.extract_html5_or_kvs_sources(page_html, "https://example.org/watch/123")
    urls = [f["url"] for f in parsed["formats"]]
    for expected in (
        "https://cdn.example.org/attr/video_url.mp4",
        "https://cdn.example.org/attr/hls_stream.m3u8",
        "https://cdn.example.org/attr/mp4_hd.mp4",
        "https://cdn.example.org/clappr/main.m3u8",
        "https://cdn.example.org/dplayer/clip.mp4",
        "https://cdn.example.org/artplayer/feature.mp4",
        "https://cdn.example.org/flow/v.mp4",
        "https://cdn.example.org/avs/sd.mp4",
        "https://cdn.example.org/mechbunny/hd_1080p.mp4",
        "https://cdn.example.org/wpscript/master.m3u8",
    ):
        assert expected in urls, f"Missing expected format {expected!r}"

    for bad in ("exosrv", "realsrv", "magsrv", "adsterra", "preroll", "midroll", "storyboard", "preview"):
        assert not any(bad in u for u in urls), f"Ad/trailer fragment {bad!r} leaked"


# ---------------------------------------------------------------------------
# 4. Header overrides, O(labels) suitable(), naming & perf sanity
# ---------------------------------------------------------------------------


def test_wave7_kvs_fallback_and_header_policies():
    assert len(ea._KVS_FALLBACK_DOMAINS) == 3087
    assert len(mr._REQUIRED_REFERER_POLICIES) == 116
    assert len(ea._NO_REFERER_DOMAINS) == 19
    for host in ("zenporn.com", "pornwereld.com", "pornditt.com", "pvideo.cz", "watch.porn"):
        assert host in ea._NO_REFERER_DOMAINS
        pol = mr.get_host_policy(f"https://{host}/video/1")
        assert pol.referer is None
        assert pol.origin is None

    assert ea.KvsHtml5AdapterIE.suitable("https://www.anyporn.com/videos/123/test")
    assert ea.KvsHtml5AdapterIE.suitable("https://daleporno.com/video/123/")
    assert not ea.KvsHtml5AdapterIE.suitable("https://evil-anyporn.com/video/123/")
    assert not ea.KvsHtml5AdapterIE.suitable("https://anyporn.com/")

    # Referer-required HLS host capped safely at rc<=2, cf<=4.
    js_pol = mr.get_host_policy("https://javenspanish.com/video/1")
    assert js_pol.referer == "https://javenspanish.com/"
    assert js_pol.origin == "https://javenspanish.com"
    assert js_pol.range_connections <= 2
    assert js_pol.concurrent_fragments <= 4

    # rc=4 throttled host capped safely at rc<=2, cf<=4.
    tp_pol = mr.get_host_policy("https://teenpornhottie.com/video/1")
    assert tp_pol.range_connections <= 2
    assert tp_pol.concurrent_fragments <= 4
    assert tp_pol.throttle_backoff_s >= 2.0

    # Referer-required HTTP hosts
    for url, expected_origin in (
        ("https://www.18tubehd.com/video/1", "https://www.18tubehd.com"),
        ("https://crocotube.com/video/1", "https://crocotube.com"),
        ("https://daleporno.com/video/1", "https://daleporno.com"),
        ("https://www.desipapa.xxx/video/1", "https://www.desipapa.xxx"),
    ):
        pol = mr.get_host_policy(url)
        assert pol.referer == f"{expected_origin}/"
        assert pol.origin == expected_origin


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("Scene Title - AnyPorn.com", "Scene Title"),
        ("Scene Title | AshemaleTV.com", "Scene Title"),
        ("Scene Title - AZNude.com", "Scene Title"),
        ("Scene Title | BoaFoda.com", "Scene Title"),
        ("Scene Title - CrocoTube.com", "Scene Title"),
        ("Scene Title | DalePorno.com", "Scene Title"),
        ("Scene Title - Fapality.com", "Scene Title"),
        ("Scene Title | Porn300.com", "Scene Title"),
        ("Scene Title - PornoPizza.it", "Scene Title"),
        ("Scene Title | Zenra.net", "Scene Title"),
    ],
)
def test_wave7_site_naming_hygiene(raw_title: str, expected: str):
    assert mn.strip_site_branding_suffix(raw_title) == expected


def test_wave7_lookup_performance_sanity():
    sample_urls = [
        "https://www.pornhub.com/view_video.php?viewkey=abc",
        "https://www.anyporn.com/videos/123/",
        "https://pornditt.com/video/42",
        "https://javenspanish.com/video/1",
        "https://teenpornhottie.com/video/1",
        "https://bunkr.cr/f/abc",
        "https://unlisted.example.org/watch/1",
    ]
    n_iters = 5000
    t0 = time.perf_counter()
    for i in range(n_iters):
        mr.get_host_policy(sample_urls[i % len(sample_urls)])
    gp_us = (time.perf_counter() - t0) * 1e6 / n_iters
    assert gp_us < 25.0, f"get_host_policy regression: {gp_us:.2f} µs/call"
