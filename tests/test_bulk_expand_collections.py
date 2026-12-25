"""Offline tests for opt-in collection expansion in bulk queue enqueue."""

from __future__ import annotations

import asyncio
import copy
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from bot.config import _bot, conf
from bot.utils import ytdlp_utils
from bot.web import intake, ops


@pytest.fixture
def clean_state(monkeypatch):
    """Snapshot and restore global queue, metadata, history, and config state."""
    prev_queue = copy.deepcopy(_bot.queue)
    prev_meta = copy.deepcopy(_bot.queue_meta)
    prev_bqueue = dict(_bot.batch_queue)
    prev_paused = list(_bot.paused)
    prev_ver = getattr(_bot, "queue_version", 0)
    prev_hist = copy.deepcopy(getattr(_bot, "encode_history", {}))
    prev_max = getattr(_bot, "ytdlp_max_playlist_items", 50)
    prev_owner = conf.OWNER

    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.paused.clear()
    _bot.queue_version = 10
    _bot.encode_history = {"seen_unique_ids": {}, "records": []}
    _bot.ytdlp_max_playlist_items = 50
    conf.OWNER = "123456"

    monkeypatch.setattr(intake.bot_utils, "get_v", lambda: "-c:v libx265")
    monkeypatch.setattr(intake.bot_utils, "get_f", lambda: "720")
    monkeypatch.setattr(intake.preset_utils, "load_presets", lambda: {"hevc_fast": {}})
    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", lambda: None)

    yield

    _bot.queue.clear()
    _bot.queue.update(prev_queue)
    _bot.queue_meta.clear()
    _bot.queue_meta.update(prev_meta)
    _bot.batch_queue.clear()
    _bot.batch_queue.update(prev_bqueue)
    _bot.paused[:] = prev_paused
    _bot.queue_version = prev_ver
    _bot.encode_history = prev_hist
    _bot.ytdlp_max_playlist_items = prev_max
    conf.OWNER = prev_owner


def _item(
    url: str,
    item_id: str,
    title: str,
    *,
    extractor: str = "Erome",
    duration: float | None = 95.0,
    uploader: str = "creator",
) -> dict:
    return {
        "url": url,
        "canonical_url": ytdlp_utils.normalize_media_url(url),
        "id": item_id,
        "extractor": extractor,
        "title": title,
        "duration": duration,
        "uploader": uploader,
        "canonical_id": ytdlp_utils.canonical_item_id({"extractor": extractor, "id": item_id, "url": url}),
    }


def _allow_public_urls(monkeypatch, blocked: set[str] | None = None) -> None:
    blocked_set = blocked or set()

    async def fake_validate(url, *, fail_closed_on_dns_error=True):
        assert fail_closed_on_dns_error is True
        if url in blocked_set or "127.0.0.1" in url:
            raise ops.APIError("Blocked non-public URL", 400)
        return url

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", fake_validate)


@pytest.mark.asyncio
async def test_default_expand_collections_false_keeps_erome_in_review(clean_state, monkeypatch):
    _allow_public_urls(monkeypatch)
    album_url = "https://www.erome.com/a/abc123"
    extract = AsyncMock(side_effect=AssertionError("Must not expand when expand_collections=False"))
    monkeypatch.setattr(ytdlp_utils, "extract_collection", extract)
    save = AsyncMock(return_value=True)

    res = await intake.enqueue_bulk_urls(
        {"urls": [album_url]},
        identity_fn=str,
        save_fn=save,
    )

    assert res["ok"] is True
    assert res["enqueued"] == 0
    assert res["collections_expanded"] == 0
    assert res["review_count"] == 1
    assert res["review"] == [
        {"index": 0, "mode": "collection", "reason": "Collection requires individual review"}
    ]
    extract.assert_not_awaited()
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_bulk_request_reports_zero_collections_expanded(clean_state):
    res = await intake.enqueue_bulk_urls(
        {"urls": "   \n# comment\n"},
        identity_fn=str,
        save_fn=AsyncMock(return_value=True),
    )
    assert res["ok"] is True
    assert res["total_submitted"] == 0
    assert res["collections_expanded"] == 0
    assert res["enqueued"] == 0


@pytest.mark.asyncio
async def test_expand_collections_mixed_sequential_dedup_preset_and_force(clean_state, monkeypatch):
    _allow_public_urls(monkeypatch)
    single_url = "https://cdn.example.org/clip_single.mp4"
    existing_url = "https://cdn.example.org/already_queued.mp4"
    history_url = "https://cdn.example.org/already_done.mp4"
    album_1 = "https://www.erome.com/a/albumOne"
    album_2 = "https://www.erome.com/a/albumTwo"

    _bot.queue[(123456, "existing")] = [
        "existing.mkv",
        (123456, None),
        ("-c:v libx265", "720", ("aria2", "None"), None, (True, existing_url)),
    ]
    _bot.queue_meta[(123456, "existing")] = {
        "file_unique_id": ytdlp_utils.dedup_url_key(existing_url),
    }
    _bot.encode_history = {
        "seen_unique_ids": {
            "ytdlp:erome:hist1": {"name": "done.mkv"},
            ytdlp_utils.dedup_url_key(history_url): {"name": "done_url.mkv"},
        },
        "records": [],
    }

    in_flight = 0
    max_in_flight = 0
    seen_calls: list[tuple[str, int | None]] = []

    async def fake_extract(url, *, max_items=None):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        seen_calls.append((url, max_items))
        try:
            await asyncio.sleep(0)
            if url == album_1:
                return {
                    "kind": "playlist",
                    "title": "Album One",
                    "uploader": "alice",
                    "extractor": "Erome",
                    "total_discovered": 5,
                    "truncated": False,
                    "items": [
                        _item(single_url, "dup_single", "Dup Single"),
                        _item(existing_url, "dup_queue", "Dup Queue"),
                        _item("https://v1.erome.example/hist1.mp4", "hist1", "Dup History"),
                        _item("https://v1.erome.example/shared.mp4", "shared1", "Shared Video"),
                        _item("https://v1.erome.example/only1.mp4", "only1", "Only Album One"),
                    ],
                }
            return {
                "kind": "playlist",
                "title": "Album Two",
                "uploader": "bob",
                "extractor": "Erome",
                "total_discovered": 3,
                "truncated": False,
                "items": [
                    _item("https://v1.erome.example/shared.mp4", "shared1", "Shared Video"),
                    _item("https://v1.erome.example/only2.mp4", "only2", "Only Album Two", duration=120.5, uploader="bob"),
                    _item("http://127.0.0.1/private.mp4", "ssrf1", "Blocked Private"),
                ],
            }
        finally:
            in_flight -= 1

    monkeypatch.setattr(ytdlp_utils, "extract_collection", fake_extract)
    sync_calls = 0

    def fake_sync():
        nonlocal sync_calls
        sync_calls += 1

    monkeypatch.setattr("bot.workers.handlers.queue.sync_active_queue_uids", fake_sync)
    save = AsyncMock(return_value=True)

    res = await intake.enqueue_bulk_urls(
        {
            "urls": [single_url, album_1, album_2],
            "expand_collections": True,
            "preset": "hevc_fast",
            "limit": 12,
        },
        identity_fn=lambda k: f"{k[0]}:{k[1]}",
        save_fn=save,
    )

    assert max_in_flight == 1
    assert seen_calls == [(album_1, 12), (album_2, 12)]
    assert res["ok"] is True
    assert res["total_submitted"] == 3
    assert res["collections_expanded"] == 2
    assert res["enqueued"] == 4  # single_url, shared1, only1, only2
    assert res["duplicates_skipped"] == 4  # dup_single, dup_queue, hist1, shared1 in album_2
    assert res["invalid_count"] == 0
    assert res["review_count"] == 0
    assert len(res["ids"]) == 4
    save.assert_awaited_once()
    assert sync_calls == 1

    new_qids = [q for q in _bot.queue if q != (123456, "existing")]
    assert len(new_qids) == 4
    assert all(_bot.queue_meta[q]["preset"] == "hevc_fast" for q in new_qids)
    assert all(_bot.queue_meta[q]["explicit_fields"] == ["preset"] for q in new_qids)
    titles = {_bot.queue_meta[q].get("yt_title") for q in new_qids}
    assert titles == {None, "Shared Video", "Only Album One", "Only Album Two"}
    assert all("private.mp4" not in _bot.queue[q][2][4][1] for q in new_qids)
    only2_meta = next(
        _bot.queue_meta[q] for q in new_qids if _bot.queue_meta[q].get("yt_id") == "only2"
    )
    assert only2_meta["yt_collection"] == "Album Two"
    assert only2_meta["yt_uploader"] == "bob"
    assert only2_meta["media_seconds"] == 120.5
    assert only2_meta["yt_height"] == "best"

    # Re-run with force=True bypasses dedup and marks force_dup=True.
    save_force = AsyncMock(return_value=True)
    res_force = await intake.enqueue_bulk_urls(
        {"urls": [single_url, album_1], "expand_collections": True, "force": True},
        identity_fn=lambda k: f"{k[0]}:{k[1]}",
        save_fn=save_force,
    )
    assert res_force["enqueued"] == 6
    assert res_force["duplicates_skipped"] == 0
    assert res_force["collections_expanded"] == 1
    force_qids = [q for q in _bot.queue if q != (123456, "existing") and q not in new_qids]
    assert len(force_qids) == 6
    assert all(_bot.queue_meta[q].get("force_dup") is True for q in force_qids)


@pytest.mark.asyncio
async def test_unknown_urls_stay_in_review_when_expanding(clean_state, monkeypatch):
    _allow_public_urls(monkeypatch)
    unknown = "https://cdn.example.org/opaque-page"
    album = "https://www.erome.com/a/validAlbum"

    async def fake_extract(url, *, max_items=None):
        assert url == album
        return {
            "kind": "playlist",
            "title": "Valid",
            "extractor": "Erome",
            "items": [_item("https://v1.erome.example/v1.mp4", "v1", "Clip One")],
        }

    monkeypatch.setattr(ytdlp_utils, "extract_collection", fake_extract)
    res = await intake.enqueue_bulk_urls(
        {"urls": [unknown, album], "expand_collections": True},
        identity_fn=str,
        save_fn=AsyncMock(return_value=True),
    )

    assert res["enqueued"] == 1
    assert res["collections_expanded"] == 1
    assert res["review_count"] == 1
    assert res["review"] == [
        {"index": 0, "mode": "unknown", "reason": "URL type unverified; inspect individually"}
    ]


@pytest.mark.asyncio
async def test_per_collection_failure_records_error_and_continues(clean_state, monkeypatch):
    _allow_public_urls(monkeypatch)
    broken = "https://www.erome.com/a/missing404"
    timed_out = "https://www.erome.com/a/slowAlbum"
    empty_album = "https://www.erome.com/a/imagesOnly"
    good_album = "https://www.erome.com/a/goodAlbum"
    single = "https://cdn.example.org/standalone.mp4"

    async def fake_extract(url, *, max_items=None):
        if url == broken:
            raise RuntimeError("HTTP Error 404: Not Found")
        if url == timed_out:
            raise TimeoutError()
        if url == empty_album:
            return {"kind": "playlist", "title": "Images", "items": []}
        return {
            "kind": "playlist",
            "title": "Good",
            "extractor": "Erome",
            "items": [_item("https://v1.erome.example/good.mp4", "good1", "Good Clip")],
        }

    monkeypatch.setattr(ytdlp_utils, "extract_collection", fake_extract)
    res = await intake.enqueue_bulk_urls(
        {"urls": [broken, single, timed_out, empty_album, good_album], "expand_collections": True},
        identity_fn=str,
        save_fn=AsyncMock(return_value=True),
    )

    assert res["total_submitted"] == 5
    assert res["enqueued"] == 2
    assert res["collections_expanded"] == 1
    assert res["invalid_count"] == 3
    assert [e["index"] for e in res["errors"]] == [0, 2, 3]
    assert "404" in res["errors"][0]["reason"]
    assert "timed out" in res["errors"][1]["reason"].lower()
    assert "no playable" in res["errors"][2]["reason"].lower()


@pytest.mark.asyncio
async def test_max_bulk_collections_and_item_caps_route_overflow_to_review(clean_state, monkeypatch):
    _allow_public_urls(monkeypatch)
    monkeypatch.setattr(intake, "MAX_BULK_COLLECTIONS", 2)
    monkeypatch.setattr(intake, "MAX_BULK_EXPANDED_ITEMS", 5)

    urls = [
        "https://www.erome.com/a/col1",
        "https://www.erome.com/a/col2",
        "https://www.erome.com/a/col3",
    ]
    seen_caps: list[int | None] = []

    async def fake_extract(url, *, max_items=None):
        seen_caps.append(max_items)
        if url == urls[0]:
            return {
                "kind": "playlist",
                "title": "Col 1",
                "extractor": "Erome",
                "items": [_item(f"https://v1.erome.example/a{i}.mp4", f"a{i}", f"A{i}") for i in range(3)],
            }
        return {
            "kind": "playlist",
            "title": "Col 2",
            "extractor": "Erome",
            "items": [_item(f"https://v1.erome.example/b{i}.mp4", f"b{i}", f"B{i}") for i in range(4)],
        }

    monkeypatch.setattr(ytdlp_utils, "extract_collection", fake_extract)
    res = await intake.enqueue_bulk_urls(
        {"urls": urls, "expand_collections": True, "limit": "all"},
        identity_fn=str,
        save_fn=AsyncMock(return_value=True),
    )

    assert seen_caps == [5, 2]
    assert res["collections_expanded"] == 2
    assert res["enqueued"] == 5
    assert res["review_count"] == 2
    assert res["review"][0]["index"] == 1 and res["review"][0]["partial"]
    assert res["review"][1]["index"] == 2
    assert res["review"][1]["mode"] == "collection"
    assert "cap reached" in res["review"][1]["reason"].lower()

    # Now verify item budget exhaustion routes collection index 2 to review even
    # when MAX_BULK_COLLECTIONS is larger than the submitted list.
    monkeypatch.setattr(intake, "MAX_BULK_COLLECTIONS", 20)
    monkeypatch.setattr(intake, "MAX_BULK_EXPANDED_ITEMS", 3)
    res_items = await intake.enqueue_bulk_urls(
        {"urls": urls, "expand_collections": True, "force": True},
        identity_fn=str,
        save_fn=AsyncMock(return_value=True),
    )
    assert res_items["collections_expanded"] == 1
    assert res_items["enqueued"] == 3
    assert [(r["index"], r["mode"]) for r in res_items["review"]] == [(1, "collection"), (2, "collection")]


@pytest.mark.asyncio
async def test_expand_collections_rejects_invalid_limit_and_rolls_back_on_save_failure(clean_state, monkeypatch):
    _allow_public_urls(monkeypatch)
    with pytest.raises(ops.APIError) as exc:
        await intake.enqueue_bulk_urls(
            {"urls": ["https://www.erome.com/a/col1"], "expand_collections": True, "limit": 0},
            identity_fn=str,
            save_fn=AsyncMock(return_value=True),
        )
    assert exc.value.status == 400

    async def fake_extract(url, *, max_items=None):
        return {
            "kind": "playlist",
            "title": "Rollback",
            "extractor": "Erome",
            "items": [_item("https://v1.erome.example/r1.mp4", "r1", "Rollback Clip")],
        }

    monkeypatch.setattr(ytdlp_utils, "extract_collection", fake_extract)
    with pytest.raises(web.HTTPServiceUnavailable):
        await intake.enqueue_bulk_urls(
            {"urls": ["https://www.erome.com/a/col1"], "expand_collections": True},
            identity_fn=str,
            save_fn=AsyncMock(return_value=False),
        )
    assert len(_bot.queue) == 0
    assert len(_bot.queue_meta) == 0


@pytest.mark.parametrize("bulk", [True, False])
@pytest.mark.parametrize("flag", ["force", "allow_duplicate", "expand_collections"])
async def test_non_boolean_intake_options_fail_before_resolution(clean_state, monkeypatch, bulk, flag):
    resolve = AsyncMock(return_value="https://example.org/video.mp4")
    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", resolve)
    fn = intake.enqueue_bulk_urls if bulk else intake.enqueue_direct_url
    request = {"urls": ["https://example.org/video.mp4"]} if bulk else {"url": "https://example.org/video.mp4", "yt": False}
    with pytest.raises(ops.APIError) as error:
        await fn(dict(request, **{flag: "false"}), identity_fn=str, save_fn=AsyncMock())
    assert error.value.status == 400
    resolve.assert_not_called()


@pytest.mark.parametrize("mode", ["single", "bulk", "collection"])
async def test_intake_scope_and_force_are_consistent(clean_state, monkeypatch, mode):
    _allow_public_urls(monkeypatch)
    url = "https://cdn.example.org/episode.mp4"
    album = "https://www.erome.com/a/album"
    item = _item(url, "ep", "Episode")
    monkeypatch.setattr(_bot, "queue_dedup_scope", "queue_only")
    _bot.encode_history["seen_unique_ids"][ytdlp_utils.dedup_url_key(url)] = {}
    _bot.encode_history["seen_unique_ids"][item["canonical_id"]] = {}
    monkeypatch.setattr(ytdlp_utils, "extract_collection", AsyncMock(return_value={
        "kind": "playlist", "title": "Album", "items": [item], "truncated": False, "total_discovered": 1,
    }))
    if mode == "collection":
        monkeypatch.setattr(ytdlp_utils, "validate", AsyncMock(return_value=(album, "best")))
    fn = intake.enqueue_bulk_urls if mode == "bulk" else intake.enqueue_direct_url
    request = {
        "bulk": {"urls": [url]},
        "single": {"url": url, "yt": False},
        "collection": {"url": album, "yt": True, "collection": True},
    }[mode]
    await fn(request, identity_fn=str, save_fn=AsyncMock(return_value=True))
    assert len(_bot.queue) == 1
    await fn(dict(request, force=True), identity_fn=str, save_fn=AsyncMock(return_value=True))
    assert len(_bot.queue) == 2
    assert sum(meta.get("force_dup", False) for meta in _bot.queue_meta.values()) == 1


@pytest.mark.parametrize("explicit", [False, True])
async def test_truncated_collection_returns_partial_review(clean_state, monkeypatch, explicit):
    _allow_public_urls(monkeypatch)
    monkeypatch.setattr(ytdlp_utils, "extract_collection", AsyncMock(return_value={
        "kind": "playlist", "items": [_item("https://cdn.example.org/1.mp4", "ep", "Episode")],
        "truncated": True, "total_discovered": 1,
    }))
    request = {"urls": "# comment\n\nhttps://www.erome.com/a/album", "expand_collections": True}
    if explicit:
        request["limit"] = 1
    result = await intake.enqueue_bulk_urls(request, identity_fn=str, save_fn=AsyncMock(return_value=True))
    assert result["enqueued"] == 1 and result["review_count"] == 1
    row, = result["review"]
    assert row["index"] == 0 and row["line_index"] == 2
    assert row["partial"] and row["selected"] == 1 and row["remaining"]["start"] == 2
    assert row["partial_reason"] == ("explicit_limit" if explicit else "budget")
