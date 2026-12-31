"""Bounds and reuse for large queue reads and collection imports."""

from collections import OrderedDict
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import db_utils, media_naming, quarantine_utils, ytdlp_utils
from bot.web import api
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_cache, dl_helpers
from bot.workers.handlers import queue, queue_enqueue_collection as collection


def job(name, uri=None):
    return [name, (123, None), ("v1", None, ("aria2", "None"), None, (False, uri))]


@pytest.fixture
def dashboard_queue(monkeypatch):
    monkeypatch.setattr(api, "list_preset_names", list)
    monkeypatch.setattr(api, "dashboard_ready_sizes", dict)
    monkeypatch.setattr(api, "_queue_page_cache", OrderedDict())
    monkeypatch.setattr(_bot, "paused", [0])
    monkeypatch.setattr(_bot, "queue", {})
    monkeypatch.setattr(_bot, "queue_meta", {})


async def test_large_page_token_is_cached(monkeypatch, dashboard_queue):
    _bot.queue.update({(1, i): job(f"{i}-" + ("media" * 75)) for i in range(300)})
    initial = await api.snapshot("/api/queue", {"page_size": 250})
    assert len(initial["items"]) == 250
    assert len(initial.serialized_bytes) > 64 * 1024

    def unexpected(*args):
        pytest.fail("Repeated large-page conditional poll projected the queue again")

    monkeypatch.setattr(api, "_queue_window", unexpected)
    assert (await api.snapshot("/api/queue", {"page_size": 250, "since": initial["snapshot_token"]}))["unchanged"]


async def test_retry_expiry_and_quarantine_commit_invalidate_cache(monkeypatch, dashboard_queue):
    mono = [20.0]
    wall = [1000.0]
    monkeypatch.setattr(api, "time", SimpleNamespace(monotonic=lambda: mono[0], time=lambda: wall[0]))
    qid = (1, 2)
    _bot.queue[qid] = job("pending")
    _bot.queue_meta[qid] = {"retry": {"eligible_at": 1000.5}}
    initial_query = {"page": 1}
    first = await api.snapshot("/api/queue", initial_query)
    assert first["items"][0]["stage"] == "retrying"
    query = {**initial_query, "since": first["snapshot_token"]}
    assert (await api.snapshot("/api/queue", query))["unchanged"]

    wall[0] += 0.5
    mono[0] += 0.5
    ready = await api.snapshot("/api/queue", query)
    assert ready["items"][0]["stage"] == "queued"
    # Quarantine can change independently of the queue's structural revision.
    quarantine_utils.commit({quarantine_utils.key(qid): {"held": True, "count": 3}}, mirror=False)
    held = await api.snapshot("/api/queue", {**initial_query, "since": ready["snapshot_token"]})
    assert held["items"][0]["stage"] == "held"


@pytest.mark.parametrize("policy", ["fifo", "smart_hybrid"])
def test_prefetch_prunes_once_and_checks_each_candidate_once(monkeypatch, policy):
    entries = dict.fromkeys(((1, i) for i in range(50_000)), job("remote", "https://example.test/media"))
    monkeypatch.setattr(_bot, "queue", entries)
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(_bot, "queue_scheduler", policy)
    monkeypatch.setattr(transcode, "retry_deadlines", lambda **_: {})
    monkeypatch.setattr(transcode, "retry_eligible_at", lambda *_: 0)
    counts = {"prune": 0, "ready": 0}

    def prune():
        counts["prune"] += 1

    def ready(qid, *, prune=True):
        assert not prune
        counts["ready"] += 1
        return False

    monkeypatch.setattr(dl_helpers.prefetch_manager, "prune_missing", prune)
    monkeypatch.setattr(dl_helpers.prefetch_manager, "has_ready", ready)
    assert dl_cache._next_prefetch_target((1, 0)) == (None, 0)
    assert counts == {"prune": 1, "ready": 49_999}


def test_sequential_filename_collisions_use_per_stem_counter():
    names = set()
    suffixes = {}
    start = perf_counter()
    for _ in range(500):
        candidate = media_naming.disambiguate_filename("Same title", ".mkv", names, suffix_counters=suffixes)
        assert candidate not in names
        names.add(candidate)
    assert perf_counter() - start < 0.15
    assert "Same title (500).mkv" in names


def test_preview_retains_one_50k_collection_and_respects_aggregate_bytes(monkeypatch):
    monkeypatch.setattr(queue, "_YT_COLLECTION_TOKENS", OrderedDict())
    row = {"url": "https://example.test/media", "title": "Example"}

    def register(items):
        return collection._register_yt_collection_token(
            chat_id=1, sender_id=2, base_msg_id=3, items=items, options={},
            title="Collection", kind="playlist", total_discovered=len(items), skipped_dups=0,
        )

    small = register([row])
    large = register([row] * 50_000)
    assert list(queue._YT_COLLECTION_TOKENS) == [large]
    assert small not in queue._YT_COLLECTION_TOKENS
    assert len(queue._YT_COLLECTION_TOKENS[large]["items"]) == 50_000

    queue._YT_COLLECTION_TOKENS.clear()
    first = register([row] * 3)
    monkeypatch.setattr(queue, "_YT_COLLECTION_BYTES", queue._YT_COLLECTION_TOKENS[first]["retained_bytes"])
    second = register([row] * 3)
    assert list(queue._YT_COLLECTION_TOKENS) == [second]
    with pytest.raises(ValueError, match="memory limit"):
        register([row] * 4)


async def test_collection_reuses_dedup_across_commits_and_indexes_uids(monkeypatch):
    monkeypatch.setattr(_bot, "queue_dedup_scope", "queue_only")
    monkeypatch.setattr(queue, "_active_queue_uids", {})
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    original = ytdlp_utils.collect_existing_dedup_keys
    builds = []

    def collect(*args, **kwargs):
        builds.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(ytdlp_utils, "collect_existing_dedup_keys", collect)
    items = [
        {"url": f"https://example.test/v/{i}", "canonical_url": f"https://example.test/v/{i}",
         "canonical_id": f"collection:{i}", "title": "Same title"}
        for i in range(500)
    ]
    assert await collection._enqueue_yt_collection_items(
        items + [items[0]], chat_id=1, user_id=2, base_msg_id=3, options={"cust_v": "v1", "cust_fil": "f1"},
    ) == (500, 1, True)
    assert len(builds) == 1
    assert len(queue._active_queue_uids) == 500
    assert all(qid in _bot.queue for qid in queue._active_queue_uids.values())


def test_flat_meta_snapshot_skips_deepcopy_and_preserves_nested_isolation(monkeypatch):
    flat = {"priority": 1, "size_bytes": 23}
    nested = {"retry": {"eligible_at": 1000.0}}
    monkeypatch.setattr(_bot, "queue_meta", {(1, 1): flat, (1, 2): nested})
    snap = db_utils._queue_meta_snapshot()
    flat["priority"] = 2
    nested["retry"]["eligible_at"] = 3000
    assert snap == {(1, 1): {"priority": 1, "size_bytes": 23}, (1, 2): {"retry": {"eligible_at": 1000.0}}}
