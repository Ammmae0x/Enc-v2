"""Dashboard controls target only the displayed encoder or foreground job."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from bot.web import api
from bot.workers.auto import job_control


def encoder(enc_id, attempt):
    state = NS(get_processed_seconds=lambda: 20, fps=24, speed_str="2x", total_size=100, bitrate="200k")
    return NS(
        enc_id=enc_id, dashboard_preview_id=attempt, _progress_state=state,
        _total_duration=100, _input_bytes=1000, _input_file="fixture.mkv",
        _compute_eta_seconds=lambda *_: 30, _get_active_elapsed_seconds=lambda: 10,
        _is_paused=False, pause=Mock(return_value=True), resume=Mock(return_value=True),
    )


async def test_standalone_encode_never_cancels_the_unrelated_queued_download(monkeypatch):
    qid = (1, 2)
    current = NS(stage="download", job=NS(queue_id=qid, download=True, sdt=None))
    monkeypatch.setattr(api.einfo, "queue_id", qid)
    monkeypatch.setattr(job_control, "active", current)
    enc = encoder("manual", "attempt-manual")
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [enc])
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(job_control, "cancel", cancel)
    displayed = api.overview()["active_job"]
    assert displayed["stage"] == "encode"
    with pytest.raises(api.APIError):
        await api.encode_action("cancel", {"id": displayed["id"], "confirm": True})
    cancel.assert_not_awaited()
    assert displayed["can_cancel"] is False
    assert (await api.encode_action("pause", {"id": displayed["id"]}))["ok"]
    enc.pause.assert_called_once()


async def test_old_attempt_id_cannot_pause_a_successor(monkeypatch):
    monkeypatch.setattr(job_control, "active", None)
    monkeypatch.setattr(api.einfo, "queue_id", None)
    old = encoder("same-id", "attempt-old")
    new = encoder("same-id", "attempt-new")
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [old])
    prior = api.overview()["active_job"]["id"]
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [new])
    with pytest.raises(web.HTTPConflict):
        await api.encode_action("pause", {"id": prior})
    new.pause.assert_not_called()
    fresh = api.overview()["active_job"]["id"]
    assert prior != fresh
    await api.encode_action("pause", {"id": fresh})
    new.pause.assert_called_once()


async def test_owned_encode_can_cancel_but_wrong_encoder_cannot(monkeypatch):
    qid = (1, 2)
    own, other = encoder("queue-job", "own-attempt"), encoder("other", "other-attempt")
    current = NS(stage="encode", job=NS(queue_id=qid, _id="queue-job", encode=own))
    monkeypatch.setattr(api.einfo, "queue_id", qid)
    monkeypatch.setattr(job_control, "active", current)
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(job_control, "cancel", cancel)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [other, own])
    with pytest.raises(api.APIError):
        await api.encode_action("cancel", {"id": api.overview()["active_job"]["id"], "confirm": True})
    cancel.assert_not_awaited()
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [own, other])
    display = api.overview()["active_job"]
    assert display["can_cancel"] is True
    await api.encode_action("cancel", {"id": display["id"], "confirm": True, "requeue": True})
    cancel.assert_awaited_once_with(current, True)


async def test_download_retry_has_a_distinct_control_identity(monkeypatch):
    qid = (1, 2)
    job = NS(queue_id=qid, download=True, sdt=None)
    old = job_control.RunningStage(job, "download", None)
    new = job_control.RunningStage(job, "download", None)
    monkeypatch.setattr(api.einfo, "queue_id", qid)
    monkeypatch.setattr(api, "get_all_active_encoders", list)
    monkeypatch.setattr(job_control, "active", old)
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(job_control, "cancel", cancel)
    prior = api.overview()["active_job"]["id"]
    monkeypatch.setattr(job_control, "active", new)
    with pytest.raises(web.HTTPConflict):
        await api.encode_action("cancel", {"id": prior, "confirm": True})
    cancel.assert_not_awaited()
    fresh = api.overview()["active_job"]
    assert fresh["id"] != prior and fresh["can_cancel"] is True
    await api.encode_action("cancel", {"id": fresh["id"], "confirm": True})
    cancel.assert_awaited_once_with(new, False)
