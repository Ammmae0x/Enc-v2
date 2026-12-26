"""Preset benchmark polling needs records, not unrelated history rollups."""
import threading

import pytest

from bot.config import _bot
from bot.web import api, ops


@pytest.mark.asyncio
async def test_preset_benchmarks_skip_unrelated_rollups(monkeypatch):
    class UnusedRollup(dict):
        def items(self):
            raise AssertionError("preset benchmarks copied unused daily history")

    records = [
        {"preset": "fast720", "media_seconds": 30, "encode_seconds": 10,
         "input_bytes": 1000, "output_bytes": 600, "ssim": 0.97},
        {"preset": "fast720", "status": "failed"},
        None,
    ]
    monkeypatch.setattr(_bot, "encode_history", {
        "records": records, "daily": UnusedRollup(day={"jobs": 1}),
        "daily_history": UnusedRollup(day={"jobs": 1}),
    })
    expected = ops.presets_snapshot(records)
    assert await api.snapshot("/api/presets", {}) == expected


@pytest.mark.asyncio
async def test_preset_record_projection_and_benchmark_share_worker(monkeypatch):
    records = [{"preset": "fast720"}, None]
    calls = []
    event_thread = threading.get_ident()

    def history():
        calls.append(("snapshot", threading.get_ident()))
        return records

    def benchmarks(rows):
        calls.append(("benchmark", threading.get_ident()))
        assert rows is records
        return {"items": []}

    monkeypatch.setattr(api, "history_records_snapshot", history)
    monkeypatch.setattr(ops, "presets_snapshot", benchmarks)
    assert await api.snapshot("/api/presets", {}) == {"items": []}
    assert [label for label, _ in calls] == ["snapshot", "benchmark"]
    assert calls[0][1] == calls[1][1] != event_thread
