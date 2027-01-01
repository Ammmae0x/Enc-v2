"""Regression tests for 12k queue scaling, playlist disambiguation, KiB progress, and leased temp cleanup."""

import hashlib
from pathlib import Path

from bot.utils import queue_scheduler, queue_utils
from bot.web import api
from bot.workers.encoders import encode_progress


def test_job_host_fast_path_matches_urlsplit_semantics():
    cases = [
        ("https://WWW.Example.ORG/watch?v=1", "example.org"),
        ("http://sub.example.net/a#b", "sub.example.net"),
        ("https://example.org:8443/video.mkv", "example.org"),
        ("https://example.org:99999/badport.mkv", "example.org"),
        ("https://user:pass@example.org/file.mkv", "example.org"),
        ("https://münchen.example/clip.mkv", "xn--mnchen-3ya.example"),
        ("ftp://example.org/clip.mkv", ""),
        ("https://[::1]:8080/x", "::1"),
        ("https://exa\tmple.org/x", "example.org"),
        ("https://exa\nmple.org/x", "example.org"),
        ("https://exa\rmple.org/x", "example.org"),
        ("https://a..b/x", ""),
        ("https://" + "a" * 64 + ".example/x", ""),
        ("https://example.org./x", "example.org"),
        ("", ""),
    ]
    for url, expected in cases:
        entry = ["x.mkv", (1, None), ("", None, ("aria2", "None"), None, (True, url))]
        assert queue_scheduler.job_host(entry, {}) == expected, url
        assert queue_scheduler.job_host(entry, {"yt_url": url}) == expected, url


def test_job_host_does_not_cache_sensitive_url_fallbacks():
    queue_scheduler._normalize_authority.cache_clear()
    assert queue_scheduler.job_host(None, {"yt_url": "https://user:secret@example.org:8443/x?token=test"}) == "example.org"
    assert queue_scheduler._normalize_authority.cache_info().currsize == 0
    assert not hasattr(queue_scheduler._normalize_host, "cache_info")
    for i in range(10):
        assert queue_scheduler.job_host(None, {"yt_url": f"https://example.org/x?token={i}"}) == "example.org"
    info = queue_scheduler._normalize_authority.cache_info()
    assert info.currsize == 1 and info.hits == 9


def test_identity_cache_distinguishes_bool_and_int():
    api._IDENTITY_CACHE.clear()
    h_int = api.identity((1, 2))
    h_bool = api.identity((True, 2))
    expected_int = hashlib.sha256(repr((1, 2)).encode()).hexdigest()[:24]
    expected_bool = hashlib.sha256(repr((True, 2)).encode()).hexdigest()[:24]
    assert h_int == expected_int
    assert h_bool == expected_bool
    assert h_int != h_bool
    assert api.identity((1, 2)) == expected_int
    # Unhashable / complex keys bypass cache cleanly
    assert api.identity([1, 2]) == hashlib.sha256(repr([1, 2]).encode()).hexdigest()[:24]


def test_stderr_progress_parser_accepts_kib_and_kb():
    parser = encode_progress.StderrProgressParser()
    state = encode_progress.FFmpegProgressState()
    assert parser.feed_chunk(
        b"frame=   12 fps=6.0 size=     256KiB time=00:00:01.00 bitrate=2097.2kbits/s speed=0.5x\r",
        state,
    )
    assert state.total_size == 256 * 1024
    assert parser.feed_chunk(
        b"frame=   24 fps=6.0 Lsize=     512kB time=00:00:02.00 bitrate=2097.2kbits/s speed=0.5x\n",
        state,
    )
    assert state.total_size == 512 * 1024


def test_app_css_uses_overflow_x_clip_for_sticky_containers():
    css = Path("bot/web/app.css").read_text(encoding="utf-8")
    assert "body{overflow-x:clip}" in css
    assert "body{overflow-x:hidden}" not in css


def test_intake_urls_passes_suffix_counters_and_skips_unused_history():
    src = Path("bot/web/intake_urls.py").read_text(encoding="utf-8")
    assert "suffix_counters=suffix_counters" in src
    assert 'allow_duplicate or scope == "queue_only"' in src


async def test_claim_unleased_path_blocks_removing_leased_temp(tmp_path):
    p = tmp_path / "video.mkv.temp"
    p.write_bytes(b"partial")
    release = queue_utils.protect_temp_path(str(p))
    try:
        with queue_utils.claim_unleased_path(str(p), p.lstat()) as acquired:
            assert acquired is False
    finally:
        release()
    with queue_utils.claim_unleased_path(str(p), p.lstat()) as acquired:
        assert acquired is True
