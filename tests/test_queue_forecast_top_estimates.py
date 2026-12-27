"""Keep the longest-estimate ranking identical while skipping losing candidates."""

import builtins
import random

import pytest

from bot.utils import queue_intel as qi


def _reference(rows, rates):
    source_rate, encode, download_rate, output_ratio, upload_rate, _ = rates
    top = []
    for row in rows:
        size = qi._positive(row.get("size_bytes"))
        duration = qi._positive(row.get("media_seconds"))
        size = size or (duration or 600) * source_rate
        mb = size / 1024**2
        cost = (duration or size / source_rate) * encode + size * (
            1 / download_rate + output_ratio / upload_rate
        )
        top.append((cost, mb, str(row.get("name") or "Unknown")[:65]))
        top = sorted(top, reverse=True)[:5]
    return [
        f"{n}. {name} · {mb:.0f} MB · {cost / 60:.1f} min"
        for n, (cost, mb, name) in enumerate(top, 1)
    ]


@pytest.mark.parametrize("count", [1, 4, 5, 6, 1000])
def test_top_estimates_match_previous_ranking(count):
    rng = random.Random(749)
    rows = [
        {
            "name": rng.choice(["Alpha", "Zulu", "Long name " * 8, None, "Alpha"]),
            "size_bytes": rng.choice([None, False, "unknown", 1_000_000, 8_000_000]),
            "media_seconds": rng.choice([None, "bad", 120, 120, 10]),
        }
        for _ in range(count)
    ]
    history = [
        {"input_bytes": 200_000_000, "output_bytes": 90_000_000,
         "media_seconds": 200, "encode_seconds": 650, "dl_seconds": 15, "up_seconds": 30}
    ]
    actual = qi.forecast(rows, history, detail=True).split("Longest estimates\n")[1].splitlines()
    assert actual == _reference(rows, qi._forecast_rates(history))


def test_losing_candidates_do_not_repeatedly_sort(monkeypatch):
    calls = 0

    def counted_sorted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return builtins.sorted(*args, **kwargs)

    monkeypatch.setattr(qi, "sorted", counted_sorted, raising=False)
    rows = [
        {"name": f"Neutral {i}", "size_bytes": 1_000_000, "media_seconds": i}
        for i in range(2000, 0, -1)
    ]
    assert "1. Neutral 2000" in qi.forecast(rows, [], detail=True)
    assert calls == 1


def test_overflowed_legacy_cost_preserves_previous_order(monkeypatch):
    # Extreme historic ratios can make the fallback size underflow to zero and its
    # transfer contribution undefined. Preserve the old sort even there.
    rates = (1e-300, 1.0, 5e-324, 0.5, 3e6, True)
    monkeypatch.setattr(qi, "_forecast_rates", lambda records: rates)
    rows = [
        {"name": str(i), "size_bytes": 1_000_000, "media_seconds": 10 + i}
        for i in range(7)
    ] + [{"name": "Undefined", "media_seconds": 5e-324}] + [
        {"name": str(i), "size_bytes": 1_000_000, "media_seconds": i}
        for i in range(50, 40, -1)
    ]
    actual = qi.forecast(rows, [], detail=True).split("Longest estimates\n")[1].splitlines()
    assert actual == _reference(rows, rates)
