"""An unusable legacy variants field must not lose newly completed history."""
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import history_utils


@pytest.mark.parametrize("old_variants", ["legacy", [1], 17, {"old": {"file_id": "old-fixture"}}])
@pytest.mark.parametrize("save_ok", [True, False])
async def test_receipt_append_with_legacy_variants(monkeypatch, old_variants, save_ok):
    old = {"name": "old.mkv", "variants": old_variants}
    other = {"name": "unrelated.mkv", "variants": {"other": {"file_id": "other-fixture"}}}
    history = {"records": [], "seen_unique_ids": {"uid": old, "other": other}}
    monkeypatch.setattr(_bot, "encode_history", history)
    persist = AsyncMock(return_value=save_ok)
    monkeypatch.setattr(history_utils, "save2db2", persist)
    receipt = {"recipe_fp": "new", "file_id": "new-fixture"}
    await history_utils.record_encode_history(
        name="new.mkv", input_bytes=1000, output_bytes=500, elapsed_s=1,
        file_unique_id="uid", delivery_receipt=receipt,
    )
    assert persist.await_count == 1
    written = persist.await_args.args[0]
    expected_variants = {**(old_variants if isinstance(old_variants, dict) else {}), "new": receipt}
    assert written["seen_unique_ids"]["uid"]["variants"] == expected_variants
    assert written["seen_unique_ids"]["other"] == other
    assert written["records"][-1]["name"] == "new.mkv"
    if save_ok:
        assert _bot.encode_history["seen_unique_ids"]["uid"]["variants"] == expected_variants
    else:
        assert _bot.encode_history["seen_unique_ids"]["uid"] == old
        assert _bot.encode_history["records"] == []


@pytest.mark.parametrize(("codec", "family"), [("libx265", "hevc"), ("libx264", "h264"), ("libsvtav1", "av1")])
@pytest.mark.parametrize("height", [0, 720])
async def test_speed_ledger_does_not_overwrite_completed_filename(monkeypatch, codec, family, height):
    monkeypatch.setattr(_bot, "encode_history", {"records": []})
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(history_utils, "save2db2", persist)
    receipt = {"recipe_fp": "fixture", "file_id": "neutral-file"}
    await history_utils.record_encode_history(
        name="neutral-clip.mkv", input_bytes=2 * 1048576, output_bytes=1048576,
        elapsed_s=2, media_seconds=10, codec=codec, preset="fast", height=height,
        file_unique_id="neutral-uid", delivery_receipt=receipt,
    )
    saved = persist.await_args.args[0]
    assert saved["records"][-1]["name"] == "neutral-clip.mkv"
    assert saved["speed_ewma"][f"mbs/{family}:any"] == 1.0
    assert saved["seen_unique_ids"]["neutral-uid"]["name"] == "neutral-clip.mkv"
    assert saved["seen_unique_ids"]["neutral-uid"]["variants"] == {"fixture": receipt}
    assert history_utils.lookup_seen_unique_id("neutral-uid")["name"] == "neutral-clip.mkv"
