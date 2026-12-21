"""The live card should show the codec in use, not the global preset's codec."""

import shutil
from unittest.mock import AsyncMock

import pytest

from bot.web import api
from bot.workers.encoders.encode import Encoder


async def test_overview_report_uses_running_ffmpeg_output_codec(monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg tools not installed")
    active_preset = 'ffmpeg -i "{}" -c:v libx265 "{}"'
    monkeypatch.setattr(api.ops, "active_preset_info", lambda: {
        "name": None, "command": active_preset, "summary": "libx265",
    })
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
    finally:
        await encoder.await_completion()
    assert encoder.process.returncode == 0
