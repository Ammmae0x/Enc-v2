"""100% offline regression suite for Wave 3 Mega Compatibility Expansion (1,891 domains)."""

from __future__ import annotations

import ast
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


# ---------------------------------------------------------------------------
# 1. Pure-stdlib AST + isolated `python3 -I` loader invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    [
        "bot/utils/media_registry.py",
        "bot/utils/media_naming.py",
    ],
)
def test_wave3_pure_stdlib_and_isolated_import(rel_path: str):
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
# 2. Registry scale, disjointness, mirror integrity, Bunkr sync & anti-spoof
# ---------------------------------------------------------------------------


def test_wave3_registry_disjoint_unique_and_scale():
    tiers = {
        "tier1_tube": mr.TIER1_TUBE_DOMAINS,
        "tier2_tube": mr.TIER2_TUBE_DOMAINS,
        "tier3_kvs": mr.TIER3_KVS_DOMAINS,
        "tier4_social": mr.TIER4_SOCIAL_DOMAINS,
        "tier5_filehost": mr.TIER5_FILEHOST_DOMAINS,
    }
    seen: dict[str, str] = {}
    for tier_name, domains in tiers.items():
        assert len(domains) == len(set(domains)), f"Duplicate within {tier_name}"
        for d in domains:
            assert d == d.lower().strip()
            assert not d.startswith("www.")
            assert d not in seen, f"Duplicate domain {d!r} across {seen[d]} and {tier_name}"
            seen[d] = tier_name

    assert set(seen) == set(mr.ALL_EXTRACTOR_DOMAINS)
    assert len(mr.ALL_EXTRACTOR_DOMAINS) >= 1650
    assert len(mr.ALL_EXTRACTOR_DOMAINS) == 5639
    assert len(mr.TIER1_TUBE_DOMAINS) == 241
    assert len(mr.TIER2_TUBE_DOMAINS) == 2612
    assert len(mr.TIER3_KVS_DOMAINS) == 371
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 2281
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 134

    # Forensically excluded promo/trailer/loop/dead/nginx-stub domains stay absent
    for excluded in (
        "vrporn.com",
        "pornworld.com",
        "leakgirls.com",
        "bunkr.lu",
        "bunkr.is",
        "jckmusic.duckdns.org",
        "greaternyace.sharepoint.com",
        "lut-my.sharepoint.com",
    ):
        assert excluded not in mr.ALL_EXTRACTOR_DOMAINS


def test_wave3_bunkr_sync_and_mirrors():
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31
    wave3_bunkr = ("bunkr.at", "bunkr.bi", "bunkr.by", "bunkr.cm", "bunkr.cx", "bunkr.lv")
    for domain in wave3_bunkr:
        assert domain in mr.BUNKR_DOMAINS
        assert domain in mr.TIER5_FILEHOST_DOMAINS_SET
        assert mr.canonicalize_mirror_host(domain) == "bunkr.cr"
        assert mr.dedup_url_key(f"https://{domain}/f/sample123") == mr.dedup_url_key(
            "https://bunkr.cr/f/sample123"
        )
        assert fe.BunkrAlbumIE.suitable(f"https://{domain}/a/abc12345")
        assert fe.BunkrIE.suitable(f"https://{domain}/f/abc12345")
        pol = mr.get_host_policy(f"https://{domain}/f/abc12345")
        assert pol.tier == "tier5_bunkr"
        assert pol.range_connections == 2
        assert pol.referer == "https://bunkr.cr/"


def test_wave3_mirror_map_flat_and_verified():
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        if alias != target:
            assert target not in mr._MIRROR_MAP or mr._MIRROR_MAP[target] == target, (
                f"Chained mirror detected: {alias} -> {target} -> {mr._MIRROR_MAP[target]}"
            )

    assert len(mr._MIRROR_MAP) == 749
    for d in (
        "xhamster11.desi",
        "xhamster12.desi",
        "xhamster14.desi",
        "xhamster15.desi",
        "xhamster16.desi",
        "xhamster17.desi",
        "xhadult.com",
        "xhreal.com",
    ):
        assert mr.canonicalize_mirror_host(d) == "xhamster.com"
        assert mr.classify_host_tier(f"https://{d}/videos/test-123") == "tier1_tube"

    assert mr.canonicalize_mirror_host("xvideos.in") == "xvideos.com"
    assert mr.canonicalize_mirror_host("imgur.io") == "imgur.com"
    assert mr.canonicalize_mirror_host("odysee.tv") == "odysee.com"

    for cw in (
        "camwhores.boo",
        "camwhores.center",
        "camwhores.city",
        "camwhores.codes",
        "camwhores.company",
        "camwhores.earth",
        "camwhores.expert",
        "camwhores.fail",
        "camwhores.global",
        "camwhores.gold",
        "camwhores.media",
        "camwhores.money",
        "camwhores.place",
        "camwhores.pub",
        "camwhores.review",
        "camwhores.rip",
        "camwhores.services",
        "camwhores.show",
        "camwhores.support",
        "camwhores.team",
        "camwhores.tips",
        "camwhores.tools",
        "camwhores.trade",
        "camwhores.watch",
    ):
        assert mr.canonicalize_mirror_host(cw) == "camwhores.tv"
        assert mr.dedup_url_key(f"https://{cw}/videos/999/clip/") == mr.dedup_url_key(
            "https://camwhores.tv/videos/999/clip/"
        )


def test_wave3_suffix_collision_guards():
    sample_new = (
        "sakugabooru.com",
        "xbooru.com",
        "hentaisea.com",
        "hentaiworld.me",
        "pornwex.tv",
        "recordbate.com",
        "tubitv.com",
        "bravotv.com",
        "senate.gov",
        "archive.fosdem.org",
        "plus.nasa.gov",
        "video.sadmin.io",
        "watch.ocaml.org",
        "bunkr.lv",
        "coverr.co",
        "ifunny.co",
    )
    for d in sample_new:
        assert mr.host_matches(d, mr.ALL_EXTRACTOR_DOMAINS) is True
        assert mr.host_matches(f"www.{d}", mr.ALL_EXTRACTOR_DOMAINS) is True
        assert mr.host_matches(f"evil{d}", mr.ALL_EXTRACTOR_DOMAINS) is False
        assert mr.host_matches(f"not-{d}", mr.ALL_EXTRACTOR_DOMAINS) is False
    # Redundant senate subdomains covered by apex senate.gov
    assert mr.host_matches("aging.senate.gov", mr.ALL_EXTRACTOR_DOMAINS) is True
    assert mr.host_matches("banking.senate.gov", mr.ALL_EXTRACTOR_DOMAINS) is True
    assert mr.host_matches("help.senate.gov", mr.ALL_EXTRACTOR_DOMAINS) is True


# ---------------------------------------------------------------------------
# 3. Wave 3 Referer traps, throttle step-downs, KVS HD unlocks & branding cleanup
# ---------------------------------------------------------------------------


def test_wave3_required_referer_and_throttle_policies():
    pw = mr.get_host_policy("https://pornwex.tv/video/12345/")
    assert pw == mr.HostPolicy(
        tier="tier2_tube",
        range_connections=4,
        concurrent_fragments=6,
        referer="https://www.pornwex.tv/",
        origin="https://www.pornwex.tv",
    )
    assert mr.get_host_policy("https://www.pornwex.tv/video/12345/").origin == "https://www.pornwex.tv"

    cb = mr.get_host_policy("https://cellebrite.com/en/video/demo/")
    assert cb == mr.HostPolicy(
        tier="tier4_social",
        range_connections=4,
        concurrent_fragments=6,
        referer="https://play.vidyard.com/",
        origin="https://play.vidyard.com",
    )

    rb = mr.get_host_policy("https://recordbate.com/videos/demo/")
    assert rb.tier == "tier2_tube"
    assert rb.range_connections == 2
    assert rb.concurrent_fragments == 4
    assert rb.throttle_backoff_s == 2.0


def test_wave3_kvs_fallback_domains():
    wave3_kvs = (
        "camshows.tv",
        "fau.tv",
        "furbooru.org",
        "hentaiworld.me",
        "jizzonme.org",
        "manebooru.art",
        "nudez.com",
        "pornway.com",
        "pornwex.tv",
        "rule34.us",
        "tantabus.ai",
        "xxxvogue.net",
    )
    assert len(ea._KVS_FALLBACK_DOMAINS) == 2725
    for host in wave3_kvs:
        assert host in ea._KVS_FALLBACK_DOMAINS
        assert host in mr.ALL_EXTRACTOR_DOMAINS
        assert ea.KvsHtml5AdapterIE.suitable(f"https://{host}/video/123/sample")


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("A road through the hills - Free Stock Video Footage | Coverr (1)", "A road through the hills"),
        ("That was definitely*personal - iFunny (1)", "That was definitely*personal"),
        ("Sample Clip - manporn.xxx (1)", "Sample Clip"),
        ("Fun Clip - Free Gay Porn Video | MyGayTube", "Fun Clip"),
        ("Animated Short - Rule 34 World (1)", "Animated Short"),
        ("Animated Short - Rule 34 XYZ (1)", "Animated Short"),
        ("Sample Scene | XXXVogue", "Sample Scene"),
    ],
)
def test_wave3_site_branding_suffix_stripping(raw_title: str, expected: str):
    assert mn.strip_site_branding_suffix(raw_title) == expected


# ---------------------------------------------------------------------------
# 4. O(1) lookup performance sanity check at 1,891 domains
# ---------------------------------------------------------------------------


def test_wave3_lookup_performance_sanity():
    sample_urls = [
        "https://www.xvideos.com/video.abc/demo",
        "https://video.sadmin.io/w/abcd1234",
        "https://pornwex.tv/video/42/demo",
        "https://recordbate.com/videos/42/demo",
        "https://bunkr.lv/f/abc12345",
        "https://unlisted.example.org/watch/1",
    ]
    sample_hosts = [
        "www.xvideos.com",
        "video.sadmin.io",
        "camwhores.watch",
        "evilxvideos.com",
        "sakugabooru.com",
        "unlisted.example.org",
    ]
    n_iters = 5000
    t0 = time.perf_counter()
    for i in range(n_iters):
        mr.get_host_policy(sample_urls[i % len(sample_urls)])
    gp_us = (time.perf_counter() - t0) * 1e6 / n_iters

    t1 = time.perf_counter()
    for i in range(n_iters):
        mr.host_matches(sample_hosts[i % len(sample_hosts)], mr.ALL_EXTRACTOR_DOMAINS)
    hm_us = (time.perf_counter() - t1) * 1e6 / n_iters

    # Generous CI-safe bounds (strict 5 µs / 2 µs targets verified in dedicated benchmark).
    assert gp_us < 25.0, f"get_host_policy regression: {gp_us:.2f} µs/call"
    assert hm_us < 10.0, f"host_matches regression: {hm_us:.2f} µs/call"
