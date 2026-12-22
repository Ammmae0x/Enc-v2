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


def test_stage_fallback_reuses_active_summary_and_reads_only_explicit_override(monkeypatch):
    from types import SimpleNamespace

    active = {"name": "main", "summary": "libx265 | crf=22", "command": "active"}
    lookup = Mock(return_value={"command": "override", "summary": "libsvtav1 | crf=25"})
    monkeypatch.setattr(api.preset_utils, "get_preset", lookup)
    monkeypatch.setattr(api.einfo, "queue_id", (42, 1))
    monkeypatch.setattr(api._bot, "queue_meta", {(42, 1): {}})
    encoder = SimpleNamespace(dashboard_output_codec=None)
    assert api._encode_stage_meta(encoder, active) == ("main", "libx265")
    lookup.assert_not_called()
    api._bot.queue_meta[(42, 1)] = {"preset": "custom"}
    assert api._encode_stage_meta(encoder, active) == ("custom", "libsvtav1")
    lookup.assert_called_once_with("custom")
