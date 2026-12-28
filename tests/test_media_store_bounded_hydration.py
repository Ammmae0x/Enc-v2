"""Legacy oversized stores must not allocate a full list for a bounded prefix."""

import tracemalloc

import pytest

from bot.utils import adaptive_brain, media_report_store, storyboard


@pytest.mark.parametrize(
    "module,cache_name,cap,value",
    [
        (adaptive_brain, "_calibration", adaptive_brain.MAX_CALIBRATION_BUCKETS, {"count": 2}),
        (storyboard, "_manual_tags", 500, ["#example"]),
    ],
)
def test_large_restored_store_only_materializes_bounded_prefix(
    monkeypatch, module, cache_name, cap, value,
):
    raw = {f"entry-{i}": value for i in range(100_000)}
    # Preserve the established first-N position semantics, even when one row
    # is invalid. No later row should displace an existing valid entry.
    raw["entry-1"] = None
    expected = {k: v for k, v in list(raw.items())[:cap] if v is not None}
    monkeypatch.setattr(media_report_store, "read_media_store", lambda *_: (True, raw))
    monkeypatch.setattr(module, "_loaded", False)
    monkeypatch.setattr(module, cache_name, {})
    tracemalloc.start()
    try:
        assert module._ensure_loaded_locked()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert getattr(module, cache_name) == expected
    assert len(raw) == 100_000
    assert peak < 256 * 1024, f"hydration allocated {peak:,} bytes"
