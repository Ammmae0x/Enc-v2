"""Incomplete old lifetime records must not block history or new encodes."""

from unittest.mock import AsyncMock

from bot.config import _bot
from bot.utils import history_utils


def test_history_records_renders_valid_parts_of_legacy_cards(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"lifetime_records": {
        "lifetime_jobs": 5,
        "best_savings_pct": {"value": "n/a", "name": "unknown compression"},
        "best_savings_bytes": {"value": "12345", "pct": "n/a", "name": "saved.mkv"},
        "fastest_fps": {"value": "30.5", "speed_x": "n/a", "name": "fast.mkv"},
    }})
    html, _ = history_utils.format_history_records_report()
    assert "saved.mkv" in html
    assert "30.5 fps" in html and "fast.mkv" in html
    assert "unknown compression" not in html


async def test_next_encode_replaces_invalid_best_savings_measurement(monkeypatch):
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(history_utils, "save2db2", save)
    monkeypatch.setattr(_bot, "encode_history", {"lifetime_records": {
        "lifetime_jobs": 5,
        "best_savings_pct": {"value": None, "name": "old.mkv"},
        "largest_input_bytes": {"value": 2000, "name": "largest.mkv"},
    }})
    await history_utils.record_encode_history(name="new.mkv", input_bytes=200, output_bytes=100, elapsed_s=10)
    lifetime = _bot.encode_history["lifetime_records"]
    assert lifetime["lifetime_jobs"] == 6
    assert lifetime["best_savings_pct"]["value"] == 50
    assert lifetime["best_savings_pct"]["name"] == "new.mkv"
    assert lifetime["largest_input_bytes"]["name"] == "largest.mkv"
    save.assert_awaited_once()


def test_lifetime_report_uses_net_storage_not_sum_of_only_positive_jobs(monkeypatch):
    from bot.utils.history_utils import _hbs0

    monkeypatch.setattr(_bot, "encode_history", {"lifetime_records": {
        "lifetime_jobs": 2,
        "lifetime_in_bytes": 2000,
        "lifetime_out_bytes": 2500,
        "lifetime_saved_bytes": 500,  # one job saved 500; another grew by 1000
    }})
    html, _ = history_utils.format_history_records_report()
    assert "Storage Growth" in html
    assert f"<code>{_hbs0(500)}</code> (<code>25.0%</code>)" in html
    assert "Total Space Saved" not in html


def test_lifetime_net_savings_exclude_growth_from_positive_saved_total(monkeypatch):
    from bot.utils.history_utils import _hbs0

    monkeypatch.setattr(_bot, "encode_history", {"lifetime_records": {
        "lifetime_jobs": 2,
        "lifetime_in_bytes": 3000,
        "lifetime_out_bytes": 2500,
        "lifetime_saved_bytes": 1000,
    }})
    html, _ = history_utils.format_history_records_report()
    assert "Total Space Saved" in html
    assert f"<code>{_hbs0(500)}</code> (<code>16.7%</code>)" in html


def test_legacy_only_savings_counter_does_not_claim_known_net_change(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {"lifetime_records": {
        "lifetime_jobs": 2,
        "lifetime_saved_bytes": 500,
    }})
    html, _ = history_utils.format_history_records_report()
    assert "Recorded Savings (net unavailable)" in html
    assert "Total Space Saved" not in html


def test_partial_legacy_card_reuses_complete_lifetime_aggregates(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {
        "total_jobs": 5,
        "total_input_bytes": 5000,
        "total_output_bytes": 6000,
        "lifetime_records": {
            "lifetime_jobs": 5,
            "best_savings_bytes": {"value": 1000, "name": "old.mkv"},
        },
    })
    html, _ = history_utils.format_history_records_report()
    assert "Storage Growth" in html
    assert "<code>20.0%</code>" in html
    assert "old.mkv" in html


def test_lifetime_report_does_not_mix_smaller_history_with_more_complete_records(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {
        "total_jobs": 2,
        "total_input_bytes": 2000,
        "total_output_bytes": 1000,
        "lifetime_records": {
            "lifetime_jobs": 5,
            "lifetime_in_bytes": 5000,
            "lifetime_out_bytes": 2500,
        },
    })
    html, _ = history_utils.format_history_records_report()
    assert "Lifetime Jobs:</b> <code>5</code>" in html
    assert "<code>50.0%</code>" in html


def test_legacy_backfill_excludes_noncompleted_and_unmeasured_savings(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {
        "total_jobs": 4, "total_input_bytes": 1400, "total_output_bytes": 500,
        "records": [
            {"name": "valid.mkv", "input_bytes": 100, "output_bytes": 40},
            {"name": "pending.mkv", "input_bytes": 5000, "output_bytes": 5, "status": "pending"},
            {"name": "failed.mkv", "input_bytes": 6000, "output_bytes": 6, "success": False},
            {"name": "held.mkv", "input_bytes": 7000, "output_bytes": 7, "quarantined": True},
            {"name": "unknown-output.mkv", "input_bytes": 1000},
            {"name": "boolean-output.mkv", "input_bytes": 300, "output_bytes": True},
        ],
    })
    lifetime = history_utils.ensure_history_dict()["lifetime_records"]
    assert lifetime["lifetime_jobs"] == 4  # cumulative counters remain authoritative
    assert lifetime["best_savings_pct"]["name"] == "valid.mkv"
    assert lifetime["best_savings_pct"]["value"] == 60
    assert lifetime["best_savings_bytes"]["value"] == 60
    assert lifetime["largest_input_bytes"]["name"] == "unknown-output.mkv"
    html, _ = history_utils.format_history_records_report()
    assert "unknown-output.mkv" in html
    assert "→ <code>—</code>" in html
    assert "100.0%" not in html
    assert "pending.mkv" not in html and "failed.mkv" not in html and "held.mkv" not in html


def test_legacy_backfill_keeps_measured_negative_savings(monkeypatch):
    monkeypatch.setattr(_bot, "encode_history", {
        "total_jobs": 1, "total_input_bytes": 100, "total_output_bytes": 120,
        "records": [
            {"name": "grew.mkv", "input_bytes": "100", "output_bytes": "120"},
            {"name": "invalid.mkv", "input_bytes": True, "output_bytes": 1},
        ],
    })
    lifetime = history_utils.ensure_history_dict()["lifetime_records"]
    assert lifetime["best_savings_pct"]["name"] == "grew.mkv"
    assert lifetime["best_savings_pct"]["value"] == -20
    assert lifetime["best_savings_bytes"] is None


def test_backfill_compares_exact_percentages_and_skips_unneeded_timestamps(monkeypatch):
    records = [
        {"name": "best.mkv", "input_bytes": 100000, "output_bytes": 49996, "timestamp": 1_700_000_000},
        {"name": "almost.mkv", "input_bytes": 100000, "output_bytes": 49997, "timestamp": 1_700_000_001},
        *[{"name": "smaller.mkv", "input_bytes": 900, "output_bytes": 800, "timestamp": 1_700_000_002} for _ in range(80)],
    ]
    monkeypatch.setattr(_bot, "encode_history", {
        "total_jobs": len(records),
        "records": records,
        "daily_history": {"2026-12-01": {"jobs": 1, "input_bytes": 900, "output_bytes": 800}},
    })
    parsed = []
    parse = history_utils.parse_history_timestamp

    def track_timestamp(value, **kwargs):
        parsed.append(value)
        return parse(value, **kwargs)

    monkeypatch.setattr(history_utils, "parse_history_timestamp", track_timestamp)
    lifetime = history_utils.ensure_history_dict(now_ts=1_798_000_000)["lifetime_records"]
    assert lifetime["best_savings_pct"]["name"] == "best.mkv"
    assert 1_700_000_002 not in parsed
