"""100% offline regression suite for Wave 4 Live Expansion, BalbumsIE, Bunkr fixes, and Track 3 audit."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import time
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
# 1. Pure-stdlib AST + isolated `python3 -I -S` loader invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_wave4_pure_stdlib_and_isolated_import(rel_path: str):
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
# 2. Registry integrity, hostname validity, exclusions & Track 3 pruning
# ---------------------------------------------------------------------------


def test_wave4_registry_disjoint_valid_hostnames_and_counts():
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
    assert len(mr.ALL_EXTRACTOR_DOMAINS) == 5639
    assert len(mr.TIER1_TUBE_DOMAINS) == 241
    assert len(mr.TIER2_TUBE_DOMAINS) == 2612
    assert len(mr.TIER3_KVS_DOMAINS) == 371
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 2281
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 134

    # Track 3 confirmed-dead/TLS-broken/502/530 hosts stay pruned
    for pruned in (
        "mytube.freeroam.cc",
        "peertube.cirkau.art",
        "peertube.vesdia.eu",
        "screen9.tv",
        "stream.andersonr.net",
        "tube.sbcloud.cc",
        "video.barcelo.ynh.fr",
    ):
        assert pruned not in mr.ALL_EXTRACTOR_DOMAINS

    # Forensically excluded trailers/redirects/demo/junk domains stay absent
    for excluded in (
        "365.rtvslo.si",
        "amara.org",
        "av01.tv",
        "banned.video",
        "cdn.jwplayer.com",
        "dareful.com",
        "embed.kwikmotion.com",
        "fapster.xxx",
        "gist.githubusercontent.com",
        "kvs-demo.com",
        "learning.oreilly.com",
        "peertube-docker.cpy.re",
        "pornburst.xxx",
        "redtube.com.br",
    ):
        assert excluded not in mr.ALL_EXTRACTOR_DOMAINS


# ---------------------------------------------------------------------------
# 3. Track 1: Bunkr mirror sync, dotted slugs & BalbumsIE offline fixtures
# ---------------------------------------------------------------------------


def test_wave4_bunkr_sync_mirrors_and_dotted_slugs():
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert mr.BALBUMS_DOMAINS == fe.BALBUMS_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31

    for domain in ("bunkr.li", "bunkr.pw", "bunkr.tv", "bunkrrr.org", "bunkrr.fi", "bunkrr.xyz"):
        assert domain in mr.BUNKR_DOMAINS
        assert domain in mr.TIER5_FILEHOST_DOMAINS_SET
        assert mr.canonicalize_mirror_host(domain) == "bunkr.cr"
        assert mr.dedup_url_key(f"https://{domain}/f/sample123") == mr.dedup_url_key(
            "https://bunkr.cr/f/sample123"
        )
        assert fe.BunkrAlbumIE.suitable(f"https://{domain}/a/5S11YP53")
        assert fe.BunkrIE.suitable(f"https://{domain}/v/v-LiPeZw6e.mp4")
        pol = mr.get_host_policy(f"https://{domain}/f/abc12345")
        assert pol.tier == "tier5_bunkr"
        assert pol.range_connections == 2
        assert pol.referer == "https://bunkr.cr/"

    # Dotted Bunkr slugs (linked by balbums.st/topvideos) match safely without allowing path traversal
    ie = fe.BunkrIE()
    assert ie.suitable("https://bunkr.cr/v/v-LiPeZw6e.mp4")
    m = ie._match_valid_url("https://bunkr.cr/v/v-LiPeZw6e.mp4")
    assert m.group("id") == "v-LiPeZw6e.mp4"
    assert ie._match_valid_url("https://bunkr.cr/v/../../etc/passwd") is None
    assert fe._BUNKR_ITEM_HREF_RE.match("/v/v-LiPeZw6e.mp4") is not None
    assert fe._BUNKR_ITEM_HREF_RE.match("/v/../secret") is None
    assert fe._BUNKR_ITEM_HREF_RE.match("/v/a..b.mp4") is None


def test_wave4_balbums_registry_and_policy():
    assert "balbums.st" in mr.BALBUMS_DOMAINS
    assert "balbums.st" in mr.TIER5_FILEHOST_DOMAINS_SET
    assert "balbums.st" not in mr.BUNKR_DOMAINS
    assert mr.looks_like_collection_url("https://balbums.st/") is True
    assert mr.looks_like_collection_url("https://balbums.st/?search=demo") is True
    assert mr.looks_like_collection_url("https://balbums.st/topalbums") is True
    assert mr.looks_like_collection_url("https://balbums.st/topvideos") is True
    assert mr.looks_like_collection_url("https://balbums.st/live") is True
    pol = mr.get_host_policy("https://balbums.st/topalbums")
    assert pol.tier == "tier5_bunkr"
    assert pol.range_connections == 2
    assert pol.referer == "https://balbums.st/"
    assert pol.origin == "https://balbums.st"


def test_wave4_balbums_html_pagination_video_only_and_security():
    page1 = """
    <html><head><title>Bunkr Albums - A Simple List of all Bunkr Albums</title></head><body>
    <script>var decoy = '<a href="https://bunkr.cr/a/SCRIPT01"><h3>Decoy</h3></a>';</script>
    <a href="https://bunkr.cr/a/ALB001">
      <img src="https://static.scdn.st/thumb1.png" alt="Demo Album One">
      <h3>Demo Album One</h3>
    </a>
    <a href="https://evil.example.org/a/BADHOST"><h3>Evil</h3></a>
    <a href="https://bunkr.cr/a/ALB002">
      <img src="https://static.scdn.st/thumb2.png" alt="Demo Album Two">
    </a>
    <a href="/?search=demo&page=2">2</a>
    </body></html>
    """
    page2 = """
    <html><body>
    <a href="https://bunkr.cr/a/ALB002"><h3>Demo Album Two</h3></a>
    <a href="https://bunkr.cr/a/ALB003"><h3>Demo Album Three</h3></a>
    </body></html>
    """
    ie = fe.BalbumsIE()
    ie.set_downloader(SimpleNamespace(params={"playlistend": 3}))
    ie._download_webpage = lambda url, *a, **kw: page2 if "page=2" in url else page1
    res = ie._real_extract("https://balbums.st/?search=demo")
    assert res["title"] == "Bunkr Albums"
    assert [(e["id"], e["ie_key"], e["url"]) for e in res["entries"]] == [
        ("ALB001", "BunkrAlbum", "https://bunkr.cr/a/ALB001"),
        ("ALB002", "BunkrAlbum", "https://bunkr.cr/a/ALB002"),
        ("ALB003", "BunkrAlbum", "https://bunkr.cr/a/ALB003"),
    ]

    # /topvideos keeps video /v/ entries and skips non-video images/archives and albums
    top_vids_html = """
    <html><head><title>Bunkr Top Videos</title></head><body>
    <a href="https://bunkr.cr/a/SHOULDSKIP"><h3>Album</h3></a>
    <a href="https://bunkr.cr/v/v-LiPeZw6e.mp4"><img alt="v.mp4"></a>
    <a href="https://bunkr.cr/f/photo.jpg"><img alt="photo.jpg"></a>
    <a href="https://bunkr.cr/f/archive.zip"><img alt="archive.zip"></a>
    <a href="https://bunkr.cr/v/0Zm96iqvSJn2S"><h3>Clip Two</h3></a>
    </body></html>
    """
    ie_tv = fe.BalbumsIE()
    ie_tv.set_downloader(SimpleNamespace(params={}))
    ie_tv._download_webpage = lambda *a, **kw: top_vids_html
    res_tv = ie_tv._real_extract("https://balbums.st/topvideos")
    assert [(e["id"], e["ie_key"]) for e in res_tv["entries"]] == [
        ("v-LiPeZw6e.mp4", "Bunkr"),
        ("0Zm96iqvSJn2S", "Bunkr"),
    ]

    # /live and /api/live?type=file filter strictly to video items
    ie_live = fe.BalbumsIE()
    ie_live.set_downloader(SimpleNamespace(params={"playlistend": 5}))
    ie_live._download_json = lambda *a, **kw: {
        "files": [
            {"slug": "VID1", "original": "clip.mp4", "type": "video/mp4"},
            {"slug": "IMG1", "original": "pic.jpg", "type": "image/jpeg"},
            {"slug": "../bad", "original": "bad.mp4", "type": "video/mp4"},
        ]
    }
    res_live = ie_live._real_extract("https://balbums.st/api/live?type=file")
    assert [(e["id"], e["url"], e["ie_key"]) for e in res_live["entries"]] == [
        ("VID1", "https://bunkr.cr/v/VID1", "Bunkr"),
    ]

    # Non-video listings fail cleanly
    for path in ("/topimages", "/topfiles"):
        with pytest.raises(fe.ExtractorError, match="does not target videos"):
            ie._real_extract(f"https://balbums.st{path}")

    # JS challenge pages raise a js_wall-classifiable error immediately without falling through
    ie_wall = fe.BalbumsIE()
    ie_wall.set_downloader(SimpleNamespace(params={}))
    ie_wall._download_webpage = lambda *a, **kw: "<html><head><title>Just a moment...</title></head><body>ddos-guard</body></html>"
    with pytest.raises(fe.ExtractorError) as exc_info:
        ie_wall._real_extract("https://balbums.st/")
    assert mr.classify_media_error(str(exc_info.value))["category"] == "js_wall"


# ---------------------------------------------------------------------------
# 4. Mirrors, Track 3 zenporn heal, Wave 4 Referer traps, KVS & naming
# ---------------------------------------------------------------------------


def test_wave4_mirror_map_flat_and_aliases():
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        if alias != target:
            assert target not in mr._MIRROR_MAP or mr._MIRROR_MAP[target] == target, (
                f"Chained mirror detected: {alias} -> {target} -> {mr._MIRROR_MAP[target]}"
            )

    assert len(mr._MIRROR_MAP) == 749
    for d in ("xhamster40.desi", "xhamster41.desi", "xhamster45.desi", "xhamster46.desi", "xhamster49.com"):
        assert mr.canonicalize_mirror_host(d) == "xhamster.com"
    for d in ("xvideos.tube", "xvideos47.com", "xvideos51.com", "xvideos61.com", "xvideos74.com"):
        assert mr.canonicalize_mirror_host(d) == "xvideos.com"
    for d in ("xnxx.es", "xnxx.xxx", "xnxx20.com", "xnxx40.com", "xnxx45.com", "xnxx59.com", "xnxx74.com"):
        assert mr.canonicalize_mirror_host(d) == "xnxx.com"
    assert mr.canonicalize_mirror_host("nrksuper.no") == "nrk.no"
    assert mr.canonicalize_mirror_host("saavn.com") == "jiosaavn.com"
    assert mr.canonicalize_mirror_host("tun.in") == "tunein.com"


def test_wave4_zenporn_heal_and_required_referer_policies():
    # Track 3 heal: zenporn.com CDNs return HTTP 403 when Referer is sent, HTTP 206 without
    zp = mr.get_host_policy("https://zenporn.com/video/15627016/sample")
    assert zp.tier == "tier2_tube"
    assert zp.referer is None
    assert zp.origin is None

    st = mr.get_host_policy("https://shooshtime.com/videos/698287/sample/")
    assert st.tier == "tier2_tube"
    assert st.referer == "https://shooshtime.com/"
    assert st.origin == "https://shooshtime.com"

    vc = mr.get_host_policy("https://vocaroo.com/1de8yA3LNe77")
    assert vc.tier == "tier4_social"
    assert vc.referer == "https://vocaroo.com/"
    assert vc.origin == "https://vocaroo.com"


def test_wave4_kvs_fallback_domains():
    wave4_kvs = (
        "beeg.click",
        "beeg.today",
        "bigcitytv.de",
        "cbssports.com",
        "dvojka.rozhlas.cz",
        "metro.cz",
        "video.huffingtonpost.it",
        "video.lasentinella.gelocal.it",
        "video.repubblica.it",
    )
    assert len(ea._KVS_FALLBACK_DOMAINS) == 2725
    for host in wave4_kvs:
        assert host in ea._KVS_FALLBACK_DOMAINS
        assert host in mr.ALL_EXTRACTOR_DOMAINS
        assert ea.KvsHtml5AdapterIE.suitable(f"https://{host}/video/123/sample")


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("40 ночей (2016) - BogMedia.org", "40 ночей (2016)"),
        ("VIDEO: Kolotoč na Vltavské - Metro.cz", "VIDEO: Kolotoč na Vltavské"),
        ("Jaesjo - Open Beelden (1)", "Jaesjo"),
        ("Sample Scene - pervclips.com", "Sample Scene"),
        ("Outdoor Clip - Shooshtime", "Outdoor Clip"),
        ("Клип: Пример | Youix.com", "Клип: Пример"),
    ],
)
def test_wave4_site_branding_suffix_stripping(raw_title: str, expected: str):
    assert mn.strip_site_branding_suffix(raw_title) == expected


# ---------------------------------------------------------------------------
# 5. O(1) lookup performance sanity check at 2,670 domains
# ---------------------------------------------------------------------------


def test_wave4_lookup_performance_sanity():
    sample_urls = [
        "https://www.xvideos.com/video.abc/demo",
        "https://video.wtcitv.org/video/demo/",
        "https://shooshtime.com/videos/42/demo/",
        "https://zenporn.com/video/15627016/sample",
        "https://balbums.st/topalbums",
        "https://bunkrr.fi/f/abc12345",
        "https://unlisted.example.org/watch/1",
    ]
    n_iters = 5000
    t0 = time.perf_counter()
    for i in range(n_iters):
        mr.get_host_policy(sample_urls[i % len(sample_urls)])
    gp_us = (time.perf_counter() - t0) * 1e6 / n_iters
    # Strict <= 6 µs/call verified in standalone micro-benchmark; keep CI-safe bound here.
    assert gp_us < 25.0, f"get_host_policy regression: {gp_us:.2f} µs/call"
