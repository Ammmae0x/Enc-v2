"""Restored speed data must not block new completed jobs."""

from unittest.mock import AsyncMock

from bot.config import _bot
from bot.utils import history_utils


def test_speed_restore_ignores_unrepresentable_integer(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "bad:any": 10**400, "fast:any": "0.75",
        "negative:any": -1, "boolean:any": True,
        "nan:any": float("nan"), "inf:any": float("inf"),
    }})
    hist = history_utils.ensure_history_dict()
    assert hist["speed_ewma"] == {"fast:any": 0.75}


async def test_completed_job_persists_after_malformed_speed_restore(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": {
        "broken:any": 10**400, "other:any": "2.5",
    }})
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(history_utils, "save2db2", save)
    await history_utils.record_encode_history(
        name="fixture.mkv", input_bytes=1000, output_bytes=600,
        elapsed_s=5, media_seconds=10, codec="hevc", preset="fast",
    )
    assert _bot.encode_history["total_jobs"] == 1
    ewma = _bot.encode_history["speed_ewma"]
    assert "broken:any" not in ewma
    assert ewma["other:any"] == 2.5
    assert ewma["fast:any"] == 0.5
    save.assert_awaited_once()


def test_oversized_string_key_restore_keeps_newest_valid_order(monkeypatch):
    raw = {f"preset-{i}:any": "0.5" for i in range(400)}
    raw.update({"bad:any": "NaN", "bool:any": True, "zero:any": 0})
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": raw})
    normalized = history_utils.ensure_history_dict()["speed_ewma"]
    assert list(normalized) == [f"preset-{i}:any" for i in range(272, 400)]
    assert list(normalized.values()) == [0.5] * 128
    assert len(raw) == 403


def test_mixed_legacy_keys_retain_forward_update_semantics(monkeypatch):
    monkeypatch.setattr(history_utils, "MAX_SPEED_EWMA_KEYS", 2)
    raw = {1: "0.5", "2": 1, "1": 3, "3": 4}
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": raw})
    # Updating an existing normalized key does not refresh its insertion
    # position. A later distinct key therefore evicts it first.
    assert list(history_utils.ensure_history_dict()["speed_ewma"].items()) == [("2", 1.0), ("3", 4.0)]


def test_oversized_restore_parses_only_needed_newest_measurements(monkeypatch):
    class CountedNumber:
        calls = 0

        def __float__(self):
            CountedNumber.calls += 1
            return 0.5

    value = CountedNumber()
    raw = {f"preset-{i}:any": value for i in range(100_000)}
    raw["bad:any"] = float("inf")
    monkeypatch.setattr(_bot, "encode_history", {"speed_ewma": raw})
    normalized = history_utils.ensure_history_dict()["speed_ewma"]
    assert len(normalized) == 128
    assert CountedNumber.calls == 128
