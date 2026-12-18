import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot
from bot.utils import (
    caption_template,
    intel_settings,
    preset_utils,
    smart_ops,
    telemetry,
)
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.encoders import encode
from bot.workers.handlers import e_callbacks, manage


@pytest.mark.parametrize("enabled", [False, True])
async def test_svt_oom(enabled, monkeypatch):
    calls = []

    def encoder(*args, **kwargs):
        enc = MagicMock(is_cancelled=False)
        enc.process.returncode = -9 if len(calls) < 2 else 0
        enc.get_stderr_text.return_value = "Killed"
        enc.start = AsyncMock(side_effect=calls.append)
        enc.callback = AsyncMock()
        enc.await_completion = AsyncMock(return_value=(b"", b""))
        return enc

    monkeypatch.setattr(_bot, "oom_codec_fallback", enabled)
    cmd = "ffmpeg -i 'a b' -c:v libsvtav1 -preset 6 -svtav1-params lp=9:lookahead=44:tune=0 -map 0:a? out.mkv"
    capped = encode.build_low_memory_command(cmd)[0]
    assert "tune=0:lp=1:lookahead=8" in capped
    assert not encode.build_low_memory_command(capped)[1]
    with (
        patch.object(transcode, "encoder", side_effect=encoder),
        patch.object(transcode, "s_remove"),
    ):
        await transcode.execute_encode_with_fallback(
            cmd=encode._cmd_tokens(cmd),
            dl="a b",
            out="out.mkv",
            enc_id="1:1",
            sender=MagicMock(),
            sender_id=1,
            msg_t=None,
            op=None,
            input_duration=60,
            stime=time.time(),
        )
    assert len(calls) == 2 + enabled
    if enabled:
        assert {
            "libx265",
            "yuv420p10le",
            "pools=2:frame-threads=1:rc-lookahead=12",
            "a b",
            "0:a?",
        } <= set(calls[-1])
        assert "-svtav1-params" not in calls[-1]


async def test_prefetch(monkeypatch):
    monkeypatch.setattr(encode, "get_all_active_encoders", lambda: [1])
    with (
        patch.object(
            telemetry, "read_container_memory", side_effect=[{"pct": 80}, {"pct": 79}]
        ),
        patch.object(dl_helpers.asyncio, "sleep", AsyncMock()) as sleep,
    ):
        assert await dl_helpers._wait_prefetch_memory(lambda: True)
        sleep.assert_awaited_once_with(5)
        assert not await dl_helpers._wait_prefetch_memory(lambda: False)
    assert intel_settings.validate("prefetch_max_ram_pct", "0") == 0
    for v in (49, 96):
        with pytest.raises(ValueError):
            intel_settings.validate("prefetch_max_ram_pct", v)


def test_tokens():
    ctx = caption_template.build_caption_context(
        decisions={"category": "anime", "ssim": 0.95, "psnr": 41, "crf": 24},
        out_profile={"fps": 24},
        remuxed=True,
    )
    assert (
        caption_template.render_caption_template(
            "{category} {ssim} {psnr} {crf} {fps} {remux}", ctx
        )
        == "anime 0.95 41 24 24 Remux"
    )
    assert (
        caption_template.render_caption_template(
            "x{?category} {category}{/category}",
            caption_template.build_caption_context(),
        )
        == "x"
    )


async def test_stats(monkeypatch):
    row = {
        "preset": "test",
        "input_bytes": 10**9,
        "output_bytes": 5 * 10**8,
        "saved_pct": 50,
        "media_seconds": 30,
        "encode_seconds": 10,
    }
    records = [row, dict(row, ssim=0.96)]
    assert smart_ops.benchmarks(records) == [
        {
            "preset": "test",
            "jobs": 2,
            "speed": 3,
            "savings": 50,
            "ssim": 0.96,
            "saved_gb": 1,
        }
    ]
    monkeypatch.setattr(_bot, "encode_history", {"records": records})
    with patch.object(manage, "reply_message", AsyncMock()) as reply:
        await manage.preset_cmd(SimpleNamespace(sender_id=123456789), "stats", None)
        assert "0.960" in reply.await_args.args[1]
    assert "rc-lookahead=15" in preset_utils.get_preset("hevc720_railway")["command"]


@pytest.mark.parametrize(
    ("action", "key", "value"),
    [("c", "retry_crf", 30), ("m", "skip", "copy"), ("p", "preset", "hevc720_railway")],
)
async def test_retry(monkeypatch, action, key, value):
    item = {
        "queue_id": (1, 2),
        "job_entry": ["file", (1, None), []],
        "queue_meta": {"crf": 28},
    }
    monkeypatch.setattr(_bot, "failed_jobs", [item])
    e_callbacks.retry_buttons(item, SimpleNamespace(chat_id=123, id=4))
    data = f"rjob_{action}_{next(reversed(e_callbacks._retry_tokens))}"
    assert len(data) < 64
    assert "Owner" in await e_callbacks.retry_job(2, 123, 4, data)
    assert "stale" in await e_callbacks.retry_job(123456789, 123, 5, data)
    with patch("bot.utils.db_utils.save2db", AsyncMock()):
        assert "queued" in await e_callbacks.retry_job(123456789, 123, 4, data)
        assert "stale" in await e_callbacks.retry_job(123456789, 123, 4, data)
    assert _bot.queue_meta[(1, 2)][key] == value


def test_anomalies(monkeypatch):
    monkeypatch.setattr(_bot, "anomaly_alerts_enabled", True)
    monkeypatch.setattr(smart_ops, "_last", {})
    monkeypatch.setattr(smart_ops, "_failures", 0)
    sent = []

    def collect(coro, name):
        coro.close()
        sent.append(name)

    monkeypatch.setattr(smart_ops, "track_background_task", collect)
    for _ in range(4):
        smart_ops.check_speed(
            "0.4x", [{"media_seconds": 10, "encode_seconds": 10}] * 10
        )
        smart_ops.outcome(True)
    assert sent == ["anomaly_speed", "anomaly_failures"]


@pytest.mark.integration
def test_real_railway_encode(tmp_path):
    import json
    import shutil
    import subprocess

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    source = str(tmp_path / "source clip.mkv")
    out = str(tmp_path / "out.mkv")
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x96:duration=0.4",
            source,
        ],
        check=True,
    )
    command = preset_utils.get_preset("hevc720_railway")["command"].format(source, out)
    subprocess.run(encode._cmd_tokens(command), check=True, timeout=30)
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", out]
    )
    stream = json.loads(raw)["streams"][0]
    assert (stream["codec_name"], stream["height"], stream["pix_fmt"]) == (
        "hevc",
        96,
        "yuv420p10le",
    )
