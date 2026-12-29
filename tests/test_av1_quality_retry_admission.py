"""A disposable quality retry must not jeopardize a valid AV1 artifact."""
import shlex
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import quality_utils, telemetry
from bot.utils.av1_admission import optional_av1_retry_command
from bot.utils.preset_utils import BUILTIN_PRESETS
from bot.workers.auto import transcode_encode_exec as execution

MIB = 1024**2
HD = {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p",
      "bit_depth": 8, "fps": 30.0}


def memory(available, limit=1024):
    return {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
            "effective_limit_bytes": limit * MIB, "available_bytes": available * MIB}


def command(src="in.mkv", out="out.mkv"):
    return shlex.split(BUILTIN_PRESETS["av1_railway720"]["command"].format(src, out))


@pytest.mark.parametrize("available,auto,lp", [(704, False, 2), (600, True, 1),
                                               (600, False, None), (511, True, None)])
def test_retry_uses_raw_headroom_without_changing_quality(available, auto, lp):
    cmd = command()
    old = cmd.copy()
    actual, reason = optional_av1_retry_command(cmd, HD, memory(available), auto_tune=auto)
    assert cmd == old
    if lp is None:
        assert actual is None and "raw headroom" in reason
    else:
        assert reason is None
        assert actual[actual.index("-svtav1-params") + 1] == f"lp={lp}:lookahead=10"
        assert actual[actual.index("-crf") + 1] == "40"
        assert actual[actual.index("-preset") + 1] == "8"
        assert actual[actual.index("-vf") + 1] == cmd[cmd.index("-vf") + 1]


def test_unverified_small_cgroup_candidate_retains_original_and_large_host_unchanged():
    args = command()
    args[args.index("-crf") + 1] = "30"  # outside the measured path
    selected, reason = optional_av1_retry_command(args, HD, memory(800), auto_tune=True)
    assert selected is None and "unverified" in reason
    assert optional_av1_retry_command(args, HD, memory(800, 2048), auto_tune=True) == (args, None)
    x265 = ["ffmpeg", "-i", "in", "-c:v", "libx265", "out"]
    assert optional_av1_retry_command(x265, HD, None, auto_tune=True) == (x265, None)


@pytest.mark.asyncio
async def test_late_quality_candidate_deferral_does_not_retire_or_queue(monkeypatch):
    ctx = SimpleNamespace(decisions={})
    samples = [memory(740), memory(400)]
    with monkeypatch.context() as patch:
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(telemetry, "read_container_memory", lambda **kwargs: samples.pop(0))
        retry, retire = AsyncMock(), AsyncMock()
        patch.setattr(execution.tc, "schedule_retry", retry)
        patch.setattr(execution.tc, "retire_job", retire)
        first = await execution._admit_av1_quality_candidate(ctx, command(), HD)
        assert first == command()
        assert await execution._admit_av1_quality_candidate(ctx, first, HD) is None
        assert "400 MiB raw headroom" in ctx.decisions["quality_retry_skipped"]
        retry.assert_not_awaited()
        retire.assert_not_awaited()


@pytest.fixture
def neutral_artifact(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "source.mkv"
    out = tmp_path / "output.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "color=c=gray:s=96x64:r=10", "-frames:v", "2",
                    "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
                    str(source)], check=True, capture_output=True, timeout=20)
    shutil.copyfile(source, out)
    return str(source), str(out), out.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", [False, True])
async def test_quality_retry_declined_preserves_artifact_and_attempt_count(monkeypatch, neutral_artifact, prior):
    src, out, original = neutral_artifact
    info = {"quality_retry": True, "quality_attempts": 1, "retry_last_crf": 38} if prior else {}
    before = info.copy()
    sanity = AsyncMock(side_effect=AssertionError("declined candidate must not be probed"))
    with monkeypatch.context() as patch:
        patch.setattr(quality_utils, "metrics", AsyncMock(return_value={"ssim": 0.9}))
        patch.setattr(quality_utils, "sanity", sanity)
        execute = AsyncMock(return_value=False)
        await quality_utils.measure_and_retry(
            src, out, 0.2, info,
            {"auto_quality_retry": True, "quality_ssim_threshold": 0.95,
             "quality_max_retries": 3, "quality_retry_crf_step": 2},
            command(src, out), execute,
        )
        execute.assert_awaited_once()
        sanity.assert_not_awaited()
        assert info["quality_retry_skipped"] == "admission"
        for k in ("quality_retry", "quality_attempts", "retry_last_crf"):
            assert info.get(k) == before.get(k)
        with open(out, "rb") as handle:
            assert handle.read() == original


@pytest.mark.asyncio
async def test_quality_guard_reports_memory_admission_without_false_retry(monkeypatch, neutral_artifact):
    src, out, original = neutral_artifact
    info = {"ssim": 0.9}
    sanity = AsyncMock(side_effect=AssertionError("declined candidate must not be probed"))
    with monkeypatch.context() as patch:
        patch.setattr(quality_utils, "sanity", sanity)
        execute = AsyncMock(return_value=False)
        settings = {"quality_guard_enabled": True, "min_ssim_threshold": 0.95}
        result = await quality_utils.min_ssim_guard(
            src, out, 0.2, info, settings, command(src, out), execute, ram_pct=10,
        )
        assert result["reason"] == "admission" and not result["retried"]
        assert not info.get("quality_retry")
        assert info["quality_below_threshold"]
        sanity.assert_not_awaited()
        with open(out, "rb") as handle:
            assert handle.read() == original
        second = await quality_utils.min_ssim_guard(
            src, out, 0.2, info, settings, command(src, out), execute, ram_pct=10,
        )
        assert second["reason"] == "admission"
        execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_quality_retry_shutdown_declines_without_cancelling_valid_output(monkeypatch):
    ctx = SimpleNamespace(decisions={})
    bot = SimpleNamespace(shutting_down=True)
    with monkeypatch.context() as patch:
        patch.setattr(execution.tc, "_bot", bot)
        patch.setattr(telemetry, "read_container_memory", lambda **kw: pytest.fail("no probe on shutdown"))
        assert await execution._admit_av1_quality_candidate(ctx, command(), HD) is None
        assert "shutdown" in ctx.decisions["quality_retry_skipped"]
