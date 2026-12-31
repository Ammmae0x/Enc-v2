import asyncio
import pickle
import random
import threading
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from bson import BSON
from pymongo.errors import AutoReconnect, DuplicateKeyError

from bot.config import _bot
from bot.startup import before
from bot.utils import db_utils, local_db_utils, mongo_blob
from bot.utils.ytdlp_utils import MAX_PLAYLIST_ITEMS_LIMIT


STORES = {"queue": "queue", "queue_meta": "queue_meta", "batches": "batch_queue"}


class MemoryCollection:
    def __init__(self):
        self.docs = {}
        self.prunes = []
        self.before_replace = lambda doc: None
        self.before_update = lambda fields: None
        self.after_update = lambda: None

    def replace_one(self, query, doc, *, upsert):
        assert upsert and query == {"_id": doc["_id"]}
        self.before_replace(doc)
        assert len(BSON.encode(doc)) < 16 * 1024 * 1024
        self.docs[doc["_id"]] = doc.copy()
        return True

    def update_one(self, query, update, *, upsert):
        fields = update["$set"]
        self.before_update({name: value for name, value in fields.items() if name in STORES})
        doc_id = query["_id"]
        previous = self.docs.get(doc_id)
        if previous is None and not upsert:
            return SimpleNamespace(matched_count=0, upserted_id=None)
        if previous is not None and not self._matches(previous, query):
            if upsert:
                raise DuplicateKeyError("root already exists")
            return SimpleNamespace(matched_count=0, upserted_id=None)
        doc = {"_id": doc_id, **(previous or {}), **fields}
        assert len(BSON.encode(doc)) <= 16 * 1024 * 1024
        self.docs[doc_id] = doc
        self.after_update()
        return SimpleNamespace(matched_count=int(previous is not None), upserted_id=None if previous else doc_id)

    @staticmethod
    def _matches(doc, query):
        return all(
            key not in doc if value == {"$exists": False}
            else doc.get(key) == value
            for key, value in query.items() if key != "_id"
        )

    def find_one(self, query, projection=None):
        doc = self.docs.get(query["_id"])
        if doc is None or not self._matches(doc, query):
            return None
        if projection is None:
            return doc.copy()
        return {key: doc[key] for key in projection if key in doc}

    def delete_many(self, query):
        self.prunes.append(query)
        for doc_id, doc in list(self.docs.items()):
            if all(doc.get(key) == value for key, value in query.items()):
                del self.docs[doc_id]


@pytest.fixture
def collection(monkeypatch):
    coll = MemoryCollection()
    monkeypatch.setattr(mongo_blob, "DEFAULT_CHUNK_BYTES", 1024)
    monkeypatch.setattr(db_utils, "database", True)
    monkeypatch.setattr(db_utils, "queuedb", coll)
    for attr in ("_unsettled", "_db_write_locks", "_db_write_seq", "_db_written_seq", "_pending_write_data"):
        monkeypatch.setattr(db_utils, attr, {})
    for attr in ("_unhydrated_mongo_keys", "_unhydrated_mongo_stores"):
        monkeypatch.setattr(local_db_utils, attr, set())
    return coll


def make_snapshot(seed, count=12):
    rng = random.Random(seed)
    queue, meta, batches = {}, {}, {}
    for i in range(count):
        key = (42, i)
        url = f"https://example.test/{rng.randbytes(350).hex()}"
        queue[key] = [f"episode-{i}.mkv", (42, None), ("", "", ("aria2", ""), None, (False, url))]
        meta[key] = {"title": rng.randbytes(350).hex()}
        batches[key] = [url, {0: rng.randbytes(350).hex()}]
    return {"queue": queue, "queue_meta": meta, "batches": batches}


def set_snapshot(snapshot):
    for name, target in STORES.items():
        store = getattr(_bot, target)
        store.clear()
        store.update(snapshot.get(name, {}))


def assert_snapshot(snapshot):
    assert {name: getattr(_bot, target) for name, target in STORES.items()} == snapshot


def load_fields(coll):
    set_snapshot({})
    for name, target in STORES.items():
        before.load_db(coll, name, getattr(_bot, target), "dict")


def test_inline_zlib_round_trip(collection):
    value = {(42, 1): "episode.mkv"}
    compressed = zlib.compress(pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL), level=1)
    manifest, gen = mongo_blob.encode_mongo_field(collection, "queue", value, chunk_bytes=len(compressed))
    assert manifest == {"__enc_v2_blob__": 1, "codec": "zlib", "chunked": False, "data": compressed}
    assert gen is None
    assert not collection.docs
    assert mongo_blob.decode_mongo_field(collection, "queue", manifest) == value


async def test_chunked_generation_round_trip_and_pruning(collection):
    previous = make_snapshot(1)
    set_snapshot(previous)
    assert await db_utils.save2db_queue_and_batches()
    old_doc = collection.docs[before.bot_id].copy()
    old_chunks = set(collection.docs) - {before.bot_id}

    latest = make_snapshot(2)

    def check_before_commit(fields):
        assert old_chunks <= collection.docs.keys()
        assert collection.docs[before.bot_id] == old_doc
        for name, manifest in fields.items():
            assert manifest["count"] > 1
            assert manifest["owner_id"] == before.bot_id
            assert manifest["gen"] != old_doc[name]["gen"]
            assert mongo_blob.decode_mongo_field(collection, name, manifest) == latest[name]

    collection.before_update = check_before_commit
    set_snapshot(latest)
    assert await db_utils.save2db_queue_and_batches()
    assert old_chunks.isdisjoint(collection.docs)
    assert len(collection.prunes) == len(STORES)
    load_fields(collection)
    assert_snapshot(latest)
    set_snapshot({})
    assert before.hydrate_mongo_queue(collection)
    assert_snapshot(latest)

    collection.before_update = lambda fields: None
    set_snapshot({})
    assert await db_utils.save2db_queue_and_batches()
    assert set(collection.docs) == {before.bot_id}
    assert all(not collection.docs[before.bot_id][name]["chunked"] for name in STORES)


def test_shared_collection_chunk_pruning_is_owner_scoped(collection):
    a = {"neutral": random.Random(1).randbytes(400)}
    b = {"neutral": random.Random(2).randbytes(400)}
    old_a, gen_a = mongo_blob.encode_mongo_field(collection, "queue", a, chunk_bytes=64, owner_id="bot-a")
    other, gen_b = mongo_blob.encode_mongo_field(collection, "queue", b, chunk_bytes=64, owner_id="bot-b")
    legacy, gen_legacy = mongo_blob.encode_mongo_field(collection, "queue", b, chunk_bytes=64)
    new_a, gen_new = mongo_blob.encode_mongo_field(collection, "queue", b, chunk_bytes=64, owner_id="bot-a")
    assert len({gen_a, gen_b, gen_legacy, gen_new}) == 4

    mongo_blob.prune_chunk_generation(collection, "queue", gen_a, owner_id="bot-a")
    with pytest.raises(ValueError, match="missing"):
        mongo_blob.decode_mongo_field(collection, "queue", old_a, owner_id="bot-a")
    assert mongo_blob.decode_mongo_field(collection, "queue", new_a, owner_id="bot-a") == b
    assert mongo_blob.decode_mongo_field(collection, "queue", other, owner_id="bot-b") == b
    assert mongo_blob.decode_mongo_field(collection, "queue", legacy, owner_id="bot-b") == b
    with pytest.raises(ValueError, match="owner mismatch"):
        mongo_blob.decode_mongo_field(collection, "queue", other, owner_id="bot-a")

    # Removing the superseded generation leaves the other owner and legacy rows intact.
    mongo_blob.prune_chunk_generation(collection, "queue", gen_new, owner_id="bot-a")
    with pytest.raises(ValueError, match="missing"):
        mongo_blob.decode_mongo_field(collection, "queue", new_a, owner_id="bot-a")
    assert mongo_blob.decode_mongo_field(collection, "queue", other, owner_id="bot-b") == b
    assert mongo_blob.decode_mongo_field(collection, "queue", legacy, owner_id="bot-b") == b
    before_ids = set(collection.docs)
    mongo_blob.prune_chunk_generation(collection, "queue", gen_legacy, owner_id=None)
    assert set(collection.docs) == before_ids


@pytest.mark.parametrize("interrupt", [False, True], ids=["failure", "cancellation"])
async def test_interrupted_staging_preserves_previous_manifest(collection, interrupt):
    previous = make_snapshot(1)
    set_snapshot(previous)
    assert await db_utils.save2db_queue_and_batches()
    old_doc = collection.docs[before.bot_id].copy()
    old_chunks = set(collection.docs) - {before.bot_id}
    collection.prunes.clear()
    entered, release = threading.Event(), threading.Event()

    def stop_staging(doc):
        if doc["field"] == "queue_meta":
            if not interrupt:
                raise OSError("chunk write failed")
            entered.set()
            assert release.wait(3)

    collection.before_replace = stop_staging
    set_snapshot(make_snapshot(2))
    if interrupt:
        task = asyncio.create_task(db_utils.save2db_queue_and_batches())
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(OSError, match="chunk write failed"):
            await db_utils.save2db_queue_and_batches()

    assert collection.docs[before.bot_id] == old_doc
    assert old_chunks == (collection.docs.keys() - {before.bot_id})
    assert collection.prunes
    assert not db_utils.queue_write_pending()
    load_fields(collection)
    assert_snapshot(previous)


async def test_ambiguous_commit_prunes_only_after_reconciliation(collection):
    set_snapshot(make_snapshot(1))
    assert await db_utils.save2db_queue_and_batches()
    old_chunks = set(collection.docs) - {before.bot_id}
    collection.prunes.clear()
    latest = make_snapshot(2)

    def lose_acknowledgement():
        raise AutoReconnect("reply lost")

    collection.after_update = lose_acknowledgement
    set_snapshot(latest)
    with pytest.raises(db_utils.QueueWriteUnknown):
        await db_utils.save2db_queue_and_batches()
    assert not collection.prunes
    assert old_chunks <= collection.docs.keys()
    await db_utils.reconcile_queue_writes()
    assert not db_utils.queue_write_pending()
    assert len(collection.prunes) == len(STORES)
    assert old_chunks.isdisjoint(collection.docs)
    load_fields(collection)
    assert_snapshot(latest)


async def test_prune_failure_preserves_committed_manifest(collection, monkeypatch):
    set_snapshot(make_snapshot(1))
    assert await db_utils.save2db_queue_and_batches()

    def fail_prune(_query):
        raise AutoReconnect("prune failed")

    monkeypatch.setattr(collection, "delete_many", fail_prune)
    latest = make_snapshot(2)
    set_snapshot(latest)
    assert await db_utils.save2db_queue_and_batches()
    assert not db_utils.queue_write_pending()
    load_fields(collection)
    assert_snapshot(latest)


@pytest.mark.parametrize("damage", ["missing", "corrupt", "index"])
async def test_damaged_chunk_blocks_hydration(collection, damage):
    set_snapshot(make_snapshot(1))
    assert await db_utils.save2db_queue_and_batches()
    manifest = collection.docs[before.bot_id]["queue_meta"]
    chunk_id = f"chunk:queue_meta:{manifest['gen']}:0"
    if damage == "missing":
        del collection.docs[chunk_id]
    elif damage == "corrupt":
        collection.docs[chunk_id]["data"] += b"x"
    else:
        collection.docs[chunk_id]["idx"] = -1

    previous = make_snapshot(2)
    set_snapshot(previous)
    with pytest.raises(ValueError, match="queue_meta"):
        mongo_blob.decode_mongo_field(collection, "queue_meta", manifest)
    before.load_db(collection, "queue_meta", _bot.queue_meta, "dict")
    assert local_db_utils.is_store_unhydrated("queue_meta")
    assert not before.hydrate_mongo_queue(collection)
    assert set(db_utils.unhydrated_queue_stores()) == set(STORES)
    assert_snapshot(previous)


def test_legacy_pickle_loads_all_queue_fields(collection):
    snapshot = make_snapshot(1)
    collection.docs[before.bot_id] = {name: pickle.dumps(value) for name, value in snapshot.items()}
    load_fields(collection)
    assert_snapshot(snapshot)
    set_snapshot({})
    assert before.hydrate_mongo_queue(collection)
    assert_snapshot(snapshot)


def test_dashboard_collection_limit_copy():
    js = (Path(__file__).resolve().parents[1] / "bot/web/js/views/queue.js").read_text()
    assert f"const MAX_PLAYLIST_ITEMS_LIMIT = {MAX_PLAYLIST_ITEMS_LIMIT:_};" in js
    assert "all (up to ${COLLECTION_LIMIT_LABEL})" in js
    assert "innerHTML" not in js


@pytest.mark.parametrize("damage", [None, "missing", "truncated", "index", "checksum", "zero_count"])
def test_chunk_validation_uses_primary_keys(collection, monkeypatch, damage):
    value = {"neutral": random.Random(14).randbytes(512)}
    manifest, _ = mongo_blob.encode_mongo_field(collection, "queue", value, chunk_bytes=64, owner_id="bot-a")
    queries = []
    first_id = f"chunk:queue:{manifest['gen']}:0"
    read = collection.find_one

    def find_one(query):
        queries.append(query)
        chunk = read(query)
        if damage == "index" and query["_id"] == first_id:
            return {**chunk, "idx": -1}
        return chunk

    monkeypatch.setattr(collection, "find_one", find_one)
    if damage == "missing":
        manifest["count"] += 1
    elif damage == "truncated":
        manifest["count"] -= 1
    elif damage == "checksum":
        manifest["sha256"] = "0" * 64
    elif damage == "zero_count":
        manifest["count"] = 0
    if damage is None:
        assert mongo_blob.decode_mongo_field(collection, "queue", manifest, owner_id="bot-a") == value
        assert queries == [
            {"_id": f"chunk:queue:{manifest['gen']}:{idx}", "owner_id": "bot-a"}
            for idx in range(manifest["count"])
        ]
    else:
        monkeypatch.setattr(mongo_blob.zlib, "decompress", lambda *_: pytest.fail("inflate before validation"))
        with pytest.raises(ValueError, match="Invalid MongoDB blob"):
            mongo_blob.decode_mongo_field(collection, "queue", manifest, owner_id="bot-a")
        assert bool(queries) == (damage != "zero_count")
