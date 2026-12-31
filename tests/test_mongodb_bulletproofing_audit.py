"""Queue-root settlement, migration and hydration regression tests."""

import pickle
import random

import pytest
from bson import BSON
from pymongo.errors import AutoReconnect

from bot.config import _bot
from bot.startup import before
from bot.utils import db_utils, mongo_blob
from tests.test_scale_50k_mongodb_chunking import collection, make_snapshot, set_snapshot


async def test_uncommitted_write_reuses_staged_chunks(collection):
    set_snapshot(make_snapshot(1))
    assert await db_utils.save2db_queue_and_batches()
    previous = collection.docs[before.bot_id].copy()
    new = make_snapshot(2)
    set_snapshot(new)
    updates = []

    def disconnect(fields):
        updates.append(fields)
        raise AutoReconnect("request did not reach the primary")

    collection.before_update = disconnect
    with pytest.raises(db_utils.QueueWriteUnknown):
        await db_utils.save2db_queue_and_batches()
    staged_ids = set(collection.docs)
    assert collection.docs[before.bot_id] == previous

    collection.before_update = updates.append
    collection.before_replace = lambda _: pytest.fail("reconciliation must reuse staged chunks")
    await db_utils.reconcile_queue_writes()
    assert updates[0] == updates[1]
    assert not db_utils.queue_write_pending()
    assert set(collection.docs) < staged_ids
    assert mongo_blob.decode_mongo_field(collection, "queue", collection.docs[before.bot_id]["queue"]) == new["queue"]


async def test_divergent_writer_clears_latch_and_blocks_writes(collection):
    set_snapshot(make_snapshot(1))
    assert await db_utils.save2db_queue_and_batches()
    set_snapshot(make_snapshot(2))

    def disconnect(_):
        raise AutoReconnect("request did not reach the primary")

    collection.before_update = disconnect
    with pytest.raises(db_utils.QueueWriteUnknown):
        await db_utils.save2db_queue_and_batches()

    external = make_snapshot(3)
    collection.before_update = lambda _: None
    receipt = db_utils._stage_queue_write(collection, external, {})
    collection.update_one(receipt.query, {"$set": receipt.update}, upsert=receipt.upsert)
    await db_utils.reconcile_queue_writes()

    assert not db_utils.queue_write_pending()
    assert set(db_utils.unhydrated_queue_stores()) == {"queue", "queue_meta", "batches"}
    assert await db_utils.save2db() is False
    assert collection.docs[before.bot_id]["queue"] == receipt.update["queue"]
    assert before.hydrate_mongo_queue(collection)
    assert _bot.queue == external["queue"]


def test_delayed_prune_does_not_delete_newer_writer(collection):
    values = [make_snapshot(seed)["queue"] for seed in (1, 2, 3)]
    receipts = []
    for queue in values:
        receipt = db_utils._stage_queue_write(collection, {"queue": queue}, {})
        collection.update_one(receipt.query, {"$set": receipt.update}, upsert=receipt.upsert)
        receipts.append(receipt)

    _, writer_a, writer_b = receipts
    db_utils._prune_generations(collection, writer_a.superseded)
    for writer, value in zip((writer_a, writer_b), values[1:], strict=True):
        assert mongo_blob.decode_mongo_field(collection, "queue", writer.update["queue"]) == value
    db_utils._prune_generations(collection, writer_b.superseded)
    assert mongo_blob.decode_mongo_field(collection, "queue", writer_b.update["queue"]) == values[-1]


def test_more_than_eight_chunks_are_fetched_by_primary_key(collection, monkeypatch):
    value = {"payload": random.Random(18).randbytes(1200)}
    manifest, _ = mongo_blob.encode_mongo_field(collection, "queue", value, chunk_bytes=128, owner_id="audit")
    assert manifest["count"] > 8
    reads = []
    original = collection.find_one

    def find_key(query):
        reads.append(query)
        return original(query)

    monkeypatch.setattr(collection, "find_one", find_key)
    assert mongo_blob.decode_mongo_field(collection, "queue", manifest, owner_id="audit") == value
    assert reads == [
        {"_id": f"chunk:queue:{manifest['gen']}:{i}", "owner_id": "audit"}
        for i in range(manifest["count"])
    ]


async def test_mixed_legacy_root_moves_untouched_field_into_chunks(collection, monkeypatch):
    monkeypatch.setattr(mongo_blob, "DEFAULT_CHUNK_BYTES", 4 * 1024 * 1024)
    set_snapshot(make_snapshot(1))
    assert await db_utils.save2db_queue_and_batches()
    prior_batch = {"legacy": b"x" * (15 * 1024 * 1024)}
    collection.docs[before.bot_id]["batches"] = pickle.dumps(prior_batch)
    _bot.queue_meta[(42, 1)]["payload"] = random.Random(87).randbytes(2 * 1024 * 1024)

    assert await db_utils.save2db("queue")
    doc = collection.docs[before.bot_id]
    assert len(BSON.encode(doc)) <= 16 * 1024 * 1024
    assert doc["batches"]["chunked"] is True
    assert mongo_blob.decode_mongo_field(collection, "batches", doc["batches"]) == prior_batch
    assert mongo_blob.decode_mongo_field(collection, "queue_meta", doc["queue_meta"]) == _bot.queue_meta


def test_explicit_null_blocks_hydration_without_wiping_meta(collection):
    data = make_snapshot(4)
    set_snapshot(data)
    collection.docs[before.bot_id] = {"queue": pickle.dumps(data["queue"]), "queue_meta": None}
    assert not before.hydrate_mongo_queue(collection)
    assert _bot.queue_meta == data["queue_meta"]
    assert set(db_utils.unhydrated_queue_stores()) == {"queue", "queue_meta", "batches"}

    del collection.docs[before.bot_id]["queue_meta"]
    assert before.hydrate_mongo_queue(collection)
    assert _bot.queue_meta == {}
