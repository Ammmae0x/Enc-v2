"""100% offline regression suite for Wave 11 Deep Extraction, Legal TV/News Scale,
Track 3 Empirical Tuning & Existing-Host Healing.
"""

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
def test_wave11_pure_stdlib_and_isolated_import(rel_path: str):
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
def test_wave11_no_eval_exec_compile_or_dunder_import(rel_path: str):
    path = REPO_ROOT / rel_path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    forbidden = {"eval", "exec", "compile", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden, (
                f"Forbidden call {node.func.id}() at {rel_path}:{node.lineno}"
            )


# ---------------------------------------------------------------------------
# 2. Wave 11 registry invariants, safety exclusions, mirrors & Track 3
# ---------------------------------------------------------------------------


def test_wave11_registry_counts_disjoint_and_safe():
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
    assert len(mr.WAVE11_TIER1_MIRROR_DOMAINS) == 10
    assert len(mr.WAVE11_PEERTUBE_DOMAINS) == 11
    assert len(mr.WAVE11_OWNCAST_DOMAINS) == 98
    assert mr.BUNKR_DOMAINS == fe.BUNKR_DOMAINS
    assert len(mr.BUNKR_DOMAINS) == 31
    assert len(ea._KVS_FALLBACK_DOMAINS) == 3087
    assert len(mr._REQUIRED_REFERER_POLICIES) == 116
    assert len(ea._NO_REFERER_DOMAINS) == 19

    # Tier 1 built-in mirrors stay out of _KVS_FALLBACK_DOMAINS
    assert not (set(mr.WAVE11_TIER1_MIRROR_DOMAINS) & ea._KVS_FALLBACK_DOMAINS_SET)

    # Confirm unsafe, AI deepnude, cam, piracy, clone-farm, corporate, dead/410, and prior exclusions stay absent
    for blocked in (
        # Prior-wave hard exclusions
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
        "tube8.es",
        "peertube.cirkau.art",
        "peertube.gegeweb.eu",
        "peertube.martiabernathey.com",
        # Wave 11 manual safety / anti-clone / AI / farm / corporate / 410 drops
        "beastialitypornmovie.com",
        "dogporn.net",
        "drunkenstepfather.com",
        "familystrokeshd.com",
        "oopsfamily.com",
        "xpuretaboo.com",
        "deflorationporn.com",
        "deep-nudes.com",
        "nsfwimg2video.com",
        "razdevai.com",
        "xmodeai.org",
        "goloveai.com",
        "ai.cherrizz.com",
        "model.xlovecam.com",
        "onlyleaks.me",
        "spicyleakx.com",
        "kz-sex.top",
        "kazporn.uzbek-seks.cc",
        "fapguru.site",
        "porr.cz",
        "porr-group.com",
        "polskasex.com",
        "mywonderdoll.com",
        "videosdex.net",
        "anthropic.com",
        "kpmg.com",
        "slack.com",
        "analhq.com",
        "asianbabesex.com",
        "javgirls.info",
        "dlaciebie.tv",
        "mekameleen.tv",
        "fapgoat.com",
        "gaia.com",
        "medici.tv",
        "mytube.freeroam.cc",
        "nasa.gov",
        "peertube.vesdia.eu",
        "tube.ar.hn",
        "tube.sbcloud.cc",
        "video.greenmycity.eu",
        "videos.kuoushi.com",
        "wafb.com",
    ):
        assert blocked not in mr.ALL_EXTRACTOR_DOMAINS, f"Blocked host {blocked!r} leaked"

    # Spot-check live-verified Wave 11 hosts across all tiers
    for h in ("biqle.org", "redtube.cz", "xhamster1.online", "youporngay.org"):
        assert h in mr.TIER1_TUBE_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/view_video.php") == "tier1_tube"
    for h in ("javhdz.tv", "omgjav.com", "pinayporn.xxx", "chinasexvideos.net", "pornozot.com", "fullxxxvideo.net"):
        assert h in mr.TIER2_TUBE_DOMAINS_SET
        assert h in ea._KVS_FALLBACK_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/video/1") == "tier2_tube"
    for h in ("arabporn.fun", "gifinterracial.com", "youxxxtube.dk", "youxxxtube.es", "ahpornogratuit.com"):
        assert h in mr.TIER3_KVS_DOMAINS_SET
        assert h in ea._KVS_FALLBACK_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/videos/1/sample/") == "tier3_kvs"
    for h in ("fox26houston.com", "fox35orlando.com", "20minutes.fr", "digital.rozhlas.cz", "pctipp.ch", "tvrmoldova.md", "knesset.tv", "rmcsport.tv", "nos.nl", "formulatv.com"):
        assert h in mr.TIER4_SOCIAL_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/video/1") == "tier4_social"
    for h in ("v0.trm.md", "videos.tfcconnection.org", "2underground.com", "stream.radiohoogeveen.nl"):
        assert h in mr.TIER5_FILEHOST_DOMAINS_SET
        assert mr.classify_host_tier(f"https://{h}/w/123") == "tier5_filehost"


def test_wave11_mirror_map_flat_and_track3_heals():
    assert len(mr._MIRROR_MAP) == 924
    for alias, target in mr._MIRROR_MAP.items():
        assert alias in mr.ALL_EXTRACTOR_DOMAINS, f"Alias missing: {alias}"
        assert target in mr.ALL_EXTRACTOR_DOMAINS, f"Target missing: {target}"
        chained = mr._MIRROR_MAP.get(target)
        assert chained is None or chained == target, (
            f"Mirror chain detected: {alias} -> {target} -> {chained}"
        )

    # Track 3 existing-host heals (Wave 1-6 permanent canonical redirects)
    assert mr.canonicalize_mirror_host("cooksillustrated.com") == "americastestkitchen.com"
    assert mr.canonicalize_mirror_host("gayboystube.com") == "gayporntube.com"
    assert mr.canonicalize_mirror_host("hornyfap.com") == "hornyfap.tv"

    # New Wave 11 flat canonical mirrors
    assert mr.canonicalize_mirror_host("redtube.cz") == "redtube.com"
    assert mr.canonicalize_mirror_host("xhamster1.online") == "xhamster.com"
    assert mr.canonicalize_mirror_host("youporngay.org") == "youporn.com"
    assert mr.canonicalize_mirror_host("biqle.org") == "redtube.com"
    assert mr.canonicalize_mirror_host("pornozot.com") == "superporn.com"
    assert mr.canonicalize_mirror_host("javhd.pro") == "javhdz.tv"
    assert mr.canonicalize_mirror_host("onlinepc.ch") == "pctipp.ch"
    assert mr.canonicalize_mirror_host("einslive.de") == "wdr.de"
    assert mr.canonicalize_mirror_host("wdr5.de") == "wdr.de"
    assert mr.canonicalize_mirror_host("my20houston.com") == "fox26houston.com"
    assert mr.canonicalize_mirror_host("tv2.hu") == "tv2play.hu"
    assert mr.canonicalize_mirror_host("cbsdfw.com") == "cbsnews.com"
    assert mr.canonicalize_mirror_host("cctv14.cntv.cn") == "tv.cctv.com"


def test_wave11_track3_policies_and_lookup_latency():
    # Explicit HTTP-403 Referer/Origin-required hosts (all sustained rc=4)
    for dom, expected_tier in (
        ("arabporn.fun", "tier3_kvs"),
        ("asiantitsporno.com", "tier2_tube"),
        ("europaplustv.com", "tier4_social"),
        ("gifinterracial.com", "tier3_kvs"),
        ("graymedia.com", "tier4_social"),
        ("javhdz.tv", "tier2_tube"),
        ("omgjav.com", "tier2_tube"),
        ("pinayporn.xxx", "tier2_tube"),
        ("youxxxtube.dk", "tier3_kvs"),
        ("yiddish24.com", "tier4_social"),
        ("zhizn.ru", "tier4_social"),
    ):
        pol = mr.get_host_policy(f"https://{dom}/v/1")
        assert pol.tier == expected_tier
        assert pol.range_connections == 4
        assert pol.referer == f"https://{dom}/"
        assert pol.origin == f"https://{dom}"

    # Explicit HTTP-403 no-Referer overrides
    for dom, expected_tier in (
        ("chinasexvideos.net", "tier2_tube"),
        ("fuq.one", "tier2_tube"),
        ("hotpussy.win", "tier2_tube"),
        ("massageporn.top", "tier2_tube"),
        ("pinaysex.net", "tier2_tube"),
        ("xmilf.cc", "tier2_tube"),
        ("xv-sex.com", "tier2_tube"),
        ("acmilan.com", "tier4_social"),
        ("gzt.com", "tier4_social"),
        ("iltirreno.it", "tier4_social"),
        ("yenisafak.com", "tier4_social"),
    ):
        assert dom in ea._NO_REFERER_DOMAINS
        pol = mr.get_host_policy(f"https://{dom}/v/1")
        assert pol.tier == expected_tier
        assert pol.referer is None
        assert pol.origin is None
        assert pol.range_connections == 4

    # Empirical HTTP-429 / partial-HLS rc=2 hosts
    for dom in ("radiovision.net", "sextavision.cl", "sportsgridradio.com"):
        pol = mr.get_host_policy(f"https://{dom}/stream")
        assert pol.tier == "tier4_social"
        assert pol.range_connections == 2
        assert pol.concurrent_fragments == 4
        assert pol.throttle_backoff_s == 2.0

    # Wave 11 Owncast HLS capped safely at _TIER5_HLS_POLICY
    oc_pol = mr.get_host_policy("https://2underground.com/hls/stream.m3u8")
    assert oc_pol.tier == "tier5_filehost"
    assert oc_pol.range_connections == 2
    assert oc_pol.concurrent_fragments == 4

    urls = [
        "https://www.pornhub.com/view_video.php?viewkey=ph1",
        "https://javhdz.tv/videos/sample/",
        "https://chinasexvideos.net/v/2",
        "https://fox26houston.com/video/123",
    ]
    for u in urls:
        mr.get_host_policy(u)
    t0 = time.perf_counter()
    for i in range(8000):
        mr.get_host_policy(urls[i & 3])
    us_per_call = (time.perf_counter() - t0) * 1e6 / 8000
    assert us_per_call < 12.0, f"get_host_policy regressed: {us_per_call:.2f} us/call"


# ---------------------------------------------------------------------------
# 3. Track 1 — Non-DRM MPD parsing, DRM/XXE rejection, HD ranking, RTL/BiDi
# ---------------------------------------------------------------------------


def test_track1_non_drm_mpd_direct_and_segmented():
    direct_mpd = """<?xml version="1.0" encoding="UTF-8"?>
    <MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT2M30.5S">
      <Period>
        <AdaptationSet mimeType="video/mp4">
          <Representation id="sd" width="640" height="360" bandwidth="800000" codecs="avc1.4d401e">
            <BaseURL>video_360.mp4</BaseURL>
          </Representation>
          <Representation id="hd" width="1920" height="1080" bandwidth="4500000" codecs="avc1.640028">
            <BaseURL>video_1080.mp4</BaseURL>
          </Representation>
          <Representation id="ssrf" width="1280" height="720" bandwidth="2000000">
            <BaseURL>http://127.0.0.1/secret.mp4</BaseURL>
          </Representation>
        </AdaptationSet>
      </Period>
    </MPD>"""
    fmts, dur, is_drm, has_seg = ea._parse_non_drm_mpd(direct_mpd, "https://cdn.example.com/vod/manifest.mpd")
    assert not is_drm
    assert not has_seg
    assert dur == pytest.approx(150.5)
    assert [f["url"] for f in fmts] == [
        "https://cdn.example.com/vod/video_360.mp4",
        "https://cdn.example.com/vod/video_1080.mp4",
    ]
    assert fmts[-1]["height"] == 1080
    assert fmts[-1]["tbr"] == 4500.0

    seg_mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
      <Period><AdaptationSet mimeType="video/mp4">
        <SegmentTemplate media="seg_$Number$.m4s" initialization="init.m4s"/>
        <Representation id="v1" width="1280" height="720" bandwidth="2500000"/>
      </AdaptationSet></Period>
    </MPD>"""
    fmts_s, dur_s, is_drm_s, has_seg_s = ea._parse_non_drm_mpd(seg_mpd, "https://cdn.example.com/live/s.mpd")
    assert fmts_s == []
    assert dur_s == 10.0
    assert not is_drm_s
    assert has_seg_s


@pytest.mark.parametrize(
    "bad_mpd",
    [
        '<MPD><Period><AdaptationSet><ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/></AdaptationSet></Period></MPD>',
        '<MPD><Period><AdaptationSet><ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/></AdaptationSet></Period></MPD>',
        '<MPD><Period><AdaptationSet><cenc:pssh>AAAA</cenc:pssh></AdaptationSet></Period></MPD>',
        '<MPD><Period><AdaptationSet><mspr:pro>playready</mspr:pro></AdaptationSet></Period></MPD>',
        '<MPD><Period><AdaptationSet><!-- fairplay -->skd://key</AdaptationSet></Period></MPD>',
    ],
)
def test_track1_mpd_rejects_drm_manifests(bad_mpd: str):
    fmts, dur, is_drm, has_seg = ea._parse_non_drm_mpd(bad_mpd, "https://cdn.example.com/drm/m.mpd")
    assert fmts == []
    assert dur is None
    assert is_drm is True
    assert has_seg is False


def test_track1_mpd_rejects_xxe_doctype():
    xxe = '<!DOCTYPE mpd [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><MPD><Period/></MPD>'
    fmts, dur, is_drm, has_seg = ea._parse_non_drm_mpd(xxe, "https://cdn.example.com/x.mpd")
    assert fmts == []
    assert dur is None
    assert is_drm is False
    assert has_seg is False


def test_track1_hd_ranking_and_decoy_filesize_rejection():
    page_html = (
        '<video poster="https://cdn.example.com/thumb.jpg" controls>'
        '<source src="https://cdn.example.com/tiny.mp4" type="video/mp4" data-size-bytes="120000">'
        '<source src="https://cdn.example.com/sd_480.mp4" type="video/mp4" label="480p">'
        '<source src="https://cdn.example.com/hd_1080.mp4" type="video/mp4" label="1080p">'
        "</video>"
    )
    res = ea.extract_html5_or_kvs_sources(page_html, "https://example.com/watch/99")
    urls = [f["url"] for f in res["formats"]]
    assert "https://cdn.example.com/tiny.mp4" not in urls
    # yt-dlp picks the last entry as highest quality
    assert urls[-1] == "https://cdn.example.com/hd_1080.mp4"
    assert res["thumbnail"] == "https://cdn.example.com/thumb.jpg"

    # Format quality key ordering: HD >=720p > adaptive manifest (h==0) > SD > unknown progressive
    sd = {"url": "https://cdn.example.com/sd.mp4", "height": 480}
    unk = {"url": "https://cdn.example.com/raw.mp4"}
    hls = {"url": "https://cdn.example.com/master.m3u8", "protocol": "m3u8_native"}
    hd = {"url": "https://cdn.example.com/hd.mp4", "height": 720}
    ordered = sorted([hd, hls, sd, unk], key=lambda f: ea._format_quality_sort_key(f, rank=2))
    assert ordered == [unk, sd, hls, hd]


def test_track1_bidi_title_h1_duration_and_kvs_json_escapes():
    assert ea._clean_bidi_title("  \u202bتقرير\u200f   إخباري &amp; مباشر\u202c  ") == "تقرير إخباري & مباشر"
    assert ea._parse_duration_any("PT1H2M3.5S") == pytest.approx(3723.5)
    assert ea._parse_duration_any("05:42") == 342.0
    assert ea._parse_duration_any("1:02:03") == 3723.0
    assert ea._parse_duration_any("999999999") is None

    # <h1> fallback when <title> and og:title are absent, plus meta video:duration
    html_rtl = (
        '<meta property="video:duration" content="PT4M15S">'
        "<h1>\u200fتقرير وثائقي\u202c</h1>"
        '<video poster="https://cdn.example.com/p.jpg">'
        '<source src="https://cdn.example.com/v.mp4" type="video/mp4">'
        "</video>"
    )
    res = ea.extract_html5_or_kvs_sources(html_rtl, "https://example.com/ar/1")
    assert res["title"] == "تقرير وثائقي"
    assert res["duration"] == 255.0
    assert res["thumbnail"] == "https://cdn.example.com/p.jpg"

    # KVS JSON-escaped \u002F and \u0026 URLs + /embedframe/ detection
    kvs_html = (
        "<script>let flashvars = {"
        "video_url: 'https:\\u002F\\u002Fcdn.example.com\\u002Fget_file\\u002F1\\u002Fv.mp4?a=1\\u0026b=2'"
        "};</script>"
    )
    res_kvs = ea.extract_html5_or_kvs_sources(kvs_html, "https://example.com/videos/1/")
    assert any(f["url"] == "https://cdn.example.com/get_file/1/v.mp4?a=1&b=2" for f in res_kvs["formats"])
    assert ea._EMBED_HINT_RE.search("https://example.com/embedframe/12345")


def test_wave11_naming_suffix_strips():
    assert mn.strip_site_branding_suffix("Evening Report - Fox26Houston.com") == "Evening Report"
    assert mn.strip_site_branding_suffix("Breaking News | HawaiiNewsNow.com") == "Breaking News"
    assert mn.strip_site_branding_suffix("Match Highlights - RMC Sport") == "Match Highlights"
    assert mn.strip_site_branding_suffix("Sample Clip | JavHDZ.tv") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip - YouXXXTube.dk") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip - ArabPorn.fun") == "Sample Clip"
    assert mn.strip_site_branding_suffix("Sample Clip | TVRMoldova.md") == "Sample Clip"
    assert mn.strip_site_branding_suffix("تقرير مباشر - Knesset.tv") == "تقرير مباشر"
    # Generic stems stay intact without escaped TLD
    assert mn.strip_site_branding_suffix("Night Drive - ArabPorn") == "Night Drive - ArabPorn"
