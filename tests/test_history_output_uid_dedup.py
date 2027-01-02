"""Prevent accidental re-encoding of an exactly previously delivered Telegram output."""
from types import SimpleNamespace

import pytest

from bot.utils import history_utils


def test_only_successful_unsplit_telegram_delivery_provides_uid():
    media = SimpleNamespace(file_unique_id="out-unique")
    message = SimpleNamespace(video=media)
    assert history_utils.telegram_delivered_output_uid(
        SimpleNamespace(success=True, part_count=1, message=message)
    ) == "out-unique"
    assert history_utils.telegram_delivered_output_uid(
        SimpleNamespace(success=False, part_count=1, message=message)
    ) == ""
    assert history_utils.telegram_delivered_output_uid(
        SimpleNamespace(success=True, part_count=2, message=message)
    ) == ""
    assert history_utils.telegram_delivered_output_uid(None) == ""


@pytest.mark.parametrize(
    "destination,part_count,success,uid,expected",
    [
        ("telegram", 1, True, "exact-output", "exact-output"),
        ("telegram", 1, True, None, ""),
        ("telegram", 1, True, 123, ""),
        ("telegram", 1, True, "x" * 257, ""),
        ("telegram", 2, True, "exact-output", ""),
        ("telegram", True, True, "exact-output", ""),
        ("telegram", 1, False, "exact-output", ""),
        ("other", 1, True, "exact-output", ""),
    ],
)
def test_recovered_uid_requires_exact_successful_unsplit_telegram_receipt(
    destination, part_count, success, uid, expected,
):
    result = SimpleNamespace(
        destination=destination, part_count=part_count, success=success,
        message=None, message_ids=(321,), output_file_unique_id=uid,
    )
    assert history_utils.telegram_delivered_output_uid(result) == expected


def test_exact_output_identity_detected_without_input_ledger_change(monkeypatch):
    history = {
        "seen_unique_ids": {"original": {"name": "encoded.mkv", "ts": 1, "size": 100}},
        "records": [
            {"name": "encoded.mkv", "timestamp": 2, "output_bytes": 40,
             "output_file_unique_id": "encoded-uid"},
            {"name": "failed.mkv", "status": "failed", "output_file_unique_id": "failed-uid"},
            {"name": "similar-size.mkv", "output_bytes": 40},
        ],
    }
    monkeypatch.setattr(history_utils._bot, "encode_history", history)
    assert history_utils.lookup_seen_unique_id("original") == history["seen_unique_ids"]["original"]
    assert history_utils.lookup_seen_unique_id("encoded-uid") == {
        "name": "encoded.mkv", "ts": 2, "size": 40,
    }
    assert history_utils.lookup_seen_unique_id("failed-uid") is None
    assert history_utils.lookup_seen_unique_id("other-uid") is None
    assert list(history["seen_unique_ids"]) == ["original"]


@pytest.mark.asyncio
async def test_record_encode_history_retains_exact_output_uid(monkeypatch):
    monkeypatch.setattr(history_utils._bot, "encode_history", {})
    snapshots = []
    async def saved(snap, store):
        assert store == "history"
        snapshots.append(snap)
        return True
    monkeypatch.setattr(history_utils, "save2db2", saved)
    await history_utils.record_encode_history(
        name="neutral.mkv", input_bytes=100, output_bytes=50,
        elapsed_s=2, file_unique_id="input-uid", output_file_unique_id="output-uid",
    )
    assert history_utils.lookup_seen_unique_id("input-uid")["name"] == "neutral.mkv"
    assert history_utils.lookup_seen_unique_id("output-uid")["size"] == 50
    assert snapshots[-1]["records"][-1]["output_file_unique_id"] == "output-uid"


@pytest.mark.parametrize("scope,expected", [
    ("history_only", [(1, "exact")]),
    ("both", [(1, "exact")]),
    ("queue_only", []),
])
def test_queue_cleanup_recognizes_delivered_output_without_pruning_protected_rows(scope, expected):
    from bot.utils.ytdlp_utils import find_duplicate_queue_qids

    qids = [(1, name) for name in ("exact", "forced", "active", "receipt", "failed", "similar")]
    exact, forced, active, receipt, failed, similar = qids
    queue = dict.fromkeys(qids)
    # Distinct output IDs isolate history dedup from intra-queue dedup.
    meta = {
        exact: {"file_unique_id": "done-output"},
        forced: {"file_unique_id": "forced-output", "force_dup": True},
        active: {"file_unique_id": "active-output"},
        receipt: {"file_unique_id": "receipt-output", "delivery_receipts_v1": {"r": {"pending": True}}},
        failed: {"file_unique_id": "failed-output"},
        similar: {"file_unique_id": "other-output"},
    }
    records = [
        {"output_file_unique_id": meta[qid]["file_unique_id"], "name": "same.mkv", "output_bytes": 40}
        for qid in (exact, forced, active, receipt)
    ] + [{"output_file_unique_id": "failed-output", "status": "failed", "name": "same.mkv"}]
    assert find_duplicate_queue_qids(
        queue, meta, history_records=records, protected_qids={active}, scope=scope,
    ) == expected
    assert list(queue) == qids
    assert list(meta) == qids


@pytest.mark.parametrize("row", [
    {"output_file_unique_id": "x", "status": "failed"},
    {"output_file_unique_id": "x", "success": False},
    {"output_file_unique_id": "x", "quarantined": True},
    {"output_file_unique_id": " x "},
    {"output_file_unique_id": "x" * 257},
    {"output_file_unique_id": 42},
    {"output_file_unique_id": False},
    {"output_file_unique_id": ""},
])
def test_malformed_or_unsuccessful_output_is_not_dedup_evidence(monkeypatch, row):
    from bot.utils.ytdlp_utils import collect_existing_dedup_keys

    monkeypatch.setattr(history_utils._bot, "encode_history", {"records": [row]})
    assert history_utils.lookup_seen_unique_id(str(row["output_file_unique_id"])) is None
    assert collect_existing_dedup_keys(history_records=[row], scope="history_only") == set()


@pytest.mark.asyncio
async def test_input_identity_survives_receipt_ledger_eviction_within_retained_history(monkeypatch):
    from bot.utils.ytdlp_utils import collect_existing_dedup_keys

    monkeypatch.setattr(history_utils._bot, "encode_history", {})
    monkeypatch.setattr(history_utils, "MAX_SEEN_UNIQUE_IDS", 2)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 4)
    snapshots = []

    async def saved(snap, store, **kwargs):
        assert store == "history"
        snapshots.append(snap)
        return True

    monkeypatch.setattr(history_utils, "save2db2", saved)
    for i in range(5):
        await history_utils.record_encode_history(
            name=f"neutral-{i}.mkv", input_bytes=100 + i, output_bytes=50 + i,
            elapsed_s=2, file_unique_id=f"input-{i}", output_file_unique_id=f"output-{i}",
        )
    persisted = snapshots[-1]
    assert list(persisted["seen_unique_ids"]) == ["input-3", "input-4"]
    assert len(persisted["records"]) == 4
    # Simulate a restore using the actual persisted records and receipt map.
    monkeypatch.setattr(history_utils._bot, "encode_history", persisted)
    assert history_utils.lookup_seen_unique_id("input-1")["size"] == 101
    assert history_utils.lookup_seen_unique_id("output-1")["size"] == 51
    assert history_utils.lookup_seen_unique_id("input-0") is None
    assert "input-1" in collect_existing_dedup_keys(
        history_seen=persisted["seen_unique_ids"], history_records=persisted["records"], scope="history",
    )
    assert history_utils.lookup_exact_variant_receipt("input-1", "unknown") is None
    await history_utils.clear_encode_history()
    assert history_utils.lookup_seen_unique_id("input-1") is None


@pytest.mark.parametrize("row", [
    {"file_unique_id": "x", "status": "failed"},
    {"file_unique_id": "x", "success": False},
    {"file_unique_id": "x", "quarantined": True},
    {"file_unique_id": " x "},
    {"file_unique_id": "x" * 257},
    {"file_unique_id": 42},
])
def test_retained_input_lookup_rejects_invalid_or_failed_rows(monkeypatch, row):
    from bot.utils.ytdlp_utils import collect_existing_dedup_keys

    monkeypatch.setattr(history_utils._bot, "encode_history", {"records": [row]})
    assert history_utils.lookup_seen_unique_id(str(row["file_unique_id"])) is None
    assert collect_existing_dedup_keys(history_records=[row], scope="history_only") == set()


def test_retained_input_identity_is_not_a_dashboard_or_csv_projection():
    from bot.web.api import HISTORY_KEYS
    from bot.web.ops import HISTORY_CSV_COLUMNS

    assert "file_unique_id" not in HISTORY_KEYS
    assert "file_unique_id" not in HISTORY_CSV_COLUMNS
