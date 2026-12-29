"""Guard the measured unsafe native UHD AV1 path without changing its codec."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils.av1_admission import native_uhd_av1_block_reason
from bot.utils import telemetry
from bot.workers.auto import transcode_encode_exec as execution


SOURCE = {"width": 3840, "height": 2160}
MEMORY = {"source": "cgroup_v2", "explicit_limit": True,
          "effective_limit_bytes": 1024**3}


def command(*extra, preset="6", pix="yuv420p10le", codec="libsvtav1"):
    return ["ffmpeg", "-i", "synthetic.mkv", "-c:v", codec, "-preset", preset,
            "-pix_fmt", pix, *extra, "out.mkv"]


@pytest.mark.parametrize("preset", ["6", "8"])
@pytest.mark.parametrize("profile", [SOURCE, {"width": 2160, "height": 3840}])
@pytest.mark.parametrize("extra", [
    [], ["-svtav1-params", "lp=1:lookahead=8"],
    ["-svtav1-params", "lp=1:lookahead=8:hierarchical-levels=3"],
    ["-vf", "hqdn3d=1.2:1.2:4:4,setsar=1"],
])
def test_native_uhd_10bit_svt_blocked_without_rewrite(preset, extra, profile):
    cmd = command(*extra, preset=preset)
    old = cmd.copy()
    reason = native_uhd_av1_block_reason(cmd, profile, MEMORY)
    assert reason and "720p AV1" in reason
    assert cmd == old


@pytest.mark.parametrize("cmd,profile,mem", [
    (command(), {"width": 1920, "height": 1080}, MEMORY),
    (command(), {"width": 1080, "height": 1920}, MEMORY),
    (command(), {"width": 3840, "height": 1600}, MEMORY),
    (command(), {"width": 1600, "height": 3840}, MEMORY),
    (command("-vf", "scale=-2:720"), {"width": 2160, "height": 3840}, MEMORY),
    (command(), {"width": None, "height": 2160}, MEMORY),
    (command(), SOURCE, dict(MEMORY, effective_limit_bytes=2 * 1024**3)),
    (command(), SOURCE, dict(MEMORY, explicit_limit=False)),
    (command(), SOURCE, dict(MEMORY, source="host")),
    (command(codec="libx265"), SOURCE, MEMORY),
    (command(pix="yuv420p"), SOURCE, MEMORY),
    (command(preset="10"), SOURCE, MEMORY),
    (command("-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"), SOURCE, MEMORY),
    (command("-vf", "crop=1280:720"), SOURCE, MEMORY),
    (command("-s:v", "1280x720"), SOURCE, MEMORY),
    (command("-filter:v:0=scale=1280:720"), SOURCE, MEMORY),
    (command("-filter_complex", "[0:v]scale=1280:720[v]"), SOURCE, MEMORY),
    (command("-svtav1-params", "lp=1:lookahead=8:hierarchical-levels=2"), SOURCE, MEMORY),
    (command("-svtav1-params", "lp=1:lookahead=0"), SOURCE, MEMORY),
    (command("-svtav1-params", "lp=1:lookahead=8:pred-struct=1"), SOURCE, MEMORY),
    (command("-c", "copy"), SOURCE, MEMORY),
    (command("-map", "0:V:1"), SOURCE, MEMORY),
    (command("-map", "0:V:0", "-map", "-0:V:0"), SOURCE, MEMORY),
])
def test_downscale_and_unmeasured_configurations_not_blocked(cmd, profile, mem):
    assert native_uhd_av1_block_reason(cmd, profile, mem) is None


@pytest.mark.asyncio
async def test_guard_records_configuration_failure_before_retirement(monkeypatch):
    ctx = SimpleNamespace(decisions={}, msg_t=None, msg_p=None, op=None,
                          queue_id="q", name="neutral", job_val=[], _id="j")
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: MEMORY)
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False))
        failure = AsyncMock()
        retire = AsyncMock()
        quiet = Mock()
        patch.setattr(execution.tc, "record_failure", failure)
        patch.setattr(execution.tc, "retire_job", retire)
        patch.setattr(execution.tc, "_record_quiet_job_outcome", quiet)
        assert await execution._reject_unsafe_native_av1(ctx, command(), SOURCE)
        failure.assert_awaited_once()
        assert failure.call_args.kwargs["err_type"] == "ENCODER_ERROR"
        retire.assert_awaited_once_with(ctx)
        quiet.assert_called_once_with(ok=False)
        assert "av1_ram_preflight" in ctx.decisions


@pytest.mark.asyncio
async def test_persistence_failure_does_not_retire_or_run_encoder(monkeypatch):
    ctx = SimpleNamespace(decisions={}, msg_t=None, msg_p=None, op=None,
                          queue_id="q", name="neutral", job_val=[], _id="j")
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: MEMORY)
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False))
        patch.setattr(execution.tc, "record_failure", AsyncMock(side_effect=RuntimeError("persistence failed")))
        retire = AsyncMock()
        patch.setattr(execution.tc, "retire_job", retire)
        with pytest.raises(RuntimeError, match="persistence failed"):
            await execution._reject_unsafe_native_av1(ctx, command(), SOURCE)
        retire.assert_not_awaited()


@pytest.mark.asyncio
async def test_scaled_av1_guard_does_not_record_or_retire(monkeypatch):
    ctx = SimpleNamespace(decisions={})
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: MEMORY)
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False))
        failure, retire = AsyncMock(), AsyncMock()
        patch.setattr(execution.tc, "record_failure", failure)
        patch.setattr(execution.tc, "retire_job", retire)
        assert not await execution._reject_unsafe_native_av1(
            ctx, command("-vf", "scale=-2:720"), SOURCE)
        failure.assert_not_awaited()
        retire.assert_not_awaited()
