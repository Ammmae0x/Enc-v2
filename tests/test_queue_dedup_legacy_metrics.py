"""Partial legacy sizes and durations must not stop duplicate checking."""
from types import SimpleNamespace

import pytest

from bot.utils.queue_intel import duplicate


@pytest.mark.parametrize("scope", ["queue_only", "history_only"])
def test_queue_dedup_skips_invalid_metrics_and_uses_numeric_strings(scope):
    queue = {1: ["Episode.mkv"], 2: ["Episode.webm"]}
    meta = {
        1: {"size_bytes": "not recorded", "media_seconds": "invalid"},
        2: {"size_bytes": "1000000", "media_seconds": "90.5"},
    }
    history = [
        {"name": "Episode.mkv", "input_bytes": "not recorded", "media_seconds": "invalid"},
        {"name": "Episode.webm", "input_bytes": "1000000", "media_seconds": "90.5"},
    ]
    state = SimpleNamespace(queue_dedup_scope=scope)
    assert duplicate("Episode.mp4", 90.5, 1000000, queue, meta, history, state)
    assert not duplicate("Episode.mp4", 90.5, 1200000, queue, meta, history, state)
    assert not duplicate("Episode.mp4", float("inf"), 1000000, queue, meta, history, state)
    assert not duplicate("New episode.mp4", 90.5, 1000000, queue, meta, history, state)


@pytest.mark.parametrize("scope", ["queue_only", "history_only"])
def test_dedup_skips_malformed_restored_rows_without_missing_valid_duplicate(scope):
    queue = {1: None, 2: [], 3: ["Episode.mkv"], 4: ["Episode.webm"]}
    meta = {3: "legacy invalid", 4: {"size_bytes": 1000, "media_seconds": 90}}
    history = [None, "legacy text", [], {"title": "Episode", "input_bytes": 1000, "media_seconds": 90}]
    state = SimpleNamespace(queue_dedup_scope=scope)
    assert duplicate("Episode.mp4", 90, 1000, queue, meta, history, state)
    assert not duplicate("Different.mp4", 90, 1000, queue, meta, history, state)



def test_dedup_history_snapshot_preserves_retained_boundary_without_mutation(monkeypatch):
    from bot.config import _bot
    from bot.utils import history_utils

    rows = [{"name": "old"}, None, {"name": "kept-1"}, {"name": "kept-2"}, "malformed"]
    history = {"records": rows, "seen_unique_ids": {"keep": {"name": "fixture"}}}
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 2)
    assert [row["name"] for row in history_utils.history_records_for_dedup()] == ["kept-1", "kept-2"]
    assert history["records"] is rows and len(rows) == 5


@pytest.mark.parametrize("scope", ["queue_only", "history_only"])
@pytest.mark.parametrize("title,candidate,other", [
    ("Series 12.5", "Series 12.5.MKV", "Series 12.mp4"),
    ("Series.12.5", "Series.12.5.webm", "Series.12.6.mp4"),
    ("Series.2026", "Series.2026.mp4", "Series.mp4"),
    ("Series 12.25", "Series 12.25.mp4", "Series 12.5.mkv"),
])
def test_dedup_preserves_dotted_extensionless_titles(scope, title, candidate, other):
    """A dot/episode number in a bare title is not a file extension."""
    queue = {1: [title]}
    meta = {1: {"size_bytes": 1000000, "media_seconds": 90.5}}
    history = [{"title": title, "name": "encoded.mkv", "input_bytes": 1000000,
                "media_seconds": 90.5}]
    state = SimpleNamespace(queue_dedup_scope=scope)
    assert not duplicate(other, 90.5, 1000000, queue, meta, history, state)
    assert duplicate(candidate, 90.5, 1000000, queue, meta, history, state)
