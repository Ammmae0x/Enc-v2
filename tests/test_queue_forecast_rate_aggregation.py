"""One-pass forecast rates preserve independent row eligibility and summation."""
import random

from bot.utils import queue_intel as qi


def _reference(records):
    values = []
    for key, denom, default, encoding_only in (
        ("input_bytes", "media_seconds", 1e6, False),
        ("encode_seconds", "media_seconds", 1.0, True),
        ("input_bytes", "dl_seconds", 5e6, False),
        ("output_bytes", "input_bytes", 0.5, False),
        ("output_bytes", "up_seconds", 3e6, False),
    ):
        numerator = denominator = 0.0
        for record in records:
            if not isinstance(record, dict) or (encoding_only and record.get("remuxed")):
                continue
            value, base = qi._positive(record.get(key)), qi._positive(record.get(denom))
            if value and base:
                numerator += value
                denominator += base
        values.append((qi._positive(numerator / denominator) if denominator else 0.0, default))
    return (*[v or default for v, default in values], any(v for v, _ in values))


def test_one_pass_matches_independent_ratios_for_mixed_legacy_rows():
    rng = random.Random(61)
    values = [None, True, False, "bad", "12.5", 0, -1, 3.75, 1000, float("inf"), float("nan"), 1e308]
    keys = ("input_bytes", "media_seconds", "encode_seconds", "dl_seconds", "output_bytes", "up_seconds")
    for n in (0, 1, 20, 200, 2000):
        history = ["invalid", None, 42] + [
            {key: rng.choice(values) for key in keys if rng.random() > 0.2}
            | {"remuxed": i % 5 == 0} for i in range(n)
        ]
        expected = _reference(history)
        assert qi._forecast_rates(history) == expected
        assert qi._forecast_rates(iter(history)) == expected


def test_one_pass_parses_shared_metrics_only_once(monkeypatch):
    positive = qi._positive
    calls = []

    def counted(value):
        calls.append(value)
        return positive(value)

    monkeypatch.setattr(qi, "_positive", counted)
    history = [{"input_bytes": 100, "media_seconds": 10, "encode_seconds": 20,
                "dl_seconds": 5, "output_bytes": 30, "up_seconds": 3}] * 2000
    assert qi._forecast_rates(history) == (10.0, 2.0, 20.0, 0.3, 10.0, True)
    assert len(calls) == 6 * len(history) + 5
    assert qi._forecast_rates([]) == (1e6, 1.0, 5e6, 0.5, 3e6, False)


def test_forecast_excludes_incomplete_job_measurements_but_accepts_legacy_successes():
    measured = {
        "input_bytes": 1000, "media_seconds": 10, "encode_seconds": 20,
        "dl_seconds": 5, "output_bytes": 300, "up_seconds": 3,
    }
    discarded = [
        {**measured, "status": status, "output_bytes": 990, "encode_seconds": 1}
        for status in ("failed", "held", "pending", "cancelled")
    ] + [
        {**measured, "success": False, "output_bytes": 990},
        {**measured, "quarantined": True, "output_bytes": 990},
    ]
    completed = [measured, {**measured, "status": "completed"}, {**measured, "status": "success"}]
    expected = qi._forecast_rates(completed)
    assert expected == (100.0, 2.0, 200.0, 0.3, 100.0, True)
    assert qi._forecast_rates(completed + discarded * 10) == expected
    assert qi._forecast_rates(discarded) == (1e6, 1.0, 5e6, 0.5, 3e6, False)
    rows = [{"name": "Neutral example", "size_bytes": 10_000_000, "media_seconds": 100}]
    assert qi.forecast(rows, completed + discarded * 10, detail=True).splitlines()[:2] == qi.forecast(rows, completed, detail=True).splitlines()[:2]
