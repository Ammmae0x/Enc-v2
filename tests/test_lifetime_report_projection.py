"""Lifetime cards should read only required fields, not rewrite the ledger."""
import copy

from bot.config import _bot
from bot.utils import history_utils as hu


def _fixture():
    return {
        "total_jobs": 2000, "total_input_bytes": 200000, "total_output_bytes": 100000,
        "records": [{"name": "fixture.mkv", "input_bytes": 100, "output_bytes": 50}] * 2000,
        "daily_history": {"2026-12-28": {"jobs": 2000, "input_bytes": 200000, "output_bytes": 100000}},
        "speed_ewma": {f"codec-{i}": 1.5 for i in range(128)},
        "seen_unique_ids": {f"uid-{i}": {"name": "fixture.mkv"} for i in range(5000)},
        "lifetime_records": {
            "lifetime_jobs": "2000",
            "best_savings_pct": {"value": "50", "name": "fixture.mkv"},
        },
    }


def test_existing_lifetime_report_does_not_rebuild_unrelated_state(monkeypatch):
    raw = _fixture()
    identities = {key: id(value) for key, value in raw.items()}
    before = copy.deepcopy(raw)
    monkeypatch.setattr(_bot, "encode_history", raw)
    html, buttons = hu.format_history_records_report()
    assert "fixture.mkv" in html and "2000" in html and len(buttons) == 2
    assert raw == before
    assert {key: id(value) for key, value in raw.items()} == identities


def test_report_without_valid_record_rows_does_not_show_chart(monkeypatch):
    raw = _fixture()
    raw["records"] = [None, 1, "legacy"]
    monkeypatch.setattr(_bot, "encode_history", raw)
    _, buttons = hu.format_history_records_report()
    assert len(buttons) == 1
    assert raw["records"] == [None, 1, "legacy"]


def test_missing_legacy_lifetime_record_keeps_full_backfill(monkeypatch):
    raw = _fixture()
    del raw["lifetime_records"]
    monkeypatch.setattr(_bot, "encode_history", raw)
    html, buttons = hu.format_history_records_report()
    assert "fixture.mkv" in html and len(buttons) == 2
    assert raw["lifetime_records"]["best_savings_pct"]["value"] == 50


def test_projected_report_matches_normalized_legacy_cards(monkeypatch):
    raw = _fixture()
    raw["records"].append(None)
    raw["lifetime_records"].update({
        "largest_input_bytes": {"value": "1024", "out_bytes": True, "name": "largest.mkv"},
        "fastest_fps": {"value": "invalid"},
        "best_savings_bytes": {"value": "512", "pct": "n/a", "name": "largest.mkv"},
    })
    monkeypatch.setattr(_bot, "encode_history", raw)
    actual, buttons = hu.format_history_records_report()
    hu.ensure_history_dict()
    expected, normalized_buttons = hu.format_history_records_report()
    assert actual == expected
    assert str(buttons) == str(normalized_buttons)
