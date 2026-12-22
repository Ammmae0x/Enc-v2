"""Legacy history lookups should neither rewrite the ledger nor fail an encode."""
from copy import deepcopy

import pytest

from bot.config import _bot
from bot.utils import history_utils


@pytest.mark.parametrize("invalid_mapping", [None, [], "legacy garbage"])
def test_missing_or_invalid_nested_mappings_are_read_only(monkeypatch, invalid_mapping):
    history = {
        "total_jobs": "9",
        "records": [{"name": "old.mkv", "media_seconds": 10}, None],
        "speed_ewma": invalid_mapping,
        "seen_unique_ids": invalid_mapping,
    }
    before = deepcopy(history)
    monkeypatch.setattr(_bot, "encode_history", history)

    def no_rewrite(*args, **kwargs):
        pytest.fail("read-only lookup must not normalize the retained history")

    monkeypatch.setattr(history_utils, "ensure_history_dict", no_rewrite)
    assert history_utils.lookup_speed_ewma_rtf(preset="fast", height=720) is None
    assert history_utils.lookup_seen_unique_id("uid") is None
    assert history_utils.lookup_exact_variant_receipt("uid", "recipe") is None
    assert _bot.encode_history is history
    assert history == before


@pytest.mark.parametrize("entry", ["legacy", 2, [], {"variants": "legacy"}, {"variants": [1]}])
def test_malformed_variant_ledger_is_an_ordinary_miss(monkeypatch, entry):
    history = {"seen_unique_ids": {"uid": entry}}
    before = deepcopy(history)
    monkeypatch.setattr(_bot, "encode_history", history)
    assert history_utils.lookup_exact_variant_receipt("uid", "recipe") is None
    assert history == before


def test_valid_variant_receipt_is_still_returned(monkeypatch):
    receipt = {"recipe_fp": "recipe", "is_split": False, "bot_id": 33, "file_id": "fixture"}
    monkeypatch.setattr(_bot, "encode_history", {"seen_unique_ids": {"uid": {"variants": {"recipe": receipt}}}})
    result = history_utils.lookup_exact_variant_receipt("uid", "recipe", bot_id=33)
    assert result == receipt
    assert result is not receipt
    assert history_utils.lookup_exact_variant_receipt("uid", "recipe", bot_id=34) is None
