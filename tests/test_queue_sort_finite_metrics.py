"""Bad legacy size and duration measurements stay after known pending jobs."""

from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.workers.handlers import queue, queue_bulk


@pytest.mark.parametrize("huge", [False, True])
async def test_dashboard_size_sort_keeps_unknown_metrics_at_tail(monkeypatch, huge):
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    _bot.queue.update({i: [name] for i, name in enumerate(
        ("Active", "A unknown", "B unknown", "Large", "Small"),
        start=1,
    )})
    _bot.queue_meta.update({
        2: {"size_bytes": "nan"},
        3: {"size_bytes": 10**400 if huge else "inf"},
        4: {"size_bytes": 20},
        5: {"size_bytes": "5"},
    })
    await queue_bulk.sort_pending("size")
    assert list(_bot.queue) == [1, 5, 4, 2, 3]


@pytest.mark.parametrize("invalid", ["nan", "inf", "-inf"])
def test_descending_duration_does_not_promote_nonfinite_values(invalid):
    names = {"unknown": ["A unknown"], "long": ["Long"], "short": ["Short"]}
    meta = {
        "unknown": {"media_seconds": invalid},
        "long": {"media_seconds": 30},
        "short": {"media_seconds": 5},
    }
    ordered = sorted(
        names, key=lambda qid: queue_bulk._sort_key_metric(qid, names[qid], meta, "dur", True),
    )
    assert ordered == ["long", "short", "unknown"]
