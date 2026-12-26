"""Regression coverage for Wrapped units and non-blocking local rendering."""
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import wrapped_report


def test_wrapped_binary_units_and_legacy_aliases(monkeypatch):
    gib = 1024**3
    monkeypatch.setattr(_bot, "wrapped_report_enabled", True, raising=False)
    stats = wrapped_report.build_wrapped_stats(
        records=[{"name": "test clip", "input_bytes": 3 * gib,
                  "output_bytes": gib, "timestamp": 1_700_000_000}],
        now_ts=1_700_000_001,
    )
    assert stats["enabled"] is True
    assert stats["input_gib"] == stats["input_gb"] == 3
    assert stats["output_gib"] == stats["output_gb"] == 1
    assert stats["saved_gib"] == stats["saved_gb"] == 2
    assert stats["top_saving"]["saved_gib"] == stats["top_saving"]["saved_gb"] == 2
    assert wrapped_report._storage_label(stats) == ("STORAGE SAVED", "2.00 GiB (66.7%)")
    assert wrapped_report._storage_label(
        {"saved_gb": -1, "saved_pct": -10}
    ) == ("STORAGE GROWTH", "1.00 GiB (10.0%)")
    assert wrapped_report.render_wrapped_card_png(stats).startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_wrapped_command_honors_live_setting_and_offloads_render(monkeypatch):
    monkeypatch.setattr("bot.utils.msg_utils.user_is_owner", lambda _: True)
    event = SimpleNamespace(sender_id=1, chat_id=1, reply=AsyncMock())
    client = SimpleNamespace(send_photo=AsyncMock())
    loop_thread = threading.get_ident()
    calls = []

    def build(period):
        calls.append(("build", threading.get_ident(), period))
        return {"period": period, "jobs_count": 2, "saved_gib": 1, "saved_pct": 50}

    def render(_):
        calls.append(("render", threading.get_ident(), None))
        return b"synthetic png"

    monkeypatch.setattr(wrapped_report, "build_wrapped_stats", build)
    monkeypatch.setattr(wrapped_report, "render_wrapped_card_png", render)
    monkeypatch.setattr(_bot, "wrapped_report_enabled", False, raising=False)
    await wrapped_report.wrapped_cmd(event, "weekly", client)
    assert calls == []
    event.reply.assert_awaited_once()
    client.send_photo.assert_not_awaited()

    monkeypatch.setattr(_bot, "wrapped_report_enabled", True, raising=False)
    await wrapped_report.wrapped_cmd(event, "monthly", client)
    assert [entry[0] for entry in calls] == ["build", "render"]
    assert all(entry[1] != loop_thread for entry in calls)
    assert calls[0][2] == "monthly"
    client.send_photo.assert_awaited_once()
    assert "1.00 GiB" in client.send_photo.await_args.kwargs["caption"]


def test_wrapped_speed_matches_history_throughput_for_unequal_jobs():
    """Short fast clips must not dominate the displayed aggregate speed."""
    ts = 1_700_000_000
    rows = [
        {"timestamp": ts, "media_seconds": 10, "encode_seconds": 1},
        {"timestamp": ts, "media_seconds": 1000, "encode_seconds": 1000},
        {"timestamp": ts, "media_seconds": 1000, "encode_seconds": 1, "remuxed": True},
        {"timestamp": ts, "media_seconds": 1000, "encode_seconds": 1, "status": "failed"},
        {"timestamp": ts, "media_seconds": True, "encode_seconds": 1},
        {"timestamp": ts + 2, "media_seconds": 1000, "encode_seconds": 1},
    ]
    stats = wrapped_report.build_wrapped_stats(records=rows, now_ts=ts + 1)
    assert stats["jobs_count"] == 4
    assert stats["avg_speed_x"] == 1.01


def test_wrapped_speed_not_measured_when_aggregate_timing_overflows():
    ts = 1_700_000_000
    rows = [{"timestamp": ts, "media_seconds": 1e308, "encode_seconds": 1e308}] * 2
    assert wrapped_report.build_wrapped_stats(records=rows, now_ts=ts)["avg_speed_x"] is None
