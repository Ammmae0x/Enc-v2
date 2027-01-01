"""Offline deterministic unit tests for smart video naming & RAM-bounded download speed."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot, conf
from bot.utils import media_naming as mn
from bot.utils import media_registry as mr
from bot.utils import ytdlp_utils as yt
from bot.utils import ytdlp_worker as worker
from bot.web import intake
from bot.workers.auto import transcode as tc
from bot.workers.auto import transcode_download as td
from bot.workers.downloaders.download import Downloader
from bot.workers.handlers import queue_enqueue

# ---------------------------------------------------------------------------
# 1. Smart Naming Cascade & Strict Sanitization Contract
# ---------------------------------------------------------------------------


def test_url_slug_extraction_and_meaningless_segments():
    name, is_prov = mn.derive_provisional_filename(
        "https://example.tube/videos/8670/public-slut-lena-loch-public-blowjobs-compilation/",
        prefer_direct_leaf=False,
    )
    assert name == "Public Slut Lena Loch Public Blowjobs Compilation.mkv"
    assert is_prov is True

    # Percent-encoding and dot/underscore separators normalize cleanly.
    name2, prov2 = mn.derive_provisional_filename(
        "https://example.tube/videos/99/Summer%20Beach_Trip%202026/",
        prefer_direct_leaf=False,
    )
    assert name2 == "Summer Beach Trip 2026.mkv"
    assert prov2 is True

    # PMVHaven strips trailing _<24hex> ID from slug.
    name3, prov3 = mn.derive_provisional_filename(
        "https://pmvhaven.com/video/Awesome-Clip_674123456789abcdef012345",
        prefer_direct_leaf=False,
    )
    assert name3 == "Awesome Clip.mkv"
    assert prov3 is True

    # Meaningless path segments, pure numeric/hex, and opaque IDs are skipped in favor of <site>_<id>.
    for url, expected in [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube_dQw4w9WgXcQ.mkv"),
        ("https://www.erome.com/a/OQ8iyu4O", "erome_OQ8iyu4O.mkv"),
        ("https://vk.com/video-12345_67890", "vk_12345_67890.mkv"),
        ("https://vk.ru/video12345_67890", "vk_12345_67890.mkv"),
        ("https://bunkr.sx/f/bJ4urNailtbua", "bunkr_bJ4urNailtbua.mkv"),
        ("https://example.com/get_file/index/player/embed/123456", "example_123456.mkv"),
    ]:
        derived, prov_flag = mn.derive_provisional_filename(url, prefer_direct_leaf=False)
        assert derived == expected, f"url={url} got={derived}"
        assert prov_flag is True


def test_last_resort_deterministic_hash_fallback():
    url = "https://example.invalid/"
    expected_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:10]
    derived, prov_flag = mn.derive_provisional_filename(url, prefer_direct_leaf=False)
    assert derived == f"video_{expected_hash}.mkv"
    assert prov_flag is True
    assert mn.is_provisional_name(derived) is True


def test_known_title_and_content_disposition_priority():
    name, prov = mn.derive_provisional_filename(
        "https://www.erome.com/a/OQ8iyu4O",
        known_title="Real Album Clip",
        prefer_direct_leaf=False,
    )
    assert name == "Real Album Clip.mkv"
    assert prov is False

    # RFC 5987 filename* preferred over ASCII fallback filename.
    cd = "attachment; filename=\"fallback.mp4\"; filename*=UTF-8''Cafe%20%E2%98%95%20Trip.mp4"
    assert mn.parse_content_disposition_filename(cd) == "Cafe ☕ Trip.mp4"
    cd_name, cd_prov = mn.derive_provisional_filename(
        "https://cdn.example.com/dl?id=999",
        content_disposition=cd,
        prefer_direct_leaf=False,
    )
    assert cd_name == "Cafe ☕ Trip.mp4"
    assert cd_prov is False


def test_garbage_title_guard_and_bare_video_id_rejection():
    for bad in (
        "",
        "   ",
        "video",
        "Untitled",
        "watch",
        "embed",
        "index",
        "player",
        "error",
        "404",
        "Just a moment...",
        "Access Denied",
        "Establishing a secure connection ...",
        "12345678",
        "deadbeef0123",
        "video_d95a5ce116",
        "direct_a1b2c3d4",
        "550e8400-e29b-41d4-a716-446655440000",
    ):
        assert mn.is_garbage_title(bad) is True, f"should reject {bad!r}"

    assert mn.is_garbage_title("F0KVhgHb_720p", video_id="F0KVhgHb_720p") is True
    assert mn.resolve_hydrated_filename(
        "erome_2DzNB0uC.mkv",
        meta={"name_provisional": True},
        extracted_title="F0KVhgHb_720p",
        video_id="F0KVhgHb_720p",
        media_ext=".mp4",
    ) is None


def test_strict_sanitization_unicode_bidi_traversal_windows_and_entities():
    # NFC normalization, control chars, bidi overrides/isolates, zero-width chars, separators, traversal, unsafe chars.
    raw = "Cafe\u0301\x00\x1f\x7f\u202e\u2066\u200b/../sub\\name<>:\"|?* &amp; &#39;ok&#39;&timestamp=123"
    stem = mn.sanitize_title_stem(raw)
    assert "Café" in stem
    assert "\x00" not in stem and "\x1f" not in stem and "\x7f" not in stem
    assert "\u202e" not in stem and "\u2066" not in stem and "\u200b" not in stem
    assert "/" not in stem and "\\" not in stem and ".." not in stem
    for ch in '<>:"|?*':
        assert ch not in stem
    assert "& 'ok'&timestamp=123" in stem

    # Windows reserved device names guarded.
    for reserved in ("CON", "prn", "Aux", "NUL", "COM1", "com9", "LPT1", "LPT9"):
        assert mn.sanitize_title_stem(reserved) == f"media_{reserved}"
        assert mn.sanitize_explicit_rename(f"{reserved}.mp4") == f"media_{reserved}.mp4"


def test_site_branding_suffix_stripping():
    cases = [
        ("Awesome Clip - Pornhub.com", "Awesome Clip"),
        ("Awesome Clip - XVIDEOS.COM", "Awesome Clip"),
        ("Awesome Clip | Erome", "Awesome Clip"),
        ("Big Buck Bunny - YouTube", "Big Buck Bunny"),
        ("Hot Clip - CamStreams.tv", "Hot Clip"),
        ("[Freeze] - Don’t waste time! - FullPorn.TO ( ex FullPorn.XXX )", "[Freeze] - Don’t waste time!"),
        ("[Freeze] - Don’t waste time! - FullPorn.TO ( ex FullPorn.XXX ) (1)", "[Freeze] - Don’t waste time!"),
        ("Steamy Scene in HD - XBabe video", "Steamy Scene in HD"),
        ("Steamy Scene in HD - XBabe video (1)", "Steamy Scene in HD"),
        ("Genuine Title - Part 2 (1)", "Genuine Title - Part 2 (1)"),
    ]
    for raw, expected in cases:
        assert mn.strip_site_branding_suffix(raw) == expected


def test_utf8_byte_boundary_truncation_and_collision_disambiguation():
    cyrillic = "Ошибки природы, женщина и огромная подборка красивых кадров " * 6
    stem = mn.sanitize_title_stem(cyrillic)
    encoded = stem.encode("utf-8")
    assert len(encoded) <= mn.MAX_STEM_BYTES
    assert encoded.decode("utf-8") == stem

    emoji_title = "🎬🔥" * 60
    e_stem = mn.sanitize_title_stem(emoji_title)
    assert len(e_stem.encode("utf-8")) <= mn.MAX_STEM_BYTES
    assert e_stem.encode("utf-8").decode("utf-8") == e_stem

    # Deterministic Title (2).mkv collision handling respecting 150-byte cap.
    existing = {f"{stem}.mkv"}
    alt = mn.disambiguate_filename(stem, ".mkv", existing)
    assert alt.endswith(" (2).mkv")
    assert len(alt[:-4].encode("utf-8")) <= mn.MAX_STEM_BYTES
    assert alt not in existing

    assert mn.disambiguate_filename("My Clip", ".mkv", {"My Clip.mkv"}) == "My Clip (2).mkv"
    assert mn.disambiguate_filename("My Clip", ".mkv", {"My Clip.mkv", "My Clip (2).mkv"}) == "My Clip (3).mkv"


def test_force_name_precedence_and_unique_queue_filename():
    assert mn.resolve_hydrated_filename(
        "My Custom Name.mkv",
        force_name="My Custom Name.mkv",
        meta={"name_provisional": True},
        extracted_title="Should Not Overwrite",
        media_ext=".mp4",
    ) is None

    assert yt.unique_queue_filename("Cool Video - YouTube", {"Cool Video.mkv"}) == "Cool Video (2).mkv"


def test_intake_sanitize_optional_rename_and_provisional_helper():
    assert intake._sanitize_optional_rename("Custom Episode 1.mp4") == "Custom Episode 1.mp4"
    with pytest.raises(intake.APIError):
        intake._sanitize_optional_rename("../evil.mp4")
    with pytest.raises(intake.APIError):
        intake._sanitize_optional_rename("dir/name.mp4")

    fname, is_prov = intake._derive_url_filename_with_flag(
        "https://example.tube/videos/8670/public-clip-sample/",
        prefer_direct_leaf=False,
    )
    assert fname == "Public Clip Sample.mkv"
    assert is_prov is True


async def test_bulk_intake_uses_zero_latency_provisional_names(monkeypatch):
    saved_queue = dict(_bot.queue)
    saved_meta = dict(_bot.queue_meta)
    saved_ver = _bot.queue_version
    _bot.queue.clear()
    _bot.queue_meta.clear()
    try:
        monkeypatch.setattr(conf, "OWNER", "12345")
        monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))
        monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, h: (u, h)))
        monkeypatch.setattr(intake, "get_http_session", AsyncMock(side_effect=AssertionError("no HTTP allowed in bulk")), raising=False)
        res = await intake.enqueue_bulk_urls(
            {
                "urls": [
                    "https://www.eporner.com/video-pRSbEaerAYo/873-mpriya/",
                    "https://rexporn.pro/watch/13109",
                ],
                "quality": "720",
            },
            save_fn=AsyncMock(return_value=True),
            identity_fn=lambda qid: f"{qid[0]}:{qid[1]}",
        )
        assert res["ok"] is True
        assert res["enqueued"] == 2
        names = [v[0] for v in _bot.queue.values()]
        assert "873 Mpriya.mkv" in names
        assert "rexporn_13109.mkv" in names
        assert all(not n.startswith("video_") for n in names)
        assert all(_bot.queue_meta[qid].get("name_provisional") is True for qid in _bot.queue)
    finally:
        _bot.queue.clear()
        _bot.queue.update(saved_queue)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(saved_meta)
        _bot.queue_version = saved_ver


async def test_enleech_uses_smart_provisional_and_rss_title(monkeypatch):
    saved_queue = dict(_bot.queue)
    saved_meta = dict(_bot.queue_meta)
    _bot.queue.clear()
    _bot.queue_meta.clear()
    try:
        from bot.workers.handlers import queue as queue_facade

        monkeypatch.setattr(yt, "validate", AsyncMock(side_effect=lambda u, h: (u, h)))
        monkeypatch.setattr(queue_facade, "get_v", lambda: "v1")
        monkeypatch.setattr(queue_facade, "get_f", lambda: "f1")
        monkeypatch.setattr(queue_facade, "is_video_file", lambda n: str(n).lower().endswith((".mkv", ".mp4")))
        monkeypatch.setattr(queue_facade, "save2db", AsyncMock(return_value=True))
        monkeypatch.setattr(queue_facade, "reply_message", AsyncMock(return_value=SimpleNamespace(id=99)))
        monkeypatch.setattr(queue_facade, "get_leech_name", AsyncMock(return_value=SimpleNamespace(name="video_123.mkv", error=None, size=0)))

        # First call: provisional slug (no video_{event.id}.mkv); second: RSS real title.
        ev1 = SimpleNamespace(
            id=42,
            chat_id=123,
            sender_id=123,
            text="/l https://example.tube/videos/8670/cool-summer-reel/ -yt",
            is_private=True,
            is_reply=False,
            reply_to=None,
            reply_to_msg_id=None,
            reply=AsyncMock(),
        )
        ev2 = SimpleNamespace(
            id=43,
            chat_id=123,
            sender_id=123,
            text="/l https://rexporn.pro/watch/13109 -yt",
            is_private=True,
            is_reply=False,
            reply_to=None,
            reply_to_msg_id=None,
            _rss_entry_title="RSS Real Title - RexPorn",
            reply=AsyncMock(),
        )
        monkeypatch.setattr(queue_facade, "user_is_owner", lambda *a, **kw: True, raising=False)
        monkeypatch.setattr(queue_facade, "user_is_allowed", lambda *a, **kw: True, raising=False)
        monkeypatch.setattr(queue_facade, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u), raising=False)
        monkeypatch.setattr(queue_enqueue, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u), raising=False)

        await queue_enqueue.enleech(ev1, ev1.text.split(maxsplit=1)[1], ev1)
        await queue_enqueue.enleech(ev2, ev2.text.split(maxsplit=1)[1], ev2)

        names = [v[0] for v in _bot.queue.values()]
        assert "Cool Summer Reel.mkv" in names
        assert "RSS Real Title.mkv" in names
        assert all("video_42" not in n and "video_43" not in n for n in names)
        metas_by_name = {_bot.queue[qid][0]: _bot.queue_meta[qid] for qid in _bot.queue}
        assert metas_by_name["Cool Summer Reel.mkv"].get("name_provisional") is True
        assert metas_by_name["RSS Real Title.mkv"].get("yt_title") == "RSS Real Title - RexPorn"
    finally:
        _bot.queue.clear()
        _bot.queue.update(saved_queue)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(saved_meta)


async def test_hydrate_job_name_promotes_and_respects_guards(tmp_path, monkeypatch):
    saved_queue = dict(tc._bot.queue)
    saved_meta = dict(tc._bot.queue_meta)
    tc._bot.queue.clear()
    tc._bot.queue_meta.clear()
    try:
        monkeypatch.setattr(tc, "save2db", AsyncMock(return_value=True))
        src = tmp_path / "erome_OQ8iyu4O.mp4"
        src.write_bytes(b"video-data")

        qid = (123, "job1")
        tc._bot.queue[qid] = ["erome_OQ8iyu4O.mkv", (123, None), ("v1", "f1", ("yt-dlp", "None"), None, (True, "https://www.erome.com/a/OQ8iyu4O"))]
        tc._bot.queue_meta[qid] = {
            "name_provisional": True,
            "yt_url": "https://www.erome.com/a/OQ8iyu4O",
            "file_unique_id": "erome:OQ8iyu4O",
        }
        slot = SimpleNamespace(display_name="erome_OQ8iyu4O.mkv")
        dl_obj = SimpleNamespace(
            file_name="erome_OQ8iyu4O.mkv",
            path=str(src),
            dashboard_progress=slot,
            content_disposition=None,
            resolved_meta={
                "id": "OQ8iyu4O",
                "extractor": "Erome",
                "title": "Real Hydrated Video - Erome",
                "uploader": "creator",
                "duration": 42.5,
                "ext": "mp4",
            },
        )
        ctx = tc.TranscodeJob(
            queue_id=qid,
            job_val=list(tc._bot.queue[qid]),
            name="erome_OQ8iyu4O.mkv",
            dl=str(src),
            download=dl_obj,
            n=None,
        )
        hydrated = await td._hydrate_job_name_if_provisional(ctx)
        assert hydrated == "Real Hydrated Video.mp4"
        assert ctx.name == "Real Hydrated Video.mp4"
        assert os.path.basename(ctx.dl) == "Real Hydrated Video.mp4"
        assert (tmp_path / "Real Hydrated Video.mp4").exists()
        assert not src.exists()
        assert slot.display_name == "Real Hydrated Video.mp4"
        assert tc._bot.queue[qid][0] == "Real Hydrated Video.mp4"
        assert tc._bot.queue_meta[qid]["name_provisional"] is False
        assert tc._bot.queue_meta[qid]["file_unique_id"] == "erome:OQ8iyu4O"
        assert tc._bot.queue_meta[qid]["yt_id"] == "OQ8iyu4O"
        assert tc._bot.queue_meta[qid]["media_seconds"] == 42.5

        # force_name must never be overwritten.
        forced_file = tmp_path / "User Forced.mp4"
        forced_file.write_bytes(b"forced")
        ctx_forced = tc.TranscodeJob(
            queue_id=qid,
            job_val=list(tc._bot.queue[qid]),
            name="User Forced.mp4",
            dl=str(forced_file),
            download=dl_obj,
            n="User Forced.mp4",
        )
        assert await td._hydrate_job_name_if_provisional(ctx_forced) is None
        assert forced_file.exists()

        # Existing file on disk collision avoids clobbering (disambiguated cleanly).
        coll_src = tmp_path / "video_abc1234567.mp4"
        coll_src.write_bytes(b"new-bytes")
        (tmp_path / "Real Hydrated Video.mp4").write_bytes(b"existing-bytes")
        qid2 = (123, "job2")
        tc._bot.queue[qid2] = ["video_abc1234567.mkv", (123, None), ("v1", "f1", ("yt-dlp", "None"), None, (True, "https://example.com/2"))]
        tc._bot.queue_meta[qid2] = {"name_provisional": True}
        ctx_coll = tc.TranscodeJob(
            queue_id=qid2,
            job_val=list(tc._bot.queue[qid2]),
            name="video_abc1234567.mkv",
            dl=str(coll_src),
            download=dl_obj,
            n=None,
        )
        hydrated2 = await td._hydrate_job_name_if_provisional(ctx_coll)
        assert hydrated2 == "Real Hydrated Video (2).mp4"
        assert (tmp_path / "Real Hydrated Video.mp4").read_bytes() == b"existing-bytes"
        assert (tmp_path / "Real Hydrated Video (2).mp4").read_bytes() == b"new-bytes"
    finally:
        tc._bot.queue.clear()
        tc._bot.queue.update(saved_queue)
        tc._bot.queue_meta.clear()
        tc._bot.queue_meta.update(saved_meta)


# ---------------------------------------------------------------------------
# 2. Download Speed Policies, RAM Safety & Adaptive Throttle Backoff
# ---------------------------------------------------------------------------


def test_tuned_host_policies_and_buffer_ram_budget(monkeypatch):
    assert mr.get_host_policy("https://www.fullporn.to/videos/x/").range_connections == 8
    assert mr.get_host_policy("https://xbabe.com/videos/x/").range_connections == 8
    assert mr.get_host_policy("https://tubedupe.com/video/1/x/").range_connections == 8
    assert mr.get_host_policy("https://josporn.net/sex-video-online/x").range_connections == 6
    assert mr.get_host_policy("https://archive.org/download/x/y.mp4").range_connections == 1
    assert mr.get_host_policy("https://www.erome.com/a/2DzNB0uC").range_connections == 1
    assert mr.get_host_policy("https://www.erome.com/a/2DzNB0uC").concurrent_fragments == 4
    assert mr.get_host_policy("https://bunkr.sx/f/abc").range_connections == 2

    # Default buffer budget: 8 * 256 KiB == 2 MiB; even at env max (1 MiB) <= 8 MiB.
    monkeypatch.delenv("YTDLP_BUFFER_SIZE", raising=False)
    assert yt.effective_buffer_size() == 262_144
    assert 8 * yt.effective_buffer_size() == 2 * 1024 * 1024
    monkeypatch.setenv("YTDLP_BUFFER_SIZE", str(64 << 20))
    assert yt.effective_buffer_size() == 1024 * 1024
    assert 8 * yt.effective_buffer_size() == 8 * 1024 * 1024


def test_effective_range_connections_ram_scaling(monkeypatch):
    from bot.utils import telemetry
    from bot.workers.encoders import encode

    monkeypatch.delenv("YTDLP_RANGE_CONNECTIONS", raising=False)
    monkeypatch.setattr(telemetry, "is_low_ram_container", lambda: False)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda cache_ttl_s=0.5: {"pressure_pct": 25.0, "available_bytes": 700 << 20})
    assert yt.effective_range_connections() == 4
    assert yt.effective_range_connections(url="https://www.fullporn.to/videos/x/") == 8
    assert yt.effective_range_connections(url="https://archive.org/download/x/y.mp4") == 1
    assert yt.effective_range_connections(url="https://www.erome.com/a/2DzNB0uC") == 1

    # RAM pressure step-downs
    monkeypatch.setattr(telemetry, "read_container_memory", lambda cache_ttl_s=0.5: {"pressure_pct": 78.0, "available_bytes": 250 << 20})
    assert yt.effective_range_connections(url="https://www.fullporn.to/videos/x/") == 4
    monkeypatch.setattr(telemetry, "read_container_memory", lambda cache_ttl_s=0.5: {"pressure_pct": 85.0, "available_bytes": 160 << 20})
    assert yt.effective_range_connections(url="https://www.fullporn.to/videos/x/") == 2
    monkeypatch.setattr(telemetry, "read_container_memory", lambda cache_ttl_s=0.5: {"pressure_pct": 93.0, "available_bytes": 90 << 20})
    assert yt.effective_range_connections(url="https://www.fullporn.to/videos/x/") == 1

    # Active encode on ~1 GiB low-RAM container caps parallel range connections to <= 2.
    monkeypatch.setattr(telemetry, "read_container_memory", lambda cache_ttl_s=0.5: {"pressure_pct": 40.0, "available_bytes": 600 << 20})
    monkeypatch.setattr(telemetry, "is_low_ram_container", lambda: True)
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: {"job1": object()})
    assert yt.effective_range_connections(url="https://www.fullporn.to/videos/x/") == 2


def test_guarded_dl_halving_step_down_ladder(monkeypatch):
    class DummyRedirect:
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    class DummyUrllibRH:
        pass

    class BaseDL:
        def __init__(self, params):
            self.params = dict(params)
            self._download_mode = ""

        def add_info_extractor(self, *a, **kw):
            return None

        def dl(self, name, info, subtitle=False, test=False):
            return ("super", "http_chunk_size" in self.params)

    monkeypatch.setattr(worker, "_make_no_alpn_urllib_rh", lambda cls: cls)
    monkeypatch.setattr(worker, "_load_filehost_extractors", lambda: None)
    monkeypatch.setattr(worker, "_load_pornhub_extractor", lambda: None)
    monkeypatch.setattr(worker, "_load_engine_adapters", lambda: None)
    GuardedDL = worker._make_guarded_cls(DummyRedirect, DummyUrllibRH, BaseDL, height_cap=720, mode="download")
    attempted: list[int] = []

    def _fake_ranged(ydl, name, info, *, range_connections, **kw):
        attempted.append(range_connections)
        ydl._last_ranged_throttled = True
        return None

    monkeypatch.setattr(worker, "_download_ranged_http", _fake_ranged)
    ydl = GuardedDL({"http_chunk_size": 10 << 20})
    ydl._range_connections = 8
    ydl._range_threshold_bytes = 8 << 20
    ydl._range_buffer_size = 262_144
    ydl._range_reserve = 0
    res = ydl.dl("out.mp4", {"protocol": "https", "ext": "mp4"})
    assert attempted == [8, 4, 2]
    assert ydl._download_mode == "http-single-throttled"
    assert res == ("super", False)

    # Non-throttled failure stops immediately without retrying smaller parallel ladders.
    attempted.clear()

    def _fake_non_throttle(ydl, name, info, *, range_connections, **kw):
        attempted.append(range_connections)
        ydl._last_ranged_throttled = False
        return None

    monkeypatch.setattr(worker, "_download_ranged_http", _fake_non_throttle)
    ydl2 = GuardedDL({"http_chunk_size": 10 << 20})
    ydl2._range_connections = 8
    ydl2._range_threshold_bytes = 8 << 20
    ydl2._range_buffer_size = 262_144
    ydl2._range_reserve = 0
    res2 = ydl2.dl("out.mp4", {"protocol": "https", "ext": "mp4"})
    assert attempted == [8]
    assert res2 == ("super", True)


def test_worker_progress_hook_throttles_statvfs_and_allows_rc8(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stat_calls = [0]
    real_statvfs = os.statvfs

    def _counting_statvfs(path):
        stat_calls[0] += 1
        return real_statvfs(path)

    monkeypatch.setattr(os, "statvfs", _counting_statvfs)
    seen_rc: list[int] = []

    class FakeDL:
        def __init__(self, params):
            self.params = params
            self.recorded_meta = {}
            self.recorded_formats = []
            self._download_mode = "ranged-8"
            self.deferred_merge_files = ()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def download(self, urls):
            seen_rc.append(self._range_connections)
            hooks = self.params["progress_hooks"]
            total = 8 << 20
            for step in range(1, 33):
                hooks[0](
                    {
                        "status": "downloading",
                        "filename": "media.mp4",
                        "downloaded_bytes": step * 262_144,
                        "total_bytes": total,
                    }
                )
            (tmp_path / "media.mp4").write_bytes(b"ok")
            hooks[0](
                {
                    "status": "finished",
                    "filename": "media.mp4",
                    "downloaded_bytes": total,
                    "total_bytes": total,
                    "info_dict": {"ext": "mp4"},
                }
            )
            return 0

    monkeypatch.setattr(worker, "emit_event", lambda *a, **kw: None)
    worker._run_download(
        FakeDL,
        {
            "url": "https://www.fullporn.to/videos/demo/",
            "height": 720,
            "reserve": 0,
            "concurrent_fragments": 6,
            "range_connections": 8,
            "buffer_size": 262_144,
        },
    )
    assert seen_rc == [8]
    # 33 callbacks across 8 MiB must NOT call statvfs 33 times (first + 4 MiB + 8 MiB + finished <= 4).
    assert stat_calls[0] <= 5


async def test_download_http_direct_policy_headers_halving_and_429_backoff(tmp_path, monkeypatch):
    from bot.utils import http_pool, telemetry

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 0)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(free=10 << 30))
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(side_effect=lambda u, **kw: u))
    monkeypatch.setattr(telemetry, "is_low_ram_container", lambda: False)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda cache_ttl_s=0.5: {"pressure_pct": 20.0, "available_bytes": 700 << 20})

    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(secs):
        sleeps.append(float(secs))
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    captured_headers: list[dict[str, str]] = []
    range_attempts: list[str] = []
    full_calls = [0]

    class FakeResp:
        def __init__(self, status, headers, chunks, length=8 << 20):
            self.status = status
            self.headers = headers
            self.content_length = length
            self._chunks = chunks
            self.content = self

        def raise_for_status(self):
            return None

        def close(self):
            return None

        async def iter_chunked(self, size):
            for ch in self._chunks:
                yield ch

    @asynccontextmanager
    async def _fake_get(url, headers=None, **kw):
        captured_headers.append(dict(headers or {}))
        if headers and "Range" in headers:
            range_attempts.append(headers["Range"])
            yield FakeResp(429, {"Retry-After": "9"}, [], length=0)
        else:
            full_calls[0] += 1
            payload = [b"\x00\x00\x00\x18ftypisom" + b"X" * 100]
            yield FakeResp(
                200,
                {
                    "Content-Type": "video/mp4",
                    "Accept-Ranges": "bytes",
                    "Content-Disposition": 'attachment; filename="Real Direct Title.mp4"',
                },
                payload,
                length=(8 << 20) if full_calls[0] == 1 else len(payload[0]),
            )

    monkeypatch.setattr(http_pool, "get_http_session", AsyncMock(return_value=SimpleNamespace(get=_fake_get)))
    dl = Downloader(sender=1, uri="https://www.fullporn.to/videos/demo.mp4", folder="downloads/")
    res = await dl._download_http_direct("demo.mp4", None)
    assert res.is_complete is True
    assert dl.content_disposition == 'attachment; filename="Real Direct Title.mp4"'
    assert captured_headers[0]["Referer"] == "https://www.fullporn.to/"
    assert captured_headers[0]["Origin"] == "https://www.fullporn.to"
    # Retry-After=9 clamped to 5.0s across 8 -> 4 -> 2 step-downs before single-stream fallback.
    assert sleeps and all(s == 5.0 for s in sleeps)
    assert len(sleeps) == 3
    assert len(range_attempts) >= 3
