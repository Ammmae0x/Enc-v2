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
