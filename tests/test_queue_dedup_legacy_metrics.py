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
