"""Restored completed-file history must respect its retention cap without a new UID."""
from unittest.mock import AsyncMock

from bot.config import _bot
from bot.utils import history_utils


def test_oversized_dedup_hydration_keeps_newest_valid_entries(monkeypatch):
    raw = {f"uid-{i}": {"name": f"clip-{i}.mkv"} for i in range(9)}
    raw["bad"] = None
    raw[""] = {"name": "empty-key"}
    monkeypatch.setattr(_bot, "encode_history", {"records": [], "seen_unique_ids": raw})
    monkeypatch.setattr(history_utils, "MAX_SEEN_UNIQUE_IDS", 3)
    assert list(history_utils.ensure_history_dict()["seen_unique_ids"]) == ["uid-6", "uid-7", "uid-8"]
    assert len(raw) == 11


async def test_append_without_uid_still_bounds_restored_dedup_history(monkeypatch):
    raw = {f"uid-{i}": {"name": f"clip-{i}.mkv"} for i in range(9)}
    monkeypatch.setattr(_bot, "encode_history", {"records": [], "seen_unique_ids": raw})
    monkeypatch.setattr(history_utils, "MAX_SEEN_UNIQUE_IDS", 3)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(history_utils, "save2db2", save)
    await history_utils.record_encode_history(name="new.mkv", input_bytes=1000, output_bytes=500, elapsed_s=1)
    saved = save.await_args.args[0]
    assert list(saved["seen_unique_ids"]) == ["uid-6", "uid-7", "uid-8"]
    assert list(_bot.encode_history["seen_unique_ids"]) == ["uid-6", "uid-7", "uid-8"]
    assert len(raw) == 9
