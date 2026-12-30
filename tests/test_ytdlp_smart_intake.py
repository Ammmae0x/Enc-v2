"""Tests for smart multi-source yt-dlp intake: flat extraction, dedup, parent merge, telemetry, and UX."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.config import _bot, conf
from bot.utils import intel_settings
from bot.utils import ytdlp_utils as yt
from bot.utils import ytdlp_worker as worker
from bot.web import api, intake
from bot.web.ops import APIError
from bot.web.progress import TransferSlot, latest
from bot.workers.downloaders.download import Downloader
from bot.workers.handlers import e_callbacks, queue, queue_enqueue

PLAYLIST_URL = "https://www.pornhub.com/playlist/12345"
PROFILE_URL = "https://www.pornhub.com/model/some-creator/videos"
YT_PROFILE_URL = "https://www.youtube.com/@creator/videos"
VIDEO_URL_1 = "https://www.pornhub.com/view_video.php?viewkey=ph111"
VIDEO_URL_2 = "http://pornhub.com/view_video.php?viewkey=ph111&utm_source=share"
SINGLE_URL = "https://93.184.216.34/video"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    orig_queue = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_hist = getattr(_bot, "encode_history", None)
    orig_tokens = dict(queue._YT_COLLECTION_TOKENS)
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.encode_history = {"records": [], "seen_unique_ids": {}}
    queue._YT_COLLECTION_TOKENS.clear()
    yield
    _bot.queue.clear()
    _bot.queue.update(orig_queue)
    _bot.queue_meta.clear()
    _bot.queue_meta.update(orig_meta)
    _bot.encode_history = orig_hist
    queue._YT_COLLECTION_TOKENS.clear()
    queue._YT_COLLECTION_TOKENS.update(orig_tokens)


# ---------------------------------------------------------------------------
# 1. URL normalization, collection detection & settings
# ---------------------------------------------------------------------------


def test_url_normalization_and_collection_detection():
    assert yt.normalize_media_url(
        "HTTPS://WWW.Example.com:443/watch/?b=2&utm_source=x&a=1#frag"
    ) == "https://www.example.com/watch?a=1&b=2"
    assert yt.dedup_url_key(VIDEO_URL_1) == yt.dedup_url_key(VIDEO_URL_2)
    assert yt.looks_like_collection_url(PLAYLIST_URL) is True
    assert yt.looks_like_collection_url(PROFILE_URL) is True
    assert yt.looks_like_collection_url(YT_PROFILE_URL) is True
    assert yt.looks_like_collection_url("https://www.youtube.com/playlist?list=PL99") is True
    assert yt.looks_like_collection_url("https://www.pornhub.com/model/creator-name") is True
    assert yt.looks_like_collection_url("https://www.pornhub.com/pornstar/star/videos") is True
    assert yt.looks_like_collection_url("https://cdn.example.com/videos/sample.mp4") is False
    assert yt.looks_like_collection_url(VIDEO_URL_1) is False


def test_intel_settings_ytdlp_defaults_and_validation():
    assert intel_settings.DEFAULTS["ytdlp_default_quality"] == "best"
    assert intel_settings.DEFAULTS["ytdlp_concurrent_fragments"] == 6
    assert intel_settings.DEFAULTS["ytdlp_max_playlist_items"] == yt.MAX_PLAYLIST_ITEMS_LIMIT == 50_000
    for q in ("best", "1080", "720"):
        assert intel_settings.validate("ytdlp_default_quality", q) == q
        assert q in intel_settings.ENUMS["ytdlp_default_quality"]
    with pytest.raises(ValueError):
        intel_settings.validate("ytdlp_default_quality", "4k")
    assert intel_settings.validate("ytdlp_concurrent_fragments", 12) == 12
    with pytest.raises(ValueError):
        intel_settings.validate("ytdlp_concurrent_fragments", 13)
    assert intel_settings.validate("ytdlp_max_playlist_items", 50_000) == 50_000
    with pytest.raises(ValueError):
        intel_settings.validate("ytdlp_max_playlist_items", 50_001)
    for k in ("ytdlp_default_quality", "ytdlp_concurrent_fragments", "ytdlp_max_playlist_items"):
        assert k in intel_settings.PROFILE_PRESERVED
        assert k in api.EDITABLE


@pytest.mark.parametrize(
    ("pct", "avail_mb", "expected_max"),
    [
        (40.0, 500, 8),
        (78.0, 260, 4),
        (85.0, 180, 2),
        (92.0, 90, 1),
    ],
)
def test_concurrent_fragments_ram_scaling(monkeypatch, pct, avail_mb, expected_max):
    from bot.utils import telemetry

    monkeypatch.setattr(
        telemetry,
        "read_container_memory",
        lambda **_: {"pressure_pct": pct, "available_bytes": avail_mb << 20},
    )
    assert yt.effective_concurrent_fragments(8) == expected_max


# ---------------------------------------------------------------------------
# 2. Worker flat extraction, ordering, slicing, pagination & sandbox guards
# ---------------------------------------------------------------------------


def _run_extract_in_memory(monkeypatch, info_dict, config, *, expected_cap=None):
    events = []
    monkeypatch.setattr(worker, "emit_event", lambda t, p, blocking=True: events.append((t, p)) or True)

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            assert download is False
            assert self.opts["extract_flat"] == "in_playlist"
            assert self.opts["skip_download"] is True
            assert self.opts["noplaylist"] is False
            assert self.opts["proxy"] == ""
            assert self.opts["enable_file_urls"] is False
            assert self.opts["js_runtimes"] == {}
            assert self.opts["retries"] == 3
            if expected_cap is not None:
                assert self.opts["playlistend"] == expected_cap + 1
            return info_dict

    worker._run_extract(FakeYDL, config)
    assert events and events[-1][0] == "result"
    return events[-1][1]


@pytest.mark.parametrize(
    ("limit", "expected_cap"),
    [
        ({}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": None}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": ""}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": "  "}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": " All "}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": 25}, 25),
    ],
)
def test_worker_collection_limit(monkeypatch, limit, expected_cap):
    entries = [
        {"url": f"https://example.com/video/{i}", "id": f"v{i}"}
        for i in range(60)
    ]
    result = _run_extract_in_memory(
        monkeypatch,
        {"_type": "playlist", "title": "Playlist", "entries": entries},
        {"url": PLAYLIST_URL, **limit},
        expected_cap=expected_cap,
    )
    assert len(result["items"]) == min(len(entries), expected_cap)
    assert result["truncated"] is (expected_cap < len(entries))


def test_worker_extract_single_playlist_and_profile(monkeypatch):
    # Single video
    single = _run_extract_in_memory(
        monkeypatch,
        {
            "id": "abc1",
            "title": "Single Clip",
            "webpage_url": VIDEO_URL_1,
            "extractor": "PornHub",
            "duration": 120,
            "uploader": "Alice",
        },
        {"url": VIDEO_URL_1, "max_items": 50},
    )
    assert single["kind"] == "single"
    assert len(single["items"]) == 1
    assert single["items"][0]["id"] == "abc1"
    assert single["items"][0]["duration"] == 120.0

    # Lazy generator profile listing with truncation limit
    def gen_entries():
        for i in range(1, 200):
            yield {
                "url": f"https://www.pornhub.com/view_video.php?viewkey=ph{i}",
                "id": f"ph{i}",
                "title": f"Video {i}",
                "duration": 60 + i,
                "timestamp": 1700000000 + i * 10,
                "ie_key": "PornHub",
            }

    profile = _run_extract_in_memory(
        monkeypatch,
        {
            "_type": "playlist",
            "title": "Creator Videos",
            "uploader": "Creator",
            "extractor": "PornHubPagedVideoList",
            "entries": gen_entries(),
        },
        {"url": PROFILE_URL, "max_items": 5, "order": "as-listed"},
    )
    assert profile["kind"] == "profile"
    assert profile["truncated"] is True
    assert len(profile["items"]) == 5
    assert [it["id"] for it in profile["items"]] == ["ph1", "ph2", "ph3", "ph4", "ph5"]

    # Range slicing + newest ordering
    playlist_entries = [
        {"url": f"https://example.com/v/{i}", "id": f"v{i}", "title": f"Ep {i}", "timestamp": i * 100}
        for i in (1, 2, 3, 4)
    ]
    sliced = _run_extract_in_memory(
        monkeypatch,
        {"_type": "playlist", "title": "PL", "extractor": "TestPlaylist", "entries": playlist_entries},
        {"url": PLAYLIST_URL, "max_items": 2, "start": 2, "end": 3, "order": "newest"},
    )
    assert sliced["kind"] == "playlist"
    assert [it["id"] for it in sliced["items"]] == ["v3", "v2"]

    oldest = _run_extract_in_memory(
        monkeypatch,
        {"_type": "playlist", "title": "PL", "extractor": "TestPlaylist", "entries": list(reversed(playlist_entries))},
        {"url": PLAYLIST_URL, "max_items": 4, "order": "oldest"},
    )
    assert [it["id"] for it in oldest["items"]] == ["v1", "v2", "v3", "v4"]


def test_worker_audit_blocks_subprocess_and_checks_socket():
    for evt in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):
        with pytest.raises(PermissionError, match="disabled"):
            worker.audit(evt, ("ffmpeg",))


def test_worker_format_selector_and_guarded_process_info(monkeypatch):
    assert worker._build_format_selector("best") == "bestvideo*+bestaudio/best"
    assert worker._build_format_selector(None) == "bestvideo*+bestaudio/best"
    assert (
        worker._build_format_selector(2160)
        == "bestvideo*[height<=2160]+bestaudio/best[height<=2160]/best[height<=?2160]"
    )

    authorized = []
    monkeypatch.setattr(worker, "authorize", lambda u: authorized.append(u))

    class StubRedirect:
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return newurl

    class StubBase:
        def __init__(self, opts):
            self.opts = opts

        def process_info(self, info):
            return info

    Guarded = worker._make_guarded_cls(StubRedirect, object, StubBase, height_cap=None, mode="download")
    dl = Guarded({})
    dl.process_info(
        {
            "id": "vid4k",
            "extractor": "Test",
            "title": "4K DASH",
            "requested_formats": [
                {"format_id": "v1", "url": "https://cdn.example.com/v.mp4", "vcodec": "avc1", "acodec": "none", "height": 2160, "protocol": "https"},
                {"format_id": "a1", "url": "https://cdn.example.com/a.m4a", "vcodec": "none", "acodec": "mp4a.40.2", "protocol": "https"},
            ],
        }
    )
    assert "https://cdn.example.com/v.mp4" in authorized
    assert "https://cdn.example.com/a.m4a" in authorized
    assert dl.recorded_meta["height"] == 2160

    GuardedCapped = worker._make_guarded_cls(StubRedirect, object, StubBase, height_cap=1080, mode="download")
    with pytest.raises(ValueError, match="limits"):
        GuardedCapped({}).process_info(
            {"id": "x", "requested_formats": [{"url": "https://cdn.example.com/v.mp4", "height": 2160}]}
        )
    with pytest.raises(ValueError, match="Live"):
        Guarded({}).process_info({"id": "live", "is_live": True, "url": "https://cdn.example.com/l.m3u8"})


@pytest.mark.parametrize(
    ("limit", "expected_cap"),
    [
        ({}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": "  "}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": "all"}, yt.MAX_PLAYLIST_ITEMS_LIMIT),
        ({"max_items": 25}, 25),
    ],
)
async def test_extract_collection_subprocess_lifecycle_and_ssrf_filter(monkeypatch, limit, expected_cap):
    monkeypatch.setattr(yt, "resolve_and_validate_public_http_url", AsyncMock(return_value=PLAYLIST_URL))
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: object())

    lines = [
        json.dumps({"type": "auth", "url": PLAYLIST_URL}),
        json.dumps(
            {
                "type": "result",
                "kind": "playlist",
                "title": "My Playlist",
                "uploader": "Creator",
                "extractor": "PornHubPlaylist",
                "total_discovered": 2,
                "truncated": False,
                "items": [
                    {"url": VIDEO_URL_1, "id": "ph111", "title": "Safe Video", "duration": 90, "extractor": "PornHub"},
                    {"url": "http://127.0.0.1/secret", "id": "bad", "title": "SSRF", "duration": 10, "extractor": "PornHub"},
                ],
            }
        ),
    ]
    stream = asyncio.StreamReader()
    for ln in lines:
        stream.feed_data((ln + "\n").encode())
    stream.feed_eof()
    proc = SimpleNamespace(
        returncode=0,
        stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()),
        stdout=stream,
        kill=Mock(),
        wait=AsyncMock(return_value=0),
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

    res = await yt.extract_collection(PLAYLIST_URL, **limit)
    payload = json.loads(proc.stdin.write.call_args_list[0].args[0])
    assert payload["max_items"] == expected_cap
    assert res["kind"] == "playlist"
    assert len(res["items"]) == 1
    assert res["items"][0]["id"] == "ph111"
    assert res["items"][0]["canonical_id"] == "ytdlp:pornhub:ph111"
    proc.stdin.write.assert_called_with(b"ok\n")


async def test_extract_collection_cancel_cleans_temp_dir_and_kills(monkeypatch, tmp_path):
    monkeypatch.setattr(yt, "resolve_and_validate_public_http_url", AsyncMock(return_value=PLAYLIST_URL))
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: object())
    created = []
    import tempfile

    real_mkdtemp = tempfile.mkdtemp

    def track_mkdtemp(*args, **kwargs):
        d = real_mkdtemp(dir=str(tmp_path), prefix=".yt-ext-")
        created.append(Path(d))
        return d

    monkeypatch.setattr(tempfile, "mkdtemp", track_mkdtemp)
    proc = SimpleNamespace(
        returncode=None,
        stdin=Mock(write=Mock(), drain=AsyncMock(), close=Mock()),
        stdout=asyncio.StreamReader(),
        kill=Mock(),
        wait=AsyncMock(return_value=-9),
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

    with pytest.raises(asyncio.CancelledError):
        await yt.extract_collection(PLAYLIST_URL, cancelled=lambda: True)
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()
    assert created and not created[0].exists()


# ---------------------------------------------------------------------------
# 3. Queue & History deduplication
# ---------------------------------------------------------------------------


def test_deduplication_across_queue_history_and_batch():
    items = [
        {"url": VIDEO_URL_1, "canonical_url": yt.normalize_media_url(VIDEO_URL_1), "id": "ph111", "extractor": "PornHub", "title": "In Queue by URL"},
        {"url": VIDEO_URL_2, "canonical_url": yt.normalize_media_url(VIDEO_URL_2), "id": "ph111", "extractor": "PornHub", "title": "Duplicate in Batch"},
        {"url": "https://www.pornhub.com/view_video.php?viewkey=ph222", "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=ph222", "id": "ph222", "extractor": "PornHub", "title": "In History by ID"},
        {"url": "https://www.pornhub.com/view_video.php?viewkey=ph333", "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=ph333", "id": "ph333", "extractor": "PornHub", "title": "Brand New 1"},
        {"url": "https://www.pornhub.com/view_video.php?viewkey=ph333&utm_medium=cpc", "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=ph333", "id": "ph333", "extractor": "PornHub", "title": "Brand New Dup"},
    ]
    q = {("u", 1): ["existing.mkv", (1, None), ("v", "f", ("yt-dlp", "None"), None, (True, VIDEO_URL_2))]}
    q_meta = {("u", 1): {"yt_height": "best"}}
    hist_seen = {"ytdlp:pornhub:ph222": {"name": "old.mkv", "ts": 100.0}}

    fresh, skipped = yt.partition_duplicates(items, q, q_meta, hist_seen, ())
    assert [it["id"] for it in fresh] == ["ph333"]
    assert len(skipped) == 4


# ---------------------------------------------------------------------------
# 4. Parent-side lossless ffmpeg stream merge & path safety
# ---------------------------------------------------------------------------


async def test_parent_side_lossless_merge_separate_streams(tmp_path):
    vfile = tmp_path / "media.f137.mp4"
    afile = tmp_path / "media.f140.m4a"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=10:d=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vfile),
        ],
        check=True,
    )
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:a", "aac", str(afile),
        ],
        check=True,
    )
    merged = await yt._merge_streams(
        [
            {"path": vfile.name, "vcodec": "avc1", "acodec": "none", "protocol": "https"},
            {"path": afile.name, "vcodec": "none", "acodec": "mp4a.40.2", "protocol": "https"},
        ],
        tmp_path,
        reserve=0,
    )
    assert merged.is_file() and merged.stat().st_size > 0
    profile = await yt.inspect_local_media(merged)
    assert profile["height"] == 240
    probe = await asyncio.to_thread(
        subprocess.run,
        [
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", str(merged),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    stream_types = {line.strip() for line in probe.stdout.splitlines() if line.strip()}
    assert {"video", "audio"} <= stream_types

    with pytest.raises(RuntimeError, match="unsafe"):
        yt._safe_child_path(tmp_path, "../escape.mp4")


# ---------------------------------------------------------------------------
# 5. Live progress telemetry & worker-to-parent IPC
# ---------------------------------------------------------------------------


async def test_authorize_dispatches_progress_and_rejects_private_auth():
    progress_events = []
    results = []
    stream = asyncio.StreamReader()
    stream.feed_data((json.dumps({"type": "progress", "downloaded_bytes": 512, "total_bytes": 1024, "speed": 256.0, "eta": 2, "fragment_index": 3, "fragment_count": 6}) + "\n").encode())
    stream.feed_data((json.dumps({"type": "result", "files": [{"path": "media.mp4"}]}) + "\n").encode())
    stream.feed_eof()
    proc = SimpleNamespace(
        stdin=Mock(write=Mock(), drain=AsyncMock()),
        stdout=stream,
        wait=AsyncMock(return_value=0),
    )
    rc = await yt._authorize(
        proc,
        on_progress=lambda e: progress_events.append(e),
        on_result=lambda r: results.append(r),
    )
    assert rc == 0
    assert progress_events[0]["fragment_index"] == 3
    assert progress_events[0]["downloaded_bytes"] == 512
    assert results[0]["files"] == [{"path": "media.mp4"}]

    bad = asyncio.StreamReader()
    bad.feed_data((json.dumps({"type": "auth", "url": "http://127.0.0.1/secret"}) + "\n").encode())
    with pytest.raises(APIError):
        await yt._authorize(SimpleNamespace(stdout=bad))


async def test_downloader_progress_for_ytdlp_updates_dashboard_slot(monkeypatch):
    monkeypatch.setattr(conf, "WEB_DASHBOARD_ENABLED", True, raising=False)
    dl = Downloader(sender=1, uri=SINGLE_URL)
    dl.yt_height = "best"
    dl.file_name = "video_1.mkv"
    dl.dashboard_progress = TransferSlot()
    msg = SimpleNamespace(edit=AsyncMock())
    monkeypatch.setattr("bot.workers.downloaders.download.tg_gate.is_flooded", lambda: False)
    edit_mock = AsyncMock(return_value=msg)
    monkeypatch.setattr("bot.workers.downloaders.download.edit_progress_message", edit_mock)
    monkeypatch.setattr(conf, "PROGRESS_UPDATE_INTERVAL", 0.0, raising=False)

    await dl.progress_for_ytdlp(
        {
            "status": "downloading",
            "downloaded_bytes": 5 * 1024 * 1024,
            "total_bytes": 10 * 1024 * 1024,
            "speed": 2 * 1024 * 1024,
            "eta": 3,
            "fragment_index": 2,
            "fragment_count": 4,
        },
        start=100.0,
        message=msg,
        display_name="Episode 1",
    )
    sample = latest("download", slot=dl.dashboard_progress)
    assert sample is not None
    assert sample["progress"] == 50.0
    assert sample["display_name"] == "Episode 1"
    assert sample["fragment_index"] == 2
    assert sample["fragment_count"] == 4
    assert "2.00 MiB/s" == sample["speed"]
    edit_mock.assert_awaited_once()
    assert "Frag 2/4" in edit_mock.call_args.args[1]


# ---------------------------------------------------------------------------
# 6. Dashboard Probe First & Lazy Enqueue + Telegram Preview Callbacks
# ---------------------------------------------------------------------------


async def test_dashboard_probe_and_enqueue_collection(monkeypatch):
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", AsyncMock(return_value=PROFILE_URL))
    monkeypatch.setattr(yt, "resolve_and_validate_public_http_url", AsyncMock(return_value=PROFILE_URL))
    monkeypatch.setattr(yt.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(api, "save2db", AsyncMock(return_value=True))
    _bot.encode_history = {
        "records": [],
        "seen_unique_ids": {"ytdlp:pornhub:ph1": {"name": "old.mkv", "ts": 10.0}},
    }
    monkeypatch.setattr(
        yt,
        "extract_collection",
        AsyncMock(
            return_value={
                "kind": "profile",
                "title": "Creator Videos",
                "uploader": "Creator",
                "extractor": "PornHubPagedVideoList",
                "url": PROFILE_URL,
                "total_discovered": 3,
                "truncated": False,
                "items": [
                    {"url": "https://www.pornhub.com/view_video.php?viewkey=ph1", "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=ph1", "id": "ph1", "extractor": "PornHub", "title": "Seen", "duration": 60, "uploader": "Creator", "canonical_id": "ytdlp:pornhub:ph1"},
                    {"url": "https://www.pornhub.com/view_video.php?viewkey=ph2", "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=ph2", "id": "ph2", "extractor": "PornHub", "title": "New One", "duration": 90, "uploader": "Creator", "canonical_id": "ytdlp:pornhub:ph2"},
                    {"url": "https://www.pornhub.com/view_video.php?viewkey=ph3", "canonical_url": "https://www.pornhub.com/view_video.php?viewkey=ph3", "id": "ph3", "extractor": "PornHub", "title": "New Two", "duration": 150, "uploader": "Creator", "canonical_id": "ytdlp:pornhub:ph3"},
                ],
            }
        ),
    )

    probed = await intake.probe_url({"url": PROFILE_URL})
    assert probed["collection"]["kind"] == "profile"
    assert probed["collection"]["total_discovered"] == 3
    assert probed["collection"]["new_count"] == 2
    assert probed["collection"]["duplicate_count"] == 1

    res = await api.change("/api/queue/enqueue", {"url": PROFILE_URL, "yt": True, "quality": "best", "limit": 20})
    assert res["collection"] is True
    assert res["enqueued"] == 2
    assert res["duplicates_skipped"] == 1
    assert len(_bot.queue) == 2
    for qid in _bot.queue:
        assert _bot.queue_meta[qid]["yt_height"] == "best"
        assert _bot.queue[qid][2][2][0] == "yt-dlp"

    # Re-submitting queues zero new videos.
    res2 = await api.change("/api/queue/enqueue", {"url": PROFILE_URL, "yt": True, "quality": "best"})
    assert res2["enqueued"] == 0
    assert res2["duplicates_skipped"] == 3


async def test_telegram_collection_preview_and_callback_routing(monkeypatch):
    monkeypatch.setattr(queue, "user_is_allowed", lambda *_: True)
    monkeypatch.setattr(queue, "user_is_owner", lambda *_: False)
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(yt, "validate", AsyncMock(return_value=(PLAYLIST_URL, "best")))
    monkeypatch.setattr(
        yt,
        "extract_collection",
        AsyncMock(
            return_value={
                "kind": "playlist",
                "title": "Big Playlist",
                "uploader": "Alice",
                "extractor": "PornHubPlaylist",
                "url": PLAYLIST_URL,
                "total_discovered": 12,
                "truncated": False,
                "items": [
                    {
                        "url": f"https://www.pornhub.com/view_video.php?viewkey=ph{i}",
                        "canonical_url": f"https://www.pornhub.com/view_video.php?viewkey=ph{i}",
                        "id": f"ph{i}",
                        "extractor": "PornHub",
                        "title": f"Clip {i}",
                        "duration": 100 + i,
                        "uploader": "Alice",
                        "canonical_id": f"ytdlp:pornhub:ph{i}",
                    }
                    for i in range(12)
                ],
            }
        ),
    )
    replies = []

    async def fake_reply_message(event, text, **kwargs):
        replies.append((text, kwargs))
        return SimpleNamespace(id=999)

    monkeypatch.setattr(queue, "reply_message", fake_reply_message)
    ev = SimpleNamespace(
        chat_id=555,
        sender_id=42,
        id=77,
        reply_to=None,
        is_reply=False,
        reply=AsyncMock(),
        client=None,
    )
    await queue.enleech(ev, f"-yt -q best --limit 12 {PLAYLIST_URL}", None)
    assert replies
    text, kw = replies[0]
    assert "Discovered: <code>12</code>" in text
    def _btn_data(b):
        raw = getattr(b, "callback_data", None)
        if raw is None:
            raw = getattr(b, "data", None)
        if raw is None:
            raw = getattr(getattr(b, "type", None), "data", None)
        if raw is None:
            raw = getattr(getattr(b, "button", None), "data", None)
        if raw is None and isinstance(b, dict):
            raw = b.get("data")
        return raw.decode() if isinstance(raw, bytes) else raw

    btn_datas = [_btn_data(b) for row in kw["buttons"] for b in row]
    first10 = next(d for d in btn_datas if d and d.startswith("ytc_10_"))
    assert any(d and d.startswith("ytc_all_") for d in btn_datas)
    assert any(d and d.startswith("ytc_no_") for d in btn_datas)
    assert e_callbacks._resolve_callback_handler(first10) is e_callbacks.yt_collection_callback

    # Unauthorized non-submitter cannot confirm
    other_q = SimpleNamespace(from_user=SimpleNamespace(id=999), data=first10, message=SimpleNamespace(chat=SimpleNamespace(id=555), id=999))
    monkeypatch.setattr(queue, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(queue, "edit_message", AsyncMock())
    await queue.yt_collection_callback(None, other_q)
    assert len(_bot.queue) == 0

    # Submitter clicks First 10 -> lazily enqueues 10 items
    owner_q = SimpleNamespace(from_user=SimpleNamespace(id=42), data=first10, message=SimpleNamespace(chat=SimpleNamespace(id=555), id=999))
    await queue.yt_collection_callback(None, owner_q)
    assert len(_bot.queue) == 10
    assert all(m["yt_height"] == "best" for m in _bot.queue_meta.values())


def test_parse_yt_collection_flags():
    cleaned, lim, st, en, order, yes, err = queue_enqueue._extract_yt_collection_flags(
        "-yt -q best --limit 25 --start 3 --end 10 --order newest -y https://example.com/list"
    )
    assert err is None
    assert (lim, st, en, order, yes) == (25, 3, 10, "newest", True)
    assert "-yt" in cleaned and "https://example.com/list" in cleaned
    assert "--limit" not in cleaned
    _, _, _, _, _, _, bad_err = queue_enqueue._extract_yt_collection_flags("-yt --order random https://x.com")
    assert bad_err is not None


def test_isolated_worker_blocks_subprocess_under_audit_hook():
    worker_path = str(Path(worker.__file__).absolute())
    code = (
        "import importlib.util, subprocess, sys\n"
        f"spec = importlib.util.spec_from_file_location('w', {worker_path!r})\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "sys.addaudithook(mod.audit)\n"
        "try:\n"
        "    subprocess.Popen(['true'])\n"
        "    sys.exit(2)\n"
        "except PermissionError:\n"
        "    sys.exit(0)\n"
    )
    res = subprocess.run([sys.executable, "-I", "-c", code], check=False)
    assert res.returncode == 0

