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
