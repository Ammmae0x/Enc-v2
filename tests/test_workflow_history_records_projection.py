"""A History workflow simulation only needs the retained detail rows."""

import copy

import pytest

from bot.config import _bot
from bot.utils import workflow_engine
from bot.web import api


class _UnusedRollup(dict):
    def items(self):
        raise AssertionError("History-only simulation must not copy daily rollups")


@pytest.mark.asyncio
@pytest.mark.parametrize("row_kind", [list, tuple])
async def test_history_dry_run_reads_details_without_rollup_copies(monkeypatch, row_kind):
    rows = row_kind([
        {"id": "a", "name": "Neutral A", "height": 1080},
        {"id": "b", "name": "Neutral B", "height": 480},
        {"history_id": "c", "name": "Neutral C", "height": 720},
    ])
    rules = [{
        "id": "neutral",
        "name": "Neutral workflow",
        "trigger": "on_probe",
        "condition": {"field": "height", "op": ">=", "value": 720},
        "actions": [{"type": "select_preset", "params": {"preset": "balanced"}}],
    }]
    history = {"records": rows, "daily_history": _UnusedRollup({"day": {"jobs": 3}})}
    before = copy.deepcopy(rows)
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(_bot, "shutting_down", False)
    result = await api.change("/api/workflows/dry_run", {
        "source": "history", "rules": rules, "trigger": "on_probe",
    })
    expected = workflow_engine.dry_run(
        workflow_engine.validate_dry_run_rules(rules), list(rows), trigger="on_probe"
    )
    assert result == {"ok": True, **expected}
    assert result["matched_count"] == 2
    assert [r["id"] for r in result["matches"]] == ["a", "c"]
    assert history["records"] is rows and rows == before


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [None, {}, {"records": None}])
async def test_history_dry_run_handles_missing_records(monkeypatch, history):
    monkeypatch.setattr(_bot, "encode_history", history)
    monkeypatch.setattr(_bot, "shutting_down", False)
    result = await api.change("/api/workflows/dry_run", {
        "source": "history", "rules": [],
    })
    assert result == {"ok": True, "total_items": 0, "matched_count": 0, "matches": []}
