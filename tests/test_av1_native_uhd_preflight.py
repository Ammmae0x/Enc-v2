"""Guard the measured unsafe native UHD AV1 path without changing its codec."""
import json
import shutil
import subprocess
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


@pytest.mark.parametrize("preset", [str(n) for n in range(5, 14)])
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


def native_low_lookahead_command(lookahead=4, *extra, threads="2"):
    return ["ffmpeg", "-threads", threads, "-i", "synthetic.mkv", "-c:v", "libsvtav1",
            "-preset", "9", "-crf", "38", "-pix_fmt", "yuv420p10le",
            "-filter_threads", threads, "-g", "120", "-threads", threads,
            "-svtav1-params", f"lp=1:lookahead={lookahead}:hierarchical-levels=3",
            *extra, "out.mkv"]


HEVC10_30 = dict(SOURCE, vcodec="hevc", pix_fmt="yuv420p10le",
                  bit_depth=10, fps=30)


@pytest.mark.parametrize("lookahead", range(8))
@pytest.mark.parametrize("threads", ["1", "2"])
def test_measured_native_h3_low_lookahead_is_unsafe(lookahead, threads):
    cmd = native_low_lookahead_command(lookahead, threads=threads)
    old = cmd.copy()
    assert native_uhd_av1_block_reason(cmd, HEVC10_30, MEMORY)
    assert cmd == old
    assert native_uhd_av1_block_reason(
        cmd, HEVC10_30, dict(MEMORY, effective_limit_bytes=2 * 1024**3)
    ) is None


@pytest.mark.parametrize("cmd,profile", [
    (native_low_lookahead_command(4, "-vf", "scale=-2:720"), HEVC10_30),
    (native_low_lookahead_command(), dict(HEVC10_30, fps=24)),
    (native_low_lookahead_command(), dict(HEVC10_30, vcodec="h264")),
    (native_low_lookahead_command(4, "-r", "60"), HEVC10_30),
    (native_low_lookahead_command(4, "-crf", "40"), HEVC10_30),
    (native_low_lookahead_command(4, "-b:v", "1000k"), HEVC10_30),
    (native_low_lookahead_command(2, "-crf", "39"), HEVC10_30),
])
def test_low_lookahead_guard_does_not_guess_unmeasured_paths(cmd, profile):
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY) is None


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                    reason="FFmpeg required")
def test_real_neutral_native_10bit_source_low_lookahead_preflight(tmp_path):
    src = tmp_path / "neutral.mkv"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "color=c=gray:s=3840x2160:r=30", "-frames:v", "2",
        "-c:v", "libx265", "-preset", "ultrafast", "-threads", "1",
        "-x265-params", "pools=1:frame-threads=1:rc-lookahead=4",
        "-pix_fmt", "yuv420p10le", str(src),
    ], check=True, capture_output=True, timeout=25)
    stream = json.loads(subprocess.run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_streams", "-of", "json", str(src),
    ], check=True, capture_output=True, text=True, timeout=10).stdout)["streams"][0]
    num, den = map(int, stream["r_frame_rate"].split("/"))
    profile = {"width": stream["width"], "height": stream["height"],
               "vcodec": stream["codec_name"], "pix_fmt": stream["pix_fmt"],
               "fps": num / den}
    cmd = native_low_lookahead_command(0, threads="1")
    cmd[cmd.index("-i") + 1] = str(src)
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY)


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
    (command(preset="4"), SOURCE, MEMORY),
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


@pytest.mark.parametrize("profile,expr", [
    (SOURCE, "scale=-2:2160"),
    (SOURCE, "scale=3840:2160:flags=lanczos,hqdn3d=1.2:1.2:4:4"),
    ({"width": 2160, "height": 3840}, "scale=-2:3840"),
])
def test_explicit_native_scale_is_not_mistaken_for_downscale(profile, expr):
    cmd = command("-vf", expr, preset="8")
    old = cmd.copy()
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY)
    assert cmd == old


@pytest.mark.parametrize("expr", [
    "scale=-2:1080,hqdn3d=1.2:1.2:4:4",
    "scale=-2:720:flags=lanczos",
    "crop=1280:720,scale=3840:2160",
    "scale=1920:1080,scale=3840:2160",
])
def test_downscaled_or_ambiguous_filter_still_not_blocked(expr):
    assert native_uhd_av1_block_reason(command("-vf", expr, preset="8"), SOURCE, MEMORY) is None


@pytest.mark.asyncio
async def test_native_ladder_rung_is_stopped_before_encoder_allocation(monkeypatch):
    from bot.workers.auto.transcode_ladder import apply_ladder_height_to_cmd

    ctx = SimpleNamespace(decisions={}, msg_t=None, msg_p=None, op=None,
                          queue_id="q", name="neutral", job_val=[], _id="j")
    base = command("-vf", "scale=-2:720,hqdn3d=1.2:1.2:4:4", preset="8")
    rung = apply_ladder_height_to_cmd(base, 2160, old_out="out.mkv", new_out="ladder.mkv")
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: MEMORY)
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=False))
        failure, retire, launch = AsyncMock(), AsyncMock(), AsyncMock()
        quiet = Mock()
        patch.setattr(execution.tc, "record_failure", failure)
        patch.setattr(execution.tc, "retire_job", retire)
        patch.setattr(execution.tc, "_record_quiet_job_outcome", quiet)
        patch.setattr(execution.tc, "execute_encode_with_fallback", launch)
        result = await execution._encode_ladder_rung(ctx, rung, "ladder.mkv", 2160, SOURCE)
        assert result == "preflight_stopped"
        launch.assert_not_awaited()
        failure.assert_awaited_once()
        retire.assert_awaited_once()
        quiet.assert_called_once_with(ok=False)


@pytest.mark.asyncio
async def test_1080_av1_ladder_rebudgets_previous_720p_boost(monkeypatch):
    import shlex
    from bot.utils.preset_utils import BUILTIN_PRESETS
    from bot.workers.auto.transcode_ladder import apply_ladder_height_to_cmd
    from bot.workers.encoders.encode_cmd import apply_cgroup_tune

    profile = {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p", "bit_depth": 8, "fps": 30}
    mem = dict(MEMORY, available_bytes=800 * 1024**2, pct=20,
               stat={"anon": 100 * 1024**2, "file": 20 * 1024**2},
               psi={"some": {"avg10": 0}, "full": {"avg10": 0}})
    base = shlex.split(BUILTIN_PRESETS["av1_railway720"]["command"].format("in.mkv", "out.mkv"))
    rung = apply_ladder_height_to_cmd(base, 1080, old_out="out.mkv", new_out="ladder.mkv")
    ctx = SimpleNamespace(decisions={}, dl="in.mkv", _id="j", sender=None, sender_id=1, msg_t=None,
                          op=None, input_duration=30)
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: mem)
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(execution.tc, "apply_cgroup_tune", lambda cmd, **kwargs: apply_cgroup_tune(
            cmd, **kwargs, cgroup_vcpus=2, memory=mem))
        launched = AsyncMock(return_value=(SimpleNamespace(is_cancelled=True),))
        patch.setattr(execution.tc, "execute_encode_with_fallback", launched)
        assert await execution._encode_ladder_rung(ctx, rung, "ladder.mkv", 1080, profile) == "cancelled"
        actual = launched.call_args.kwargs["cmd"]
        assert "lp=1:lookahead=8" in actual
        assert actual[actual.index("-preset") + 1] == "8"
        assert actual[actual.index("-crf") + 1] == "40"
        assert actual[actual.index("-vf") + 1] == rung[rung.index("-vf") + 1]
        assert ctx.decisions["ram_lp"] == 1


@pytest.mark.asyncio
async def test_ladder_preflight_stopped_is_not_converted_into_generic_failure(tmp_path):
    from bot.workers.auto.transcode_ladder import run_ladder_job

    # This unit tests only status propagation, not media or ffprobe.
    source = tmp_path / "source.mkv"
    base_out = str(tmp_path / "out.mkv")
    encode = AsyncMock(return_value="preflight_stopped")
    deliver = AsyncMock()
    checkpoint = Mock()
    result = await run_ladder_job(
        dl_path=str(source), requested_rungs=[2160, 720], src_height=2160,
        base_cmd=command("-vf", "scale=-2:720"), base_out=base_out,
        base_caption=None, encode_fn=encode, deliver_fn=deliver,
        checkpoint_fn=checkpoint, completed_rungs=[720],
    )
    assert result["status"] == "preflight_stopped"
    assert result["completed_rungs"] == [720]
    assert result["all_done"] is False
    encode.assert_awaited_once()
    deliver.assert_not_awaited()
    checkpoint.assert_not_called()


def test_native_landscape_p10_is_included_after_measured_svt_clamp_to_p9():
    reason = native_uhd_av1_block_reason(
        command("-svtav1-params", "lp=1:lookahead=8:hierarchical-levels=3", preset="10"),
        SOURCE, MEMORY,
    )
    assert reason and "preset 10" in reason


@pytest.mark.parametrize("mapping", ["0:V:0?", "0:V?", "0:v:0?"])
def test_optional_video_map_does_not_bypass_proven_native_uhd_guard(mapping):
    assert native_uhd_av1_block_reason(command("-map", mapping, preset="9"), SOURCE, MEMORY)


@pytest.mark.parametrize(("flag", "profile", "size"), [
    ("-s", SOURCE, "3840x2160"),
    ("-s:v", SOURCE, "3840x2160"),
    ("-s:v:0", SOURCE, "3840x2160"),
    ("-s:v:0", {"width": 2160, "height": 3840}, "2160x3840"),
])
def test_explicit_native_output_size_is_guarded(flag, profile, size):
    cmd = command(flag, size, preset="9")
    old = cmd.copy()
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY)
    assert cmd == old


@pytest.mark.parametrize("extra", [
    ["-vf", "scale=-2:2160:flags=lanczos"],
    ["-s:v", "3840x2160"],
])
def test_proven_1080_h264_to_4k_svt_upscale_is_guarded(extra):
    profile = {"width": 1920, "height": 1080, "vcodec": "h264",
               "pix_fmt": "yuv420p", "bit_depth": 8}
    cmd = command(*extra, preset="9")
    old = cmd.copy()
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY)
    assert cmd == old


def test_unknown_or_downscaled_explicit_output_size_remains_untouched():
    for extra in (["-s", "1280x720"], ["-s", "3840x2160", "-s:v", "1280x720"],
                  ["-s:v:1", "3840x2160"], ["-s", "uhd2160"],
                  ["-vf", "crop=1280:720", "-s", "3840x2160"]):
        assert native_uhd_av1_block_reason(command(*extra, preset="9"), SOURCE, MEMORY) is None


def test_known_hevc10_implicit_pix_fmt_is_guarded_only_for_native_output():
    profile = dict(SOURCE, vcodec="hevc", pix_fmt="yuv420p10le", bit_depth=10)
    cmd = command(preset="9")
    idx = cmd.index("-pix_fmt")
    del cmd[idx:idx + 2]
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY)
    assert native_uhd_av1_block_reason(cmd, dict(profile, pix_fmt="yuv420p", bit_depth=8), MEMORY) is None
    cmd[-1:-1] = ["-vf", "format=yuv420p"]
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY) is None



@pytest.mark.parametrize("preset", ["8", "9"])
def test_measured_long_native_8bit_encode_is_guarded_without_rewriting(preset):
    profile = dict(SOURCE, vcodec="hevc", pix_fmt="yuv420p", bit_depth=8, fps=30)
    cmd = command("-svtav1-params", "lp=1:lookahead=8:hierarchical-levels=3",
                  pix="yuv420p", preset=preset)
    before = cmd.copy()
    assert "8-bit" in native_uhd_av1_block_reason(cmd, profile, MEMORY)
    assert cmd == before
    for meta in (dict(profile, fps=60), dict(profile, vcodec="h264"), dict(profile, fps=None)):
        assert native_uhd_av1_block_reason(cmd, meta, MEMORY) is None
    assert native_uhd_av1_block_reason(command("-s", "1280x720", pix="yuv420p", preset=preset),
                                       profile, MEMORY) is None
    assert native_uhd_av1_block_reason(command(pix="yuv420p", preset="7"),
                                       profile, MEMORY) is None



def test_native_guard_does_not_guess_multiple_output_option_groups():
    cmd = command("-s", "3840x2160", preset="9")
    assert native_uhd_av1_block_reason(cmd + ["-y"], SOURCE, MEMORY)
    assert native_uhd_av1_block_reason(cmd + ["-s", "1280x720", "second.mkv"], SOURCE, MEMORY) is None



def test_measured_8bit_portrait_is_unsafe_on_decimal_railway_gb_only():
    profile = {"width": 2160, "height": 3840, "vcodec": "h264",
               "pix_fmt": "yuv420p", "bit_depth": 8, "fps": 30}
    cmd = command(pix="yuv420p", preset="9")
    assert native_uhd_av1_block_reason(cmd, profile, dict(MEMORY, effective_limit_bytes=1_000_000_000))
    assert native_uhd_av1_block_reason(cmd, profile, MEMORY) is None
