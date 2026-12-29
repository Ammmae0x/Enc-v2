"""100% offline regression suite for Wave 10 Global Scale, Legal VOD, Arabic Support & Speed."""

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

REPO_ROOT = Path(__file__).resolve().parent.parent
_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


# ---------------------------------------------------------------------------
# 1. Pure-stdlib, isolated import & zero eval/exec/compile/__import__ checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_wave10_pure_stdlib_and_isolated_import(rel_path: str):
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
def test_wave10_no_eval_exec_compile_or_dunder_import(rel_path: str):
    path = REPO_ROOT / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = {"eval", "exec", "compile", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden, (
                f"Forbidden call {node.func.id}() at {rel_path}:{node.lineno}"
            )


# ---------------------------------------------------------------------------
# 2. Wave 10 registry invariants, safety exclusions, mirrors & policies
# ---------------------------------------------------------------------------


def test_wave10_registry_counts_disjoint_and_safe():
    tiers = {
        "tier1_tube": mr.TIER1_TUBE_DOMAINS,
        "tier2_tube": mr.TIER2_TUBE_DOMAINS,
        "tier3_kvs": mr.TIER3_KVS_DOMAINS,
        "tier4_social": mr.TIER4_SOCIAL_DOMAINS,
        "tier5_filehost": mr.TIER5_FILEHOST_DOMAINS,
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
    assert len(mr.TIER1_TUBE_DOMAINS) == 252
    assert len(mr.TIER2_TUBE_DOMAINS) == 2890
    assert len(mr.TIER3_KVS_DOMAINS) == 455
    assert len(mr.TIER1_TUBE_DOMAINS) + len(mr.TIER2_TUBE_DOMAINS) == 3142
    assert len(mr.TIER1_TUBE_DOMAINS) + len(mr.TIER2_TUBE_DOMAINS) + len(mr.TIER3_KVS_DOMAINS) == 3597
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 3238
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 283
    assert len(mr.ALL_EXTRACTOR_DOMAINS) == 7118
    assert len(mr.WAVE10_TIER1_MIRROR_DOMAINS) == 1
    assert len(mr.WAVE10_PEERTUBE_DOMAINS) == 1
    assert len(mr.WAVE10_OWNCAST_DOMAINS) == 39
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31
    assert len(ea._KVS_FALLBACK_DOMAINS) == 3087
    assert len(mr._REQUIRED_REFERER_POLICIES) == 116
    assert len(ea._NO_REFERER_DOMAINS) == 19

    # Ensure zero Tier 1 built-in mirrors leaked into _KVS_FALLBACK_DOMAINS
    assert not (set(mr.WAVE10_TIER1_MIRROR_DOMAINS) & ea._KVS_FALLBACK_DOMAINS_SET)

    # Confirm Cloudflare-blocked / unsafe Arabic, clone-farm, piracy, test/demo, and audit-dropped hosts stay absent
    for blocked in (
        "sexalarab.com",
        "sexalarab.video",
        "sexalarab.tv",
        "sexalarab.vip",
        "sexalarab.online",
        "sexalarab.live",
        "sexalarab.best",
        "sexalarab73.life",
        "darkegy.org",
        "porn3.info",
        "porn5.org",
        "0porn.info",
        "exploitedteens.com",
        "asianpornteens.net",
        "facialabuse.org",
        "inhumanity.com",
        "theworldwatch.com",
        "boynapped.org",
        "cartooncartoons.thatsoretro.com",
        "378833.xyz",
        "live.verniy.tv",
        "live.24hrkpop.com",
        "demo.hosted.panopto.com",
        "entensity.net",
        "pornoeva.xyz",
        "kavkazskoe-porno1.top",
        "2xxvideos.com",
        "alixnxx.org",
        "cakepornhub.com",
        "xnxxhamster.net",
        "whos.amung.us",
        "tube8.es",
        "peertube.cirkau.art",
        "peertube.gegeweb.eu",
        "peertube.martiabernathey.com",
    ):
        assert blocked not in mr.ALL_EXTRACTOR_DOMAINS, f"Blocked host {blocked!r} leaked"

    # Spot-check live-verified Wave 10 hosts across all tiers and categories
    for h in ("youporngay.com",):
        assert h in mr.TIER1_TUBE_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/view_video.php") == "tier1_tube"
    for h in ("sexarab.art", "sexarab.vip", "xxxarab.org", "kosexy.com", "nochesporno.com", "44porno.com"):
        assert h in mr.TIER2_TUBE_DOMAINS_SET
        assert h in ea._KVS_FALLBACK_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/video/1") == "tier2_tube"
    for h in ("asiansgif.com", "doublegif.com", "youxxxtube.de", "javcalientexhub.com"):
        assert h in mr.TIER3_KVS_DOMAINS_SET
        assert h in ea._KVS_FALLBACK_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/videos/1/sample/") == "tier3_kvs"
    for h in ("aljazeera.com", "skynewsarabia.com", "asharq.com", "emaratalyoum.com", "trtworld.com", "retroflix.org", "euronews.com", "ertflix.gr", "wdr.de"):
        assert h in mr.TIER4_SOCIAL_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/video/1") == "tier4_social"
    for h in ("peertube.semweb.pro", "live.bollenstreekomroep.nl", "otcs.minuspoint.com"):
        assert h in mr.TIER5_FILEHOST_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/w/123") == "tier5_filehost"


def test_wave10_mirror_map_flat_and_canonicalizes():
    assert len(mr._MIRROR_MAP) == 924
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        chained = mr._MIRROR_MAP.get(target)
        assert chained is None or chained == target, (
            f"Mirror chain detected: {alias} -> {target} -> {chained}"
        )

    assert mr.canonicalize_mirror_host("youporngay.com") == "youporn.com"
    assert mr.canonicalize_mirror_host("sexalarab.me") == "sexarab.art"
    assert mr.canonicalize_mirror_host("sexarab.me") == "sexarab.art"
    assert mr.canonicalize_mirror_host("ccma.cat") == "3cat.cat"
    assert mr.canonicalize_mirror_host("tvcultura.com.br") == "cultura.uol.com.br"
    assert mr.canonicalize_mirror_host("euronews.org") == "euronews.com"
    assert mr.canonicalize_mirror_host("arabxn.watch") == "shofsex.com"


def test_wave10_policies_and_lookup_latency():
    # Empirical Referer+Origin required hosts (all sustained rc=4)
    for dom, expected_tier in (
        ("asiansgif.com", "tier3_kvs"),
        ("doublegif.com", "tier3_kvs"),
        ("hentai.movie", "tier2_tube"),
        ("javcalientexhub.com", "tier3_kvs"),
        ("pornwitch.com", "tier2_tube"),
        ("streetmeatasia.com", "tier2_tube"),
        ("youxxxtube.de", "tier3_kvs"),
    ):
        pol = mr.get_host_policy(f"https://{dom}/v/1")
        assert pol.tier == expected_tier
        assert pol.range_connections == 4
        assert pol.referer == f"https://{dom}/"
        assert pol.origin == f"https://{dom}"

    # Empirical no-Referer HLS overrides (HTTP 200 without Referer vs 403 with)
    for dom in ("kosexy.com", "milfxporn.net", "sexybunny.cc"):
        assert dom in ea._NO_REFERER_DOMAINS
        pol = mr.get_host_policy(f"https://{dom}/v/1")
        assert pol.tier == "tier2_tube"
        assert pol.referer is None
        assert pol.origin is None
        assert pol.range_connections == 4
        assert pol.concurrent_fragments == 4

    # Wave 10 Owncast instances capped safely at _TIER5_HLS_POLICY (rc=2, cf=4)
    oc_pol = mr.get_host_policy("https://live.bollenstreekomroep.nl/hls/stream.m3u8")
    assert oc_pol.tier == "tier5_filehost"
    assert oc_pol.range_connections == 2
    assert oc_pol.concurrent_fragments == 4

    urls = [
        "https://www.pornhub.com/view_video.php?viewkey=ph1",
        "https://sexarab.art/videos/sample/",
        "https://kosexy.com/v/2",
        "https://unknown-example.test/v/3",
    ]
    for u in urls:
        mr.get_host_policy(u)
    t0 = time.perf_counter()
    for i in range(8000):
        mr.get_host_policy(urls[i & 3])
    us_per_call = (time.perf_counter() - t0) * 1e6 / 8000
    assert us_per_call < 12.0, f"get_host_policy regressed: {us_per_call:.2f} us/call"


# ---------------------------------------------------------------------------
# 3. Track 1 — seen_urls fix, IRI encoding, meta charset, preview exclusion
# ---------------------------------------------------------------------------


def test_track1_seen_urls_not_poisoned_by_mimeless_query_param_url():
    media_url = "https://cdn.example.com/video?pth=/video5/clip123.mp4&ses=abc123"
    page_html = (
        '<script type="application/ld+json">'
        f'{{"@context":"https://schema.org","@type":"VideoObject","name":"Sample","contentUrl":"{media_url}"}}'
        "</script>"
        f'<video controls><source src="{media_url}" type="video/mp4"></video>'
    )
    res = ea.extract_html5_or_kvs_sources(page_html, "https://xxxarab.org/watch/1")
    urls = [f["url"] for f in res["formats"]]
    assert media_url in urls

    # Config response JSON should likewise not poison seen set before MIME/extension check
    cfg_json = (
        '{"items":['
        f'{{"url":"{media_url}"}},'
        f'{{"url":"{media_url}","type":"video/mp4"}}'
        "]}"
    )
    c_ext, c_ssrf, _, _ = ea._extract_from_config_response(cfg_json, "https://example.com/cfg", "application/json")
    assert c_ssrf is None
    assert [f["url"] for f in c_ext["formats"]] == [media_url]


def test_track1_iri_encoding_arabic_utf8_and_ssrf_guard():
    raw = "https://cdn.example.com/videos/مقطع-تجريبي.mp4?عنوان=واحد"
    encoded = ea._encode_iri_url(raw)
    assert encoded.isascii()
    assert "%D9%85%D9%82%D8%B7%D8%B9" in encoded
    assert encoded.endswith("%D9%88%D8%A7%D8%AD%D8%AF")

    html_ar = f'<video controls><source src="{raw}" type="video/mp4"></video>'
    res = ea.extract_html5_or_kvs_sources(html_ar, "https://example.com/watch/1")
    assert len(res["formats"]) == 1
    assert res["formats"][0]["url"].isascii()

    # SSRF guard still blocks local/private IPs even with non-ASCII paths
    bad_html = '<video><source src="http://127.0.0.1/فيديو.mp4" type="video/mp4"></video>'
    ext, blocked, _ = ea._extract_html5_or_kvs_detail(bad_html, "https://example.com/watch/1")
    assert ext["formats"] == []
    assert isinstance(blocked, PermissionError)


def test_track1_decode_html_bytes_meta_charset_fallback():
    ar_text = "تجربة فيديو عربي"
    payload = f'<html><head><meta charset="windows-1256"></head><body>{ar_text}</body></html>'.encode("windows-1256")
    decoded = ea._decode_html_bytes(payload, "text/html")
    assert ar_text in decoded

    ru_text = "Тестовое видео"
    ru_payload = f'<html><head><meta charset="windows-1251"></head><body>{ru_text}</body></html>'.encode("windows-1251")
    assert ru_text in ea._decode_html_bytes(ru_payload, "")


def test_track1_wp_script_data_trailer_and_extra_data_attrs():
    page_html = (
        '<article class="loop-video thumb-block video-preview-item" data-trailer="https://cdn.example.com/loops/card1.mp4">'
        '<div class="thumb-item"><video data-video="https://cdn.example.com/loops/card2.mp4"></video></div>'
        "</article>"
        '<div id="player" data-hls-src="https://cdn.example.com/main/master.m3u8"></div>'
    )
    res = ea.extract_html5_or_kvs_sources(page_html, "https://example.com/video/77/")
    urls = [f["url"] for f in res["formats"]]
    assert "https://cdn.example.com/main/master.m3u8" in urls
    assert "https://cdn.example.com/loops/card1.mp4" not in urls
    assert "https://cdn.example.com/loops/card2.mp4" not in urls


def test_wave10_naming_suffix_strips_and_arabic_utf8():
    assert mn.strip_site_branding_suffix("Documentary Episode - Al Jazeera") == "Documentary Episode"
    assert mn.strip_site_branding_suffix("Classic Film | RetroFlix.org") == "Classic Film"
    assert mn.strip_site_branding_suffix("Sample Clip - Euronews.com") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip | TRT World") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip - SexArab.art") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip | XXXArab.org") == "Sample Clip"
    assert mn.strip_site_branding_suffix("مقطع وثائقي - Euronews") == "مقطع وثائقي"
    assert mn.sanitize_title_stem("مقطع وثائقي\u200f - RetroFlix.org") == "مقطع وثائقي"
    # Generic stems stay intact without escaped TLD
    assert mn.strip_site_branding_suffix("Movie Night - Hentai") == "Movie Night - Hentai"
