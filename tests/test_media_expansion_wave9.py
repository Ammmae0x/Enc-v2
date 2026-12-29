"""100% offline regression suite for Wave 9 Adult 4x-Scale Expansion & Track 1 CMS Unlocks."""

from __future__ import annotations

import ast
import html as html_lib
import json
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


def _kvs_obfuscate_for_test(real_hash: str, license_code: str) -> str:
    """Inverse of `_kvs_decode_stdlib` permutation to construct deterministic test vectors."""
    lc = license_code.replace("$", "")
    license_values = [int(ch) for ch in lc]
    modlicense = lc.replace("0", "1")
    center = len(modlicense) // 2
    front = int(modlicense[: center + 1])
    back = int(modlicense[center:])
    mod_str = str(4 * abs(front - back))[: center + 1]
    token = [
        (license_values[idx + off] + cur) % 10
        for idx, cur in enumerate(map(int, mod_str))
        for off in range(4)
        if idx + off < len(license_values)
    ]
    hash_len = 32
    indices = list(range(hash_len))
    accum = 0
    for src in range(hash_len - 1, -1, -1):
        accum += token[src]
        dest = (src + accum) % hash_len
        indices[src], indices[dest] = indices[dest], indices[src]
    obf = [""] * hash_len
    for pos, orig_idx in enumerate(indices):
        obf[orig_idx] = real_hash[pos]
    return "".join(obf)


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
def test_wave9_pure_stdlib_and_isolated_import(rel_path: str):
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
def test_wave9_no_eval_exec_compile_or_dunder_import(rel_path: str):
    path = REPO_ROOT / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = {"eval", "exec", "compile", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden, (
                f"Forbidden call {node.func.id}() at {rel_path}:{node.lineno}"
            )


# ---------------------------------------------------------------------------
# 2. Wave 9 registry invariants, mirrors, policies & naming
# ---------------------------------------------------------------------------


def test_wave9_registry_counts_disjoint_and_safe():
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
    assert len(mr.TIER1_TUBE_DOMAINS) + len(mr.TIER2_TUBE_DOMAINS) + len(mr.TIER3_KVS_DOMAINS) == 3597
    assert len(mr.TIER4_SOCIAL_DOMAINS) == 3238
    assert len(mr.TIER5_FILEHOST_DOMAINS) == 283
    assert len(mr.ALL_EXTRACTOR_DOMAINS) == 7118
    assert len(mr.WAVE9_TIER1_MIRROR_DOMAINS) == 112
    assert len(mr.WAVE9_TIER2_DOMAINS) == 1414
    assert len(mr.WAVE9_TIER3_DOMAINS) == 256
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31
    assert len(ea._KVS_FALLBACK_DOMAINS) == 3087
    assert len(mr._REQUIRED_REFERER_POLICIES) == 116
    assert len(ea._NO_REFERER_DOMAINS) == 19

    # Ensure zero Tier 1 built-in domains leaked into _KVS_FALLBACK_DOMAINS
    assert not (set(mr.WAVE9_TIER1_MIRROR_DOMAINS) & ea._KVS_FALLBACK_DOMAINS_SET)

    # Confirm audited unsafe, non-adult, sample, clone-farm, and excluded hosts stay absent.
    for blocked in (
        "videosrc.net",
        "godtube.com",
        "dogsanimaltubeporn.com",
        "fuckinganimaltube.top",
        "zoojizz.com",
        "fapgoat.com",
        "drunkenstepfather.com",
        "cumswappingsis.tube",
        "sisterporn.tv",
        "familyporn.tv",
        "forcedcinema.net",
        "gaypornforced.net",
        "gayrevenge.org",
        "gayyoungperps.com",
        "1boyz.com",
        "asianboys.net",
        "boysgayxxx.com",
        "boystubeporn.com",
        "slack.com",
        "wafb.com",
        "investigatetv.com",
        "safety.google",
        "vivaldi.com",
        "replit.com",
        "cloudinary.com",
        "runthegauntlet.org",
        "deepswapface.ai",
        "razdevai.com",
        "vrporn.com",
        "x-art.com",
        "porndig.com",
        "sick-r.com",
        "luckyladyla.com",
        "weekendwrestling.com",
        "desipapa.tv",
        "rusvideos.cc",
        "pornokaef.cc",
        "bubblecum.com",
        "notfans.com",
        "analpornos.cc",
    ):
        assert blocked not in mr.ALL_EXTRACTOR_DOMAINS, f"Blocked host {blocked!r} present"

    # Spot-check live-verified Wave 9 hosts across tiers
    for h in ("pornhub.co", "redtube.co", "xhamster1.tv", "thumbzilla.net"):
        assert h in mr.TIER1_TUBE_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/view_video.php") == "tier1_tube"
    for h in ("bucetaflix.com", "kantotflix.ph", "kingbokep.cc", "xmoviesforyou.top"):
        assert h in mr.TIER2_TUBE_DOMAINS_SET
        assert h in ea._KVS_FALLBACK_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/watch/1") == "tier2_tube"
    for h in ("milkgay.com", "pussiesgif.com", "txxx.tv"):
        assert h in mr.TIER3_KVS_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/videos/1/test/") == "tier3_kvs"


def test_wave9_mirror_map_flat_and_canonicalizes():
    assert len(mr._MIRROR_MAP) == 924
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        chained = mr._MIRROR_MAP.get(target)
        assert chained is None or chained == target, (
            f"Mirror chain detected: {alias} -> {target} -> {chained}"
        )

    assert mr.canonicalize_mirror_host("pornhub.co") == "pornhub.com"
    assert mr.canonicalize_mirror_host("redtube.co") == "redtube.com"
    assert mr.canonicalize_mirror_host("xhamster1.tv") == "xhamster.com"
    assert mr.canonicalize_mirror_host("txxx.tv") == "txxx.com"
    assert mr.canonicalize_mirror_host("strip2.me") == "strip2.co"
    assert mr.canonicalize_dedup_url("https://txxx.tv/videos/123/test/") == mr.canonicalize_dedup_url(
        "https://www.txxx.com/videos/123/test/"
    )


def test_wave9_policies_precedence_and_lookup_latency():
    # Merged _POLICY_OR_TIER_MAP must preserve parent policy over child tier entry
    vod_pol = mr.get_host_policy("https://vod.sooplive.com/player/123")
    assert vod_pol.tier == "tier4_social"
    assert vod_pol.range_connections == 2
    assert vod_pol.concurrent_fragments == 4
    assert vod_pol.throttle_backoff_s == 2.0

    # Empirical Wave 9 Referer-required HLS host capped at rc=2, cf=4, throttle_backoff_s=2.0
    xm_pol = mr.get_host_policy("https://xmoviesforyou.top/video/123/")
    assert xm_pol.tier == "tier2_tube"
    assert xm_pol.range_connections == 2
    assert xm_pol.concurrent_fragments == 4
    assert xm_pol.referer == "https://xmoviesforyou.top/"
    assert xm_pol.origin == "https://xmoviesforyou.top"
    assert xm_pol.throttle_backoff_s == 2.0

    # Empirical Wave 9 Referer-required MP4 hosts
    for dom, expected_origin in (
        ("pornaar.com", "https://pornaar.com"),
        ("olderfinger.com", "https://www.olderfinger.com"),
        ("porno-rus.com", "https://sex.porno-rus.com"),
        ("milkgay.com", "https://milkgay.com"),
    ):
        pol = mr.get_host_policy(f"https://{dom}/v/1")
        assert pol.referer == f"{expected_origin}/"
        assert pol.origin == expected_origin

    # Frozen __slots__ HostPolicy semantics preserved
    assert isinstance(xm_pol, mr.HostPolicy)
    assert hash(xm_pol) == hash(mr.get_host_policy("https://www.xmoviesforyou.top/other"))
    with pytest.raises(AttributeError):
        xm_pol.range_connections = 8  # type: ignore[misc]

    # Latency budget sanity check (full budget <= 6 us/call measured in python3 -I -S)
    urls = [
        "https://www.pornhub.com/view_video.php?viewkey=ph1",
        "https://xmoviesforyou.top/v/1",
        "https://bucetaflix.com/v/2",
        "https://unknown-example.test/v/3",
    ]
    for u in urls:
        mr.get_host_policy(u)
    t0 = time.perf_counter()
    for i in range(8000):
        mr.get_host_policy(urls[i & 3])
    us_per_call = (time.perf_counter() - t0) * 1e6 / 8000
    assert us_per_call < 12.0, f"get_host_policy regressed: {us_per_call:.2f} us/call"


def test_wave9_naming_suffix_strips():
    assert mn.strip_site_branding_suffix("Sample Clip - BucetaFlix.com") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip | KantotFlix.ph") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip - KingBokep.cc") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip | XMoviesForYou.top") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip - Rule34Vault.com") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip | TheThotHub.com") == "Sample Clip"
    # Generic stems must NOT strip without their escaped TLD
    assert mn.strip_site_branding_suffix("Evening Talk - Daddies") == "Evening Talk - Daddies"
    assert mn.strip_site_branding_suffix("Match Recap - MixedWrestling") == "Match Recap - MixedWrestling"


# ---------------------------------------------------------------------------
# 3. Track 1 — KVS decode, HTML5 CMS unlocks, srcdoc, preview separation & SSRF
# ---------------------------------------------------------------------------


def test_track1_kvs_function0_decode_standard_nonstandard_and_escaped():
    lc = "$9876543210123456"
    real_hash = "0123456789abcdefdeadbeefcafebabe"
    obf_hash = _kvs_obfuscate_for_test(real_hash, lc)

    # Standard get_file/<srv>/<hash>/ path
    obf_std = f"function/0/https://cdn.example.com/get_file/5/{obf_hash}/12000/12345/12345_720p.mp4/"
    decoded_std = ea._kvs_decode_stdlib(obf_std, lc)
    assert f"/{real_hash}/" in decoded_std

    # Non-standard hash segment offset (extra segment before 32-hex hash)
    obf_alt = f"function/0/https://cdn.example.com/get_file/5/sub/{obf_hash}/12345_1080p.mp4/"
    decoded_alt = ea._kvs_decode_stdlib(obf_alt, lc)
    assert f"/{real_hash}/" in decoded_alt

    # JSON-escaped slashes inside flashvars block
    escaped_url = obf_std.replace("/", r"\/")
    page_html = (
        '<script>var flashvars = {'
        f'"license_code": "{lc}", '
        f'"video_alt_url2": "{escaped_url}", '
        '"video_alt_url2_text": "720p"'
        '};</script>'
    )
    res = ea.extract_html5_or_kvs_sources(page_html, "https://example.com/videos/12345/clip/")
    urls = [f["url"] for f in res["formats"]]
    assert any(f"/{real_hash}/" in u and "12345_720p.mp4" in u for u in urls)


def test_track1_microdata_videojs_nested_jsonld_and_players():
    # HTML Microdata + <video-js>
    html_micro = (
        '<div itemscope itemtype="http://schema.org/VideoObject">'
        '<meta itemprop="name" content="Studio Sample Clip" />'
        '<meta itemprop="contentUrl" content="https://cdn.example.com/media/main_720p.mp4" />'
        '<link itemprop="embedUrl" href="https://embed.example.com/embed/video/42" />'
        '</div>'
        '<video-js data-setup=\'{"sources":[{"src":"https://cdn.example.com/media/vjs_1080p.mp4","type":"video/mp4"}]}\'></video-js>'
    )
    res_micro = ea.extract_html5_or_kvs_sources(html_micro, "https://example.com/watch/42")
    urls = [f["url"] for f in res_micro["formats"]]
    assert "https://cdn.example.com/media/main_720p.mp4" in urls
    assert "https://cdn.example.com/media/vjs_1080p.mp4" in urls
    embeds = ea.extract_embed_iframe_candidates(html_micro, "https://example.com/watch/42")
    assert "https://embed.example.com/embed/video/42" in embeds

    # Nested JSON-LD @graph -> mainEntity -> VideoObject
    ld = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "WebPage",
                "mainEntity": {
                    "@type": "VideoObject",
                    "name": "Nested Clip",
                    "contentUrl": "https://cdn.example.com/ld/nested_720p.mp4",
                    "embedUrl": "https://example.com/embed/99",
                },
            }
        ],
    }
    html_ld = f'<script type="application/ld+json">{json.dumps(ld)}</script>'
    nodes = ea._iter_json_ld_video_nodes([json.dumps(ld)])
    assert len(nodes) == 1
    assert nodes[0]["contentUrl"] == "https://cdn.example.com/ld/nested_720p.mp4"
    res_ld = ea.extract_html5_or_kvs_sources(html_ld, "https://example.com/watch/99")
    assert any(f["url"] == "https://cdn.example.com/ld/nested_720p.mp4" for f in res_ld["formats"])

    # MediaElement & Plyr JS init with escaped slashes
    html_players = (
        '<script>'
        'new MediaElementPlayer("vid", {src: "https:\\/\\/cdn.example.com\\/me\\/clip_720p.mp4"});'
        'new Plyr("#p", {sources: [{src: "https:\\/\\/cdn.example.com\\/plyr\\/clip_1080p.m3u8", type: "application/x-mpegURL"}]});'
        '</script>'
    )
    res_pl = ea.extract_html5_or_kvs_sources(html_players, "https://example.com/watch/5")
    pl_urls = [f["url"] for f in res_pl["formats"]]
    assert "https://cdn.example.com/me/clip_720p.mp4" in pl_urls
    assert "https://cdn.example.com/plyr/clip_1080p.m3u8" in pl_urls


def test_track1_iframe_srcdoc_non_recursive_and_preview_separation():
    inner = (
        '<video controls>'
        '<source src="https://cdn.example.com/wp/full_720p.mp4" type="video/mp4" />'
        '</video>'
    )
    nested_evil = (
        '<video><source src="https://cdn.example.com/wp/should_not_recurse.mp4" type="video/mp4" /></video>'
    )
    inner_with_nested = inner + f'<iframe srcdoc="{html_lib.escape(nested_evil, quote=True)}"></iframe>'
    page = (
        '<div class="thumb-item related-videos">'
        '<video data-video="https://cdn.example.com/thumb_vid/preview_hover.mp4"></video>'
        '</div>'
        f'<iframe srcdoc="{html_lib.escape(inner_with_nested, quote=True)}"></iframe>'
    )
    res = ea.extract_html5_or_kvs_sources(page, "https://example.com/video/7")
    urls = [f["url"] for f in res["formats"]]
    assert "https://cdn.example.com/wp/full_720p.mp4" in urls
    assert "https://cdn.example.com/wp/should_not_recurse.mp4" not in urls
    assert "https://cdn.example.com/thumb_vid/preview_hover.mp4" not in urls


def test_track1_ssrf_guards_and_kvs_adapter_suitable():
    for bad_url in (
        "http://127.0.0.1/video.mp4",
        "http://localhost/video.mp4",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal.mp4",
        "http://192.168.1.1/cam.m3u8",
        "file:///etc/passwd",
        "ftp://example.com/video.mp4",
    ):
        with pytest.raises(Exception):
            ea._validate_public_http_url(bad_url)

    ie = ea.KvsHtml5AdapterIE
    assert ie.suitable("https://bucetaflix.com/videos/123/test/") is True
    assert ie.suitable("https://txxx.tv/videos/123/test/") is True
    assert ie.suitable("https://xxbrits.tv/videos/123/test/") is True
    assert ie.suitable("https://pornhub.co/view_video.php?viewkey=ph123") is False
    assert ie.suitable("https://unrelated-unknown-site.example/v/1") is False
