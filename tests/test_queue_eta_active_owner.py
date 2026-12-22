"""Queue forecasts use the exact queue encoder, not an overlapping manual encode."""
from types import SimpleNamespace as NS

import pytest

from bot.config import _bot
from bot.utils import queue_utils
from bot.utils.bot_utils import encode_info
from bot.workers.auto import job_control
from bot.workers.encoders import encode


def fixture_encoder(key, remaining):
    return NS(enc_id=key, _progress_state=NS(get_processed_seconds=lambda: 1),
              _get_active_elapsed_seconds=lambda: 1, _compute_eta_seconds=lambda *_: remaining)


@pytest.fixture
def forecast(monkeypatch):
    first, second, third = (1, 1), (1, 2), (1, 3)
    queue = {first: ["one"], second: ["two"], third: ["three"]}
    monkeypatch.setattr(_bot, "queue_meta", {key: {"media_seconds": 100} for key in queue})
    monkeypatch.setattr(queue_utils, "compute_speed_averages", lambda: ())
    monkeypatch.setattr(queue_utils, "estimate_job_seconds", lambda duration, **_: (duration, False))
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", set)
    monkeypatch.setattr(encode_info, "queue_id", None)
    monkeypatch.setattr(job_control, "active", None)
    monkeypatch.setattr(encode, "get_all_active_encoders", list)
    return queue, first, second, third


def test_manual_encode_does_not_replace_pending_job_eta(monkeypatch, forecast):
    queue, first, _, _ = forecast
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [fixture_encoder("manual", 2)])
    result = queue_utils.estimate_queue_totals({first: queue[first]})
    assert result["total_eta_s"] == 100 and result["job_count"] == 1


def test_owned_encode_behind_stage3_uses_its_own_remaining_eta(monkeypatch, forecast):
    queue, first, second, _third = forecast
    own = fixture_encoder("queue-encode", 7)
    other = fixture_encoder("manual", 2)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: {first})
    monkeypatch.setattr(encode_info, "queue_id", second)
    monkeypatch.setattr(job_control, "active", NS(stage="encode", job=NS(queue_id=second, _id="queue-encode", encode=own)))
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [other, own])
    result = queue_utils.estimate_queue_totals(queue)
    assert result["job_count"] == 2 and result["total_eta_s"] == 107


def test_upload_only_queue_has_no_remaining_encode_work(monkeypatch, forecast):
    queue, first, _, _ = forecast
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: {first})
    result = queue_utils.estimate_queue_totals({first: queue[first]})
    assert result["job_count"] == result["total_eta_s"] == 0


def test_invalid_live_eta_falls_back_to_media_estimate(monkeypatch, forecast):
    queue, first, _, _ = forecast
    monkeypatch.setattr(encode_info, "queue_id", first)
    result = queue_utils.estimate_queue_totals({first: queue[first]}, active_encoder=fixture_encoder("queue", float("inf")))
    assert result["total_eta_s"] == 100


async def test_queue_message_cumulative_finish_ignores_manual_encode(monkeypatch, forecast):
    from unittest.mock import AsyncMock

    _, first, second, _ = forecast
    def entry(name):
        return [name, (123, None), ("v1", "norm", (0, "enc"), None, (True, None))]
    monkeypatch.setattr(_bot, "queue", {first: entry("first.mkv"), second: entry("second.mkv")})
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(encode_info, "queue_id", first)
    monkeypatch.setattr(job_control, "active", NS(stage="download", job=NS(queue_id=first)))
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [fixture_encoder("manual", 2)])
    monkeypatch.setattr(queue_utils.tg_gate, "get_cached_user", AsyncMock(return_value=NS(first_name="Fixture")))
    monkeypatch.setattr(queue_utils, "project_finish_clock_with_window", lambda seconds, **_: f"time-{seconds}")
    message, _ = await queue_utils.get_queue_msg(page=1)
    assert message.count("time-200") >= 2  # queue total and cumulative row finish
    assert "time-102" not in message


async def test_inline_delivery_excludes_completed_encode_from_eta(monkeypatch, forecast):
    queue, first, second, third = forecast
    monkeypatch.setattr(encode_info, "queue_id", first)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: {second})

    async def inspect(_job):
        result = queue_utils.estimate_queue_totals(queue)
        assert result["job_count"] == 1 and result["total_eta_s"] == 100
        completed = queue_utils.estimate_queue_totals({first: queue[first], second: queue[second]})
        assert completed["job_count"] == completed["total_eta_s"] == 0

    await job_control.run_delivery(NS(queue_id=first), inspect)
    assert queue_utils.estimate_queue_totals({third: queue[third]})["total_eta_s"] == 100


async def test_queue_message_cumulative_finish_ignores_inline_delivery(monkeypatch, forecast):
    from unittest.mock import AsyncMock

    _, first, second, _ = forecast

    def entry(name):
        return [name, (123, None), ("v1", "norm", (0, "enc"), None, (True, None))]

    monkeypatch.setattr(_bot, "queue", {first: entry("first.mkv"), second: entry("second.mkv")})
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(encode_info, "queue_id", first)
    monkeypatch.setattr(queue_utils.tg_gate, "get_cached_user", AsyncMock(return_value=NS(first_name="Fixture")))
    monkeypatch.setattr(queue_utils, "project_finish_clock_with_window", lambda seconds, **_: f"time-{seconds}")

    async def inspect(_job):
        message, _ = await queue_utils.get_queue_msg(page=1)
        assert message.count("time-100") >= 2
        assert "time-200" not in message

    await job_control.run_delivery(NS(queue_id=first), inspect)
