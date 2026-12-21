"""Legacy ledger values must not break either preset stats surface."""

import json

import pytest

from bot.config import _bot
from bot.utils import smart_ops
from bot.web import api


@pytest.mark.asyncio
async def test_legacy_numeric_strings_and_unknown_values_in_preset_stats(monkeypatch):
    records = [
        {
            "preset": "fast720",
            "media_seconds": "30",
            "encode_seconds": "10",
            "input_bytes": "2000000000",
            "output_bytes": "1000000000",
            "saved_pct": "50",
            "ssim": "0.96",
        },
        {
            "preset": "fast720",
            "media_seconds": "unknown",
            "encode_seconds": "Infinity",
            "input_bytes": "5000000000",
            "saved_pct": "unknown",
            "ssim": "NaN",
        },
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": records})

    data = await api.snapshot("/api/presets", {})
    json.dumps(data, allow_nan=False)
    row = next(item for item in data["items"] if item["preset"] == "fast720")
    assert row == {
        "preset": "fast720",
        "jobs": 2,
        "speed": 3,
        "savings": 50,
        "ssim": 0.96,
        "saved_gb": 1,
    }
    assert "0.960" in "\n".join(smart_ops.stats_pages(records))


async def test_benchmark_ignores_unusable_legacy_rows(monkeypatch):
    records = [None, "unfinished", {"preset": "profile", "media_seconds": 36, "encode_seconds": 12}, []]
    monkeypatch.setattr(_bot, "encode_history", {"records": records})
    data = await api.snapshot("/api/presets", {})
    row = next(item for item in data["items"] if item["preset"] == "profile")
    assert row["jobs"] == 1
    assert row["speed"] == 3
    assert "profile" in "\n".join(smart_ops.stats_pages(records))


@pytest.mark.parametrize("records", [[], [None, "unfinished", []]])
def test_preset_stats_sends_an_empty_state_when_no_usable_records_exist(records):
    assert list(smart_ops.stats_pages(records)) == ["No completed jobs in history."]
