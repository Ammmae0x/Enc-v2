"""The live card should show the codec in use, not the global preset's codec."""

import shutil
from unittest.mock import AsyncMock, Mock

import pytest

from bot.web import api
from bot.workers.encoders.encode import Encoder


async def test_overview_report_uses_running_ffmpeg_output_codec(monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg tools not installed")
    active_preset = 'ffmpeg -i "{}" -c:v libx265 "{}"'
    read = Mock(return_value={
        "name": None, "command": active_preset, "summary": "libx265",
    })
    monkeypatch.setattr(api.ops, "active_preset_info", read)
    encoder = Encoder("dashboard-codec-fixture", duration=0.5)
    monkeypatch.setattr(encoder, "_send_final_progress", AsyncMock())
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [encoder])
    await encoder.start([
        "ffmpeg", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=0.5",
        "-c:v", "libx264", "-threads", "1", "-f", "null", "-",
    ])
    try:
        view = api.overview()
        assert view["active_job"]["codec"] == "libx264"
        assert view["active_job"]["preset"] is None
        assert view["active_preset"]["summary"] == "libx265"
        read.assert_called_once_with()
    finally:
        await encoder.await_completion()
    assert encoder.process.returncode == 0


def test_preset_snapshot_reads_catalog_once(monkeypatch):
    from bot.web import ops

    command = 'ffmpeg -i "{}" -c:v libx264 "{}"'
    catalog = {"fast": {"command": command, "summary": "libx264"}}
    load = Mock(return_value=catalog)
    monkeypatch.setattr(ops.preset_utils, "load_presets", load)
    monkeypatch.setattr(ops.preset_utils, "get_active_ffmpeg_command", lambda: command)
    monkeypatch.setattr(ops, "benchmarks", lambda records: [])
    result = ops.presets_snapshot([])
    assert result["active"]["name"] == "fast"
    assert result["catalog"][0]["active"]
    load.assert_called_once_with()


def test_live_preset_is_from_the_exact_running_recipe(monkeypatch):
    from types import SimpleNamespace as NS

    qid = (42, 1)
    monkeypatch.setattr(api.einfo, "queue_id", qid)
    monkeypatch.setattr(api._bot, "queue_meta", {qid: {"preset": "edited-while-running"}})
    monkeypatch.setattr(api.ops, "active_preset_info", lambda: {
        "name": "new-global-preset", "summary": "libx265", "command": "new",
    })
    own = NS(enc_id="queue-attempt", dashboard_output_codec="libx264",
             _progress_state=NS(get_processed_seconds=lambda: 1, speed_str="1x"),
             _total_duration=100, _get_active_elapsed_seconds=lambda: 1,
             _compute_eta_seconds=lambda *_: 99)
    job = NS(queue_id=qid, _id="queue-attempt", encode=own,
             _job_preset_name="original-recipe", name="fixture.mkv")
    monkeypatch.setattr(api.job_control, "active", NS(stage="encode", job=job))
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [own])
    view = api.overview()
    assert view["active_job"]["preset"] == "original-recipe"
    assert view["active_job"]["codec"] == "libx264"
    assert view["active_preset"]["name"] == "new-global-preset"

    # A manual encode may overlap the queue. Neither its preset nor fallback
    # codec should be invented from the queued task or the current settings.
    manual = NS(enc_id="manual", dashboard_output_codec=None,
                _progress_state=own._progress_state, _total_duration=100,
                _get_active_elapsed_seconds=own._get_active_elapsed_seconds,
                _compute_eta_seconds=own._compute_eta_seconds)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: [manual, own])
    view = api.overview()
    assert view["active_job"]["preset"] is None
    assert view["active_job"]["codec"] is None


def test_unknown_live_metadata_never_reads_an_unrelated_catalog(monkeypatch):
    from types import SimpleNamespace as NS

    lookup = Mock(side_effect=AssertionError("No preset lookup during live telemetry"))
    monkeypatch.setattr(api.preset_utils, "get_preset", lookup)
    encoder = NS(dashboard_output_codec=None, enc_id="running")
    current = NS(stage="encode", job=NS(_id="running", _job_preset_name="resolved"))
    assert api._encode_stage_meta(encoder, current) == ("resolved", None)
    assert api._encode_stage_meta(encoder, None) == (None, None)
    assert api._encode_stage_meta(encoder, NS(stage="encode", job=NS(_id="other"))) == (None, None)
    lookup.assert_not_called()
