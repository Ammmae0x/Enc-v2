"""The periodic encoder guard must cover a separately mounted output volume."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.config import _bot
from bot.utils import os_utils
from bot.workers.encoders.encode import Encoder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("root_free", "output_free", "expected", "paths"),
    [(30.0, 0.2, True, [".", "encode"]), (30.0, 30.0, False, [".", "encode"]),
     (0.2, 30.0, True, ["."])],
)
async def test_encoder_disk_guard_checks_output_volume(
    tmp_path, monkeypatch, root_free, output_free, expected, paths,
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "encode").mkdir()
    monkeypatch.setattr(_bot, "disk_min_free_gb", 2.0, raising=False)
    enc = Encoder("mounted-output")
    enc._output_file = "encode/output.mkv"  # FFmpeg may not have created it yet.
    enc._last_disk_check_mono = enc._last_disk_alert_mono = 0.0
    enc.pause = MagicMock(return_value=True)
    enc.refresh_progress_card = AsyncMock()
    calls = []

    def disk_status(*, path=".", min_free_gb):
        calls.append(path)
        free = output_free if path == "encode" else root_free
        return {"ok": free >= min_free_gb, "free_gb": free}

    monkeypatch.setattr(os_utils, "get_disk_guard_status", disk_status)
    monkeypatch.setattr("bot.workers.encoders.encode.tg_gate.execute", AsyncMock())
    monkeypatch.setattr("bot.utils.webhook_utils.emit", MagicMock())
    assert await enc._check_disk_space_once(now_mono=100.0) is expected
    assert calls == paths
    assert enc.pause.call_count == int(expected)
