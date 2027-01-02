"""Regression tests ensuring prefetch selection and reconciliation agree with the scheduler."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.workers.auto import transcode_retry
from bot.workers.downloaders import dl_cache, dl_helpers, dl_prefetch

NOW = 1_800_000_000.0


def _entry(name: str, backend: str = "tg", url: str | None = None):
    return [name, (1, None), ("v1", None, (backend, "None"), None, (True, url))]


@pytest.mark.parametrize(
    ("policy", "qw", "sg", "paused_head", "held_head", "missing_sub_head"),
    [
        ("fifo", False, False, True, False, False),
        ("fifo", False, False, False, True, False),
        ("fifo", False, False, False, False, True),
        ("fifo", True, False, False, False, False),
        ("fifo", False, True, False, False, False),
        ("sjf", False, False, False, False, False),
        ("smart_hybrid", False, False, False, False, False),
    ],
)
def test_prefetch_selection_and_reconcile_match_scheduler(
    monkeypatch, policy, qw, sg, paused_head, held_head, missing_sub_head
):
    ak, h1, h2 = (1, 10), (1, 11), (1, 12)
    queue = {
        ak: _entry("Active.mkv"),
        h1: _entry("SeriesA EP02.mkv" if sg else "Big.mkv"),
        h2: _entry("SeriesA EP01.mkv" if sg else "Small.mkv"),
    }
    meta = {
        ak: {"priority": 1, "size_bytes": 100 << 20},
        h1: {
            "priority": 1,
            "size_bytes": 1500 << 20,
            "media_seconds": 3600,
            "enqueued_at": NOW,
            **({"host_paused": True} if paused_head else {}),
            **({"subtitle_missing": True} if missing_sub_head else {}),
        },
        h2: {"priority": 1, "size_bytes": 20 << 20, "media_seconds": 60, "enqueued_at": NOW},
    }
    monkeypatch.setattr(_bot, "queue", queue)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "queue_scheduler", policy)
    monkeypatch.setattr(_bot, "quick_wins_first", qw)
    monkeypatch.setattr(_bot, "series_grouping_enabled", sg)
    monkeypatch.setattr(_bot, "day_night_size_split", False)
    monkeypatch.setattr(_bot, "quick_streak", 0)
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "pause_after_current", False)
    monkeypatch.setattr(_bot, "shutting_down", False)
    monkeypatch.setattr(dl_helpers.einfo, "queue_id", ak)
    monkeypatch.setattr(time, "time", lambda: NOW)
    if held_head:
        from bot.utils import quarantine_utils

        monkeypatch.setattr(_bot, "quarantine", {quarantine_utils.key(h1): {"held": True}})
    else:
        monkeypatch.setattr(_bot, "quarantine", {})

    pm = dl_prefetch.PrefetchManager()
    monkeypatch.setattr(dl_helpers, "prefetch_manager", pm)
    cancelled = []
    monkeypatch.setattr(
        dl_helpers,
        "cancel_prefetch",
        lambda target_qid=None, **_kw: cancelled.append(target_qid) or True,
    )
    monkeypatch.setattr(dl_helpers.conf, "CACHE_DL", True)
    monkeypatch.setattr(pm, "has_disk_budget", lambda *_a, **_kw: True)
    monkeypatch.setattr(pm, "_suppress_prefetch_reason", lambda **_kw: None)

    sched_next, _ = transcode_retry.get_next_processable_job(queue, exclude_qids=(ak,))
    assert sched_next == h2
    pref_pair, _ = dl_cache._next_prefetch_target(ak)
    assert pref_pair is not None and pref_pair[0] == h2

    # In-flight prefetch for the true scheduled next job must not be cancelled.
    pm.in_flight = {h2: SimpleNamespace(done=lambda: False, cancel=lambda: None)}
    res = pm.reconcile_prefetch_with_queue(queue, active_qid=ak)
    assert h2 not in cancelled
    assert res["cancelled"] == []
