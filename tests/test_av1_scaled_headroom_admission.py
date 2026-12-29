"""Refresh measured AV1 headroom before launch without altering quality or losing jobs."""
from contextlib import asynccontextmanager
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import telemetry
from bot.utils.av1_admission import (
    lower_measured_av1_parallelism,
    measured_scaled_av1_floor,
    small_cgroup_av1_headroom,
)
from bot.utils.preset_utils import BUILTIN_PRESETS
from bot.workers.auto import transcode_encode_exec as execution
from bot.workers.downloaders import dl_helpers


MIB = 1024**2
HD = {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p",
      "bit_depth": 8, "fps": 30.0}
UHD = dict(HD, width=3840, height=2160, vcodec="hevc")
PORTRAIT_UHD = dict(HD, width=2160, height=3840)


def command(lp=2, crf=40):
    cmd = shlex.split(BUILTIN_PRESETS["av1_railway720"]["command"].format("in.mkv", "out.mkv"))
    cmd[cmd.index("-crf") + 1] = str(crf)
    cmd[cmd.index("-svtav1-params") + 1] = f"lp={lp}:lookahead=10"
    return cmd


def memory(available):
    return {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
            "effective_limit_bytes": 1024**3, "available_bytes": available * MIB}


def context():
    return SimpleNamespace(queue_id="q", _id="j", name="neutral", is_batch=False,
                           job_val=[], decisions={}, msg_t=None, msg_p=None, op=None,
                           keep_cached_download=False, keep_journal_ckpt=False, keep_job_map=False)


@pytest.mark.parametrize("profile,lp,minimum", [(HD, 1, 512), (HD, 2, 704),
                                                (UHD, 1, 640), (UHD, 2, 768),
                                                (PORTRAIT_UHD, 1, 400), (PORTRAIT_UHD, 2, 512)])
@pytest.mark.parametrize("crf", [38, 39, 40])
def test_measured_scaled_floor_and_late_lp_only(profile, lp, minimum, crf):
    cmd = command(lp, crf)
    old = cmd.copy()
    assert measured_scaled_av1_floor(cmd, profile) == minimum * MIB
    lowered = lower_measured_av1_parallelism(cmd, profile)
    if lp == 2:
        expected = cmd.copy()
        expected[expected.index("-svtav1-params") + 1] = "lp=1:lookahead=10"
        assert lowered == expected
    else:
        assert lowered is None
    assert cmd == old


@pytest.mark.parametrize("profile", [dict(HD, fps=60), dict(HD, vcodec="av1"),
                                     dict(HD, pix_fmt="yuv420p10le", bit_depth=10),
                                     dict(HD, width=1080, height=1920), dict(HD, fps=None),
                                     dict(PORTRAIT_UHD, vcodec="hevc")])
def test_unmeasured_source_is_not_admitted_by_guesswork(profile):
    assert measured_scaled_av1_floor(command(), profile) is None


@pytest.mark.parametrize("flag,value", [
    ("-crf", "33"), ("-crf", "43"), ("-preset", "7"), ("-pix_fmt", "yuv420p"),
    ("-vf", "scale=-2:720"), ("-svtav1-params", "lp=3:lookahead=10"),
    ("-svtav1-params", "lp=2:lookahead=10:tune=0"),
    ("-threads:v", "8"), ("-threads", "4"),
])
def test_unmeasured_command_does_not_acquire_new_gate(flag, value):
    cmd = command()
    cmd[cmd.index(flag) + 1] = value
    assert measured_scaled_av1_floor(cmd, HD) is None


def test_measured_hq_hierarchy_keeps_existing_conservative_floors():
    cmd = command(2, 38)
    cmd[cmd.index("-svtav1-params") + 1] = "lp=2:lookahead=10:hierarchical-levels=4"
    assert measured_scaled_av1_floor(cmd, HD) == 704 * MIB
    lowered = lower_measured_av1_parallelism(cmd, HD)
    assert lowered[lowered.index("-svtav1-params") + 1] == "lp=1:lookahead=10:hierarchical-levels=4"
    assert measured_scaled_av1_floor(lowered, HD) == 512 * MIB


@pytest.mark.parametrize("profile,options,crf", [
    (dict(HD, fps=24), "lp=2:lookahead=10:hierarchical-levels=4", 38),
    (UHD, "lp=2:lookahead=10:hierarchical-levels=4", 38),
    (HD, "lp=2:lookahead=10:hierarchical-levels=3", 38),
    (HD, "lp=2:lookahead=10:hierarchical-levels=4", 40),
    (HD, "lp=2:lookahead=10:lp=1", 38),
])
def test_hq_hierarchy_does_not_generalize_to_unmeasured_recipes(profile, options, crf):
    cmd = command(2, crf)
    cmd[cmd.index("-svtav1-params") + 1] = options
    assert measured_scaled_av1_floor(cmd, profile) is None


@pytest.mark.parametrize("mem", [None, {}, dict(memory(700), explicit_limit=False),
                                 dict(memory(700), stat_complete=False),
                                 dict(memory(700), source="host"),
                                 dict(memory(700), effective_limit_bytes=2 * 1024**3)])
def test_unverified_headroom_returns_unknown(mem):
    assert small_cgroup_av1_headroom(mem) is None


@pytest.mark.asyncio
async def test_late_lp_reduction_uses_raw_then_effective_headroom(monkeypatch):
    ctx = context()
    samples = [memory(600), memory(550)]
    modes = []
    def sample(**kwargs):
        modes.append(kwargs["require_explicit_limit"])
        return samples.pop(0)
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", sample)
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        hold = Mock(side_effect=AssertionError("Unnecessary prefetch hold"))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        raw = command()
        async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
            assert admitted == lower_measured_av1_parallelism(raw, HD)
        assert modes == [True, False]
        assert ctx.decisions["ram_lp"] == 1
        assert ctx.decisions["ram_minimum_bytes"] == 512 * MIB
        hold.assert_not_called()


@pytest.mark.asyncio
async def test_drain_optional_prefetch_then_hold_through_actual_launch(monkeypatch):
    ctx = context()
    samples = [memory(400), memory(520)]
    held = []
    @asynccontextmanager
    async def hold(qid):
        held.append(qid)
        try:
            yield
        finally:
            held.pop()
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: samples.pop(0))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        retry = AsyncMock()
        patch.setattr(execution.tc, "schedule_retry", retry)
        raw = command(1)
        async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
            assert admitted == raw and held == ["q"]
        assert held == []
        retry.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("drain_fails", [True, False])
async def test_insufficient_ram_defers_durably_and_keeps_source(monkeypatch, drain_fails):
    ctx = context()
    released = []
    @asynccontextmanager
    async def hold(qid):
        if drain_fails:
            raise RuntimeError("foreground ownership")
        try:
            yield
        finally:
            released.append(qid)
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(420))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        retry = AsyncMock(return_value=True)
        patch.setattr(execution.tc, "schedule_retry", retry)
        failure, retire = AsyncMock(), AsyncMock()
        patch.setattr(execution.tc, "record_failure", failure)
        patch.setattr(execution.tc, "retire_job", retire)
        async with execution._admit_measured_av1(ctx, command(), HD) as admitted:
            assert admitted is None
        retry.assert_awaited_once()
        assert retry.call_args.args[0] == "q"
        assert ctx.keep_cached_download and ctx.keep_journal_ckpt and ctx.keep_job_map
        failure.assert_not_awaited()
        retire.assert_not_awaited()
        if not drain_fails:
            assert released == ["q"]


@pytest.mark.asyncio
async def test_disabled_auto_tuning_preserves_explicit_lp_and_uses_durable_retry(monkeypatch):
    ctx = context()
    @asynccontextmanager
    async def hold(qid):
        yield
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(650))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=False))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        retry = AsyncMock(return_value=True)
        patch.setattr(execution.tc, "schedule_retry", retry)
        raw = command()
        async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
            assert admitted is None
        retry.assert_awaited_once()
        assert not ctx.decisions.get("ram_lp")
        assert "lp=2:lookahead=10" in raw


@pytest.mark.asyncio
async def test_retry_exhaustion_records_config_failure_before_retirement(monkeypatch):
    ctx = context()
    @asynccontextmanager
    async def hold(qid):
        yield
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(400))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        patch.setattr(execution.tc, "schedule_retry", AsyncMock(return_value=False))
        patch.setattr(execution.tc, "get_queue", lambda: {"q": []})
        failure, retire, outcome = AsyncMock(), AsyncMock(), Mock()
        patch.setattr(execution.tc, "record_failure", failure)
        patch.setattr(execution.tc, "retire_job", retire)
        patch.setattr(execution.tc, "_record_quiet_job_outcome", outcome)
        async with execution._admit_measured_av1(ctx, command(1), HD) as admitted:
            assert admitted is None
        failure.assert_awaited_once()
        assert failure.call_args.kwargs["err_type"] == "ENCODER_ERROR"
        retire.assert_awaited_once_with(ctx)


@pytest.mark.asyncio
async def test_failed_retry_write_never_starts_encoder(monkeypatch):
    ctx = context()
    @asynccontextmanager
    async def hold(qid):
        yield
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(400))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        patch.setattr(execution.tc, "schedule_retry", AsyncMock(side_effect=RuntimeError("write failed")))
        retire = AsyncMock()
        patch.setattr(execution.tc, "retire_job", retire)
        with pytest.raises(RuntimeError, match="write failed"):
            async with execution._admit_measured_av1(ctx, command(1), HD):
                pytest.fail("unsafe encoder admitted")
        retire.assert_not_awaited()


@pytest.mark.asyncio
async def test_high_headroom_leaves_exact_command_unmodified(monkeypatch):
    ctx = context()
    modes = []
    def sample(**kw):
        modes.append(kw["require_explicit_limit"])
        return memory(800)
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", sample)
        raw = command()
        async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
            assert admitted is raw
        assert modes == [True] and ctx.decisions == {}


@pytest.mark.asyncio
async def test_known_av1_does_not_start_during_shutdown(monkeypatch):
    ctx = context()
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(800))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=True))
        retry = AsyncMock()
        patch.setattr(execution.tc, "schedule_retry", retry)
        async with execution._admit_measured_av1(ctx, command(), HD) as admitted:
            assert admitted is None
        retry.assert_not_awaited()
        assert ctx.keep_cached_download and ctx.keep_journal_ckpt and ctx.keep_job_map


@pytest.mark.asyncio
async def test_removed_job_never_becomes_failed_record_after_unscheduled_retry(monkeypatch):
    ctx = context()
    @asynccontextmanager
    async def hold(qid):
        yield
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(400))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        patch.setattr(execution.tc, "schedule_retry", AsyncMock(return_value=False))
        patch.setattr(execution.tc, "get_queue", lambda: {})
        patch.setattr(execution.tc, "get_bqueue", lambda: {})
        failure, retire = AsyncMock(), AsyncMock()
        patch.setattr(execution.tc, "record_failure", failure)
        patch.setattr(execution.tc, "retire_job", retire)
        async with execution._admit_measured_av1(ctx, command(1), HD) as admitted:
            assert admitted is None
        failure.assert_not_awaited()
        retire.assert_not_awaited()


@pytest.mark.asyncio
async def test_initial_unknown_headroom_retains_existing_behavior(monkeypatch):
    ctx = context()
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: {"source": "host"})
        raw = command()
        async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
            assert admitted is raw
        assert ctx.decisions == {}


def test_cgroup_file_cache_is_not_credited_to_optional_lp2(monkeypatch, tmp_path):
    # Synthetic cgroup files exercise the real memory reader, not a guessed
    # relationship between raw and inactive-file-adjusted headroom.
    monkeypatch.setattr(telemetry.psutil, "virtual_memory", lambda: SimpleNamespace(
        total=8 * 1024 * MIB, used=4 * 1024 * MIB, available=4 * 1024 * MIB, percent=50.0,
    ))
    v2, v1 = tmp_path / "v2", tmp_path / "v1"
    v2.mkdir()
    v1.mkdir()
    (v2 / "memory.current").write_text(str(600 * MIB))
    (v2 / "memory.max").write_text(str(1024 * MIB))
    (v2 / "memory.stat").write_text(
        f"inactive_file {250 * MIB}\nanon {300 * MIB}\nfile {300 * MIB}\nshmem 0\n"
    )
    kw = {"cgroup_v1_dir": str(v1), "cgroup_v2_dir": str(v2)}
    raw = telemetry.read_container_memory(**kw, require_explicit_limit=True)
    adjusted = telemetry.read_container_memory(**kw)
    assert small_cgroup_av1_headroom(raw) == 424 * MIB
    assert small_cgroup_av1_headroom(adjusted) == 674 * MIB
    assert small_cgroup_av1_headroom(raw) < measured_scaled_av1_floor(command(), HD)
    assert small_cgroup_av1_headroom(adjusted) >= measured_scaled_av1_floor(command(1), HD)


@pytest.mark.parametrize("crf", [34, 35, 36, 37, 41, 42])
def test_landscape_content_adjusted_crf_retains_measured_ram_gate(crf):
    cmd = command(2, crf)
    assert measured_scaled_av1_floor(cmd, HD) == 704 * MIB
    assert lower_measured_av1_parallelism(cmd, HD)[cmd.index("-crf") + 1] == str(crf)


@pytest.mark.parametrize("crf", [36, 42])
def test_unmeasured_portrait_crf_not_inferred(crf):
    assert measured_scaled_av1_floor(command(1, crf), PORTRAIT_UHD) is None


@pytest.mark.parametrize("crf", [36, 38, 41])
@pytest.mark.parametrize("lp,floor", [(1, 512), (2, 640)])
def test_p9_has_a_measured_1080p_admission_range(crf, lp, floor):
    cmd = command(lp, crf)
    cmd[cmd.index("-preset") + 1] = "9"
    assert measured_scaled_av1_floor(cmd, HD) == floor * MIB
    if lp == 2:
        lowered = lower_measured_av1_parallelism(cmd, HD)
        assert lowered is not None
        assert measured_scaled_av1_floor(lowered, HD) == 512 * MIB
        assert lowered[lowered.index("-crf") + 1] == str(crf)
        assert lowered[lowered.index("-preset") + 1] == "9"
    else:
        assert lower_measured_av1_parallelism(cmd, HD) is None


@pytest.mark.parametrize("profile", [dict(UHD, vcodec="h264"), dict(PORTRAIT_UHD, vcodec="hevc"),
                                     dict(HD, fps=60), dict(HD, vcodec="hevc"),
                                     dict(HD, bit_depth=10)])
def test_p9_lower_floor_is_not_inferred_for_unmeasured_sources(profile):
    cmd = command(2, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    assert measured_scaled_av1_floor(cmd, profile) is None


@pytest.mark.asyncio
async def test_p9_late_lp_reduction_preserves_crf_and_preset(monkeypatch):
    ctx = context()
    samples = [memory(639), memory(520)]
    cmd = command(2, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: samples.pop(0))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        async with execution._admit_measured_av1(ctx, cmd, HD) as admitted:
            assert admitted == lower_measured_av1_parallelism(cmd, HD)
        assert ctx.decisions["ram_minimum_bytes"] == 512 * MIB
        assert ctx.decisions["ram_lp"] == 1


UHD10 = dict(UHD, pix_fmt="yuv420p10le", bit_depth=10)


@pytest.mark.parametrize("profile,preset,crf,floors", [
    (UHD, "9", 38, (640, 768)),
    (PORTRAIT_UHD, "9", 38, (400, 512)),
    (UHD10, "8", 40, (768, 896)),
    (UHD10, "9", 38, (768, 896)),
])
@pytest.mark.parametrize("lp", [1, 2])
def test_measured_uhd_p9_and_ten_bit_have_conservative_admission(profile, preset, crf, floors, lp):
    cmd = command(lp, crf)
    cmd[cmd.index("-preset") + 1] = preset
    old = cmd.copy()
    assert measured_scaled_av1_floor(cmd, profile) == floors[lp - 1] * MIB
    assert cmd == old
    if lp == 2:
        reduced = lower_measured_av1_parallelism(cmd, profile)
        assert measured_scaled_av1_floor(reduced, profile) == floors[0] * MIB
        assert reduced[reduced.index("-preset") + 1] == preset
        assert reduced[reduced.index("-crf") + 1] == str(crf)


@pytest.mark.asyncio
async def test_uhd_ten_bit_does_not_launch_below_conservative_lp1_floor(monkeypatch):
    ctx = context()
    cmd = command(1, 40)
    samples = [memory(700), memory(730)]
    @asynccontextmanager
    async def hold(qid):
        yield
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: samples.pop(0))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        retry = AsyncMock(return_value=True)
        patch.setattr(execution.tc, "schedule_retry", retry)
        async with execution._admit_measured_av1(ctx, cmd, UHD10) as admitted:
            assert admitted is None
        retry.assert_awaited_once()
        assert ctx.keep_cached_download and ctx.keep_journal_ckpt and ctx.keep_job_map


@pytest.mark.parametrize("maps,tracks,expected", [
    (["0:V:0?"], 1, 704),
    (["0:V"], 1, 704),
    (["0:V"], 2, None),
    (["0:V:0", "0:V:0"], 1, None),
    (["0:V:0", "0:V:0?"], 1, None),
    (["0:V:0", "0:V:1"], 2, None),
    (["0"], 2, None),
    ([], 2, None),
])
def test_scaled_floor_requires_a_single_selected_video(maps, tracks, expected):
    cmd = command()
    idx = cmd.index("-map")
    cmd[idx:idx+2] = [x for m in maps for x in ("-map", m)]
    if not maps:
        # FFmpeg uses default selection only when all maps are absent.
        while "-map" in cmd:
            i = cmd.index("-map")
            del cmd[i:i+2]
    profile = dict(HD, video_streams=[{"index": i} for i in range(tracks)])
    assert measured_scaled_av1_floor(cmd, profile) == (expected * MIB if expected else None)


def test_lowercase_video_map_cannot_use_visible_stream_geometry_for_cover_art():
    cmd = command()
    cmd[cmd.index("-map") + 1] = "0:v:0"
    profile = dict(HD, video_streams=[{"index": 1}], streams=[
        {"index": 0, "codec_type": "video", "disposition": {"attached_pic": 1}},
        {"index": 1, "codec_type": "video", "disposition": {"attached_pic": 0}},
    ])
    assert measured_scaled_av1_floor(cmd, profile) is None
    cmd[cmd.index("-map") + 1] = "0:V:0?"
    assert measured_scaled_av1_floor(cmd, profile) == 704 * MIB


@pytest.mark.parametrize("extra", [
    ["-r", "60"],
    ["-r:v:0", "60"],
    ["-fps_mode", "cfr"],
    ["-vsync", "cfr"],
    ["-g", "240"],
    ["-g", "120", "-g:v", "60"],
    ["-keyint_min", "240"],
    ["-threads:v:0", "8"],
    ["-b:v", "1000k"],
    ["-maxrate:v", "1000k", "-bufsize:v", "2000k"],
])
def test_measured_p9_floor_does_not_admit_unmeasured_output_options(extra):
    cmd = command(2, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    cmd[cmd.index("out.mkv"):cmd.index("out.mkv")] = extra
    before = cmd.copy()
    assert measured_scaled_av1_floor(cmd, HD) is None
    assert lower_measured_av1_parallelism(cmd, HD) is None
    assert cmd == before


@pytest.mark.parametrize(("fps", "gop"), [(30, "120"), (24, "96"), (24, "120")])
def test_measured_p9_floor_retains_known_four_second_or_test_gop(fps, gop):
    cmd = command(2, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    cmd[cmd.index("out.mkv"):cmd.index("out.mkv")] = ["-g", gop]
    assert measured_scaled_av1_floor(cmd, dict(HD, fps=fps)) == 640 * MIB


def test_measured_scaled_floor_rejects_input_fps_override_or_multiple_outputs():
    cmd = command(2, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    changed = cmd.copy()
    changed[changed.index("-i"):changed.index("-i")] = ["-r", "60"]
    assert measured_scaled_av1_floor(changed, HD) is None
    assert measured_scaled_av1_floor(cmd + ["second.mkv"], HD) is None
    assert measured_scaled_av1_floor(cmd + ["-c:v", "copy", "second.mkv"], HD) is None


def test_output_fps_override_does_not_receive_p9_boost_at_measured_headroom():
    from bot.workers.encoders.encode_cmd import apply_cgroup_tune

    cmd = command(2, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    mem = dict(memory(700), pct=31,
               stat={"anon": 100 * MIB, "file": 20 * MIB},
               psi={"some": {"avg10": 0}, "full": {"avg10": 0}})
    exact, changed = {}, {}
    kwargs = dict(src_width=1920, src_height=1080, src_codec="h264", src_fps=30,
                  pix_fmt="yuv420p", bit_depth=8, cgroup_vcpus=2, memory=mem)
    apply_cgroup_tune(cmd, decisions=exact, **kwargs)
    altered = cmd.copy()
    altered[altered.index("out.mkv"):altered.index("out.mkv")] = ["-r", "60"]
    actual, _ = apply_cgroup_tune(altered, decisions=changed, **kwargs)
    assert exact["ram_launch_tier"] == "BOOST" and exact["ram_lp"] == 2
    assert changed["ram_launch_tier"] == "BALANCED" and changed["ram_lp"] == 1
    assert actual[actual.index("-r") + 1] == "60"
    assert actual[actual.index("-crf") + 1] == "38"
    assert actual[actual.index("-preset") + 1] == "9"


@pytest.mark.parametrize(("lp", "decoder", "floor"), [(1, 1, 640), (1, 2, 704),
                                                      (2, 1, 896), (2, 2, 896)])
def test_measured_uhd_av1_source_admission_distinguishes_decoder_cost(lp, decoder, floor):
    profile = dict(UHD, vcodec="av1", fps=30)
    cmd = command(lp, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    cmd[cmd.index("-threads:v") + 1] = str(decoder)
    before = cmd.copy()
    assert measured_scaled_av1_floor(cmd, profile) == floor * MIB
    if lp == 2:
        reduced = lower_measured_av1_parallelism(cmd, profile)
        assert reduced is not None
        assert measured_scaled_av1_floor(reduced, profile) == (640 if decoder == 1 else 704) * MIB
        assert reduced[reduced.index("-threads:v") + 1] == str(decoder)
        assert reduced[reduced.index("-crf") + 1] == "38"
    assert cmd == before


@pytest.mark.parametrize("profile", [
    dict(HD, vcodec="av1"),
    dict(UHD, vcodec="av1", fps=24),
    dict(UHD, vcodec="av1", pix_fmt="yuv420p10le", bit_depth=10),
    dict(PORTRAIT_UHD, vcodec="av1"),
])
def test_unmeasured_av1_input_geometry_or_cadence_keeps_generic_policy(profile):
    cmd = command(1, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    assert measured_scaled_av1_floor(cmd, profile) is None


def test_av1_source_does_not_infer_other_crfs_or_presets():
    profile = dict(UHD, vcodec="av1", fps=30)
    cmd = command(1, 38)
    assert measured_scaled_av1_floor(cmd, profile) is None  # P8 not measured
    cmd[cmd.index("-preset") + 1] = "9"
    cmd[cmd.index("-crf") + 1] = "40"
    assert measured_scaled_av1_floor(cmd, profile) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("decoder", "available", "floor"), [(1, 650, 640), (2, 710, 704)])
async def test_av1_uhd_late_lp_reduction_respects_explicit_decoder(monkeypatch, decoder, available, floor):
    ctx = context()
    profile = dict(UHD, vcodec="av1", fps=30)
    cmd = command(2, 38)
    cmd[cmd.index("-preset") + 1] = "9"
    cmd[cmd.index("-threads:v") + 1] = str(decoder)
    samples = [memory(895), memory(available)]
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: samples.pop(0))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        async with execution._admit_measured_av1(ctx, cmd, profile) as admitted:
            assert admitted == lower_measured_av1_parallelism(cmd, profile)
            assert admitted[admitted.index("-threads:v") + 1] == str(decoder)
        assert ctx.decisions["ram_minimum_bytes"] == floor * MIB
        assert ctx.decisions["ram_lp"] == 1


HEVC10_HD = dict(HD, vcodec="hevc", pix_fmt="yuv420p10le", bit_depth=10,
                 color_space="bt709", color_transfer="bt709", color_primaries="bt709")


def hd10_command(preset, lp, lookahead, filters=2):
    key = "av1_railway720_hq_lowmem" if preset == 8 else "av1_railway720_fast"
    cmd = shlex.split(BUILTIN_PRESETS[key]["command"].format("in.mkv", "out.mkv"))
    params = f"lp={lp}:lookahead={lookahead}" + (
        ":hierarchical-levels=4" if preset == 8 else ""
    )
    cmd[cmd.index("-svtav1-params") + 1] = params
    cmd[cmd.index("-filter_threads") + 1] = str(filters)
    cmd[cmd.index("out.mkv"):cmd.index("out.mkv")] = ["-g", "120"]
    return cmd


@pytest.mark.parametrize("preset", [8, 9])
@pytest.mark.parametrize("lp,lookahead,filters,floor", [
    (1, 8, 1, 576), (1, 8, 2, 576), (1, 10, 1, 576),
    (1, 10, 2, 576), (2, 10, 2, 768),
])
def test_measured_hd_hevc10_recipes_keep_conservative_floors(preset, lp, lookahead, filters, floor):
    cmd = hd10_command(preset, lp, lookahead, filters)
    snapshot = list(cmd)
    assert measured_scaled_av1_floor(cmd, HEVC10_HD) == floor * MIB
    if lp == 2:
        lowered = lower_measured_av1_parallelism(cmd, HEVC10_HD)
        expected = list(cmd)
        i = expected.index("-svtav1-params") + 1
        expected[i] = expected[i].replace("lp=2:", "lp=1:")
        assert lowered == expected
        assert measured_scaled_av1_floor(lowered, HEVC10_HD) == 576 * MIB
    else:
        assert lower_measured_av1_parallelism(cmd, HEVC10_HD) is None
    assert cmd == snapshot


@pytest.mark.parametrize("changes", [
    {"fps": 24}, {"fps": 60}, {"fps": None},
    {"width": 1080, "height": 1920}, {"rotation": 90},
    {"vcodec": "h264"}, {"vcodec": "av1"}, {"pix_fmt": "p010le"},
    {"color_space": None}, {"color_space": "bt2020nc"},
    {"color_transfer": "smpte2084"}, {"color_transfer": "arib-std-b67"},
    {"color_primaries": "bt2020"}, {"is_hdr": True},
])
def test_hd_hevc10_floor_does_not_guess_unmeasured_source(changes):
    assert measured_scaled_av1_floor(hd10_command(8, 2, 10),
                                      dict(HEVC10_HD, **changes)) is None


@pytest.mark.parametrize("flag,value", [
    ("-preset", "7"), ("-crf", "36"), ("-crf", "40"),
    ("-svtav1-params", "lp=2:lookahead=10"),  # ordinary HQ, not H4
    ("-svtav1-params", "lp=2:lookahead=8:hierarchical-levels=4"),
    ("-svtav1-params", "lp=2:lookahead=10:hierarchical-levels=3"),
    ("-filter_threads", "1"), ("-threads:v", "1"),
    ("-g", "240"), ("-vf", "scale=-2:1080"),
])
def test_hd_hevc10_floor_does_not_guess_unmeasured_recipe(flag, value):
    cmd = hd10_command(8, 2, 10)
    cmd[cmd.index(flag) + 1] = value
    assert measured_scaled_av1_floor(cmd, HEVC10_HD) is None


def test_hd_hevc10_floor_requires_the_measured_gop():
    cmd = hd10_command(9, 2, 10)
    i = cmd.index("-g")
    del cmd[i:i+2]
    assert measured_scaled_av1_floor(cmd, HEVC10_HD) is None


def test_hd_hevc10_does_not_expand_optional_retry_or_initial_boost():
    from bot.utils.av1_admission import optional_av1_retry_command
    from bot.workers.encoders.encode_cmd import apply_cgroup_tune

    cmd = hd10_command(9, 2, 10)
    chosen, reason = optional_av1_retry_command(
        cmd, HEVC10_HD, memory(900), auto_tune=True,
    )
    assert chosen is None and "unverified encoder memory requirements" in reason
    mem = dict(memory(750), pct=30, stat={"anon": 100 * MIB, "file": 20 * MIB},
               psi={"some": {"avg10": 0}, "full": {"avg10": 0}})
    tuned, _ = apply_cgroup_tune(
        cmd, src_width=1920, src_height=1080, src_codec="hevc", src_fps=30,
        pix_fmt="yuv420p10le", bit_depth=10, cgroup_vcpus=2, memory=mem,
    )
    assert "lp=1:lookahead=8" in tuned


@pytest.mark.asyncio
async def test_hd_hevc10_late_admission_uses_raw_then_effective_headroom(monkeypatch):
    ctx = context()
    samples = [memory(700), memory(600)]
    modes = []

    def sample(**kwargs):
        modes.append(kwargs["require_explicit_limit"])
        return samples.pop(0)

    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", sample)
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        hold = Mock(side_effect=AssertionError("Unnecessary prefetch hold"))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        raw = hd10_command(8, 2, 10)
        async with execution._admit_measured_av1(ctx, raw, HEVC10_HD) as admitted:
            assert admitted == lower_measured_av1_parallelism(raw, HEVC10_HD)
        assert modes == [True, False]
        assert ctx.decisions["ram_lp"] == 1
        assert ctx.decisions["ram_minimum_bytes"] == 576 * MIB
        hold.assert_not_called()


@pytest.mark.asyncio
async def test_real_hd_hevc10_source_reaches_measured_admission(tmp_path):
    import shutil
    import subprocess
    from bot.utils.media_profile import probe_media_profile

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")
    source = tmp_path / "neutral.mkv"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "color=c=gray:s=1920x1080:r=30", "-frames:v", "4",
                    "-c:v", "libx265", "-preset", "ultrafast", "-threads", "1",
                    "-x265-params", "pools=1:frame-threads=1:colorprim=bt709:transfer=bt709:colormatrix=bt709",
                    "-pix_fmt", "yuv420p10le", str(source)], check=True,
                   capture_output=True, timeout=25)
    profile = await probe_media_profile(str(source), raise_on_error=True)
    assert profile["vcodec"] == "hevc" and profile["pix_fmt"] == "yuv420p10le"
    assert profile["color_space"] == "bt709" and profile["fps"] == 30
    cmd = hd10_command(8, 2, 10)
    cmd[cmd.index("-i") + 1] = str(source)
    assert measured_scaled_av1_floor(cmd, profile) == 768 * MIB


@pytest.mark.asyncio
async def test_hd_hevc10_insufficient_lp1_headroom_preserves_download(monkeypatch):
    ctx = context()
    held = []

    @asynccontextmanager
    async def hold(qid):
        held.append(qid)
        try:
            yield
        finally:
            held.pop()

    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(500))
        patch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        retry = AsyncMock(return_value=True)
        failure, retire = AsyncMock(), AsyncMock()
        patch.setattr(execution.tc, "schedule_retry", retry)
        patch.setattr(execution.tc, "record_failure", failure)
        patch.setattr(execution.tc, "retire_job", retire)
        async with execution._admit_measured_av1(ctx, hd10_command(9, 1, 8), HEVC10_HD) as admitted:
            assert admitted is None and held == ["q"]
        assert held == []
        retry.assert_awaited_once()
        assert ctx.keep_cached_download and ctx.keep_journal_ckpt and ctx.keep_job_map
        failure.assert_not_awaited()
        retire.assert_not_awaited()


def test_hd_hevc10_bt709_source_matches_both_measured_color_tag_variants():
    cmd = hd10_command(8, 1, 8)
    # The 30s synthetic source had BT.709 matrix metadata but unspecified
    # transfer/primaries; the independent 60s source explicitly tagged all three.
    untagged = dict(HEVC10_HD, color_transfer="", color_primaries="")
    assert measured_scaled_av1_floor(cmd, untagged) == 576 * MIB
    near30 = dict(HEVC10_HD, fps=29.97)
    assert measured_scaled_av1_floor(cmd, near30) == 576 * MIB


@pytest.mark.asyncio
async def test_hd_hevc10_disabled_auto_tuning_keeps_explicit_lp2(monkeypatch):
    ctx = context()

    @asynccontextmanager
    async def hold(qid):
        yield

    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(700))
        patch.setattr(execution.tc, "_bot",
                      SimpleNamespace(shutting_down=False, auto_cgroup_tune=False))
        patch.setattr(dl_helpers, "hold_background_prefetch", hold)
        retry = AsyncMock(return_value=True)
        patch.setattr(execution.tc, "schedule_retry", retry)
        raw = hd10_command(8, 2, 10)
        snapshot = list(raw)
        async with execution._admit_measured_av1(ctx, raw, HEVC10_HD) as admitted:
            assert admitted is None
        assert raw == snapshot
        assert not ctx.decisions.get("ram_lp")
        retry.assert_awaited_once()
        assert ctx.keep_cached_download and ctx.keep_journal_ckpt and ctx.keep_job_map


@pytest.mark.asyncio
async def test_confirmed_small_cgroup_with_missing_stats_cannot_bypass_admission(monkeypatch):
    ctx = context()
    modes = []
    held = []

    def sample(**kwargs):
        modes.append(kwargs["require_explicit_limit"])
        return dict(memory(900), stat_complete=False)

    @asynccontextmanager
    async def hold(qid):
        held.append(qid)
        try:
            yield
        finally:
            held.pop()

    monkeypatch.setattr(telemetry, "read_container_memory", sample)
    monkeypatch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
    monkeypatch.setattr(dl_helpers, "hold_background_prefetch", hold)
    retry = AsyncMock(return_value=True)
    monkeypatch.setattr(execution.tc, "schedule_retry", retry)
    raw = command(2)
    async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
        assert admitted is None
    retry.assert_awaited_once()
    assert ctx.keep_cached_download and ctx.keep_journal_ckpt and ctx.keep_job_map
    assert ctx.decisions["ram_lp"] == 1
    assert modes == [True, False, False]
    assert not held
    assert "lp=2:lookahead=10" in raw


@pytest.mark.asyncio
async def test_confirmed_small_cgroup_recovers_to_measured_lp1(monkeypatch):
    ctx = context()
    samples = [dict(memory(900), stat_complete=False), memory(550)]
    modes = []

    def sample(**kwargs):
        modes.append(kwargs["require_explicit_limit"])
        return samples.pop(0)

    monkeypatch.setattr(telemetry, "read_container_memory", sample)
    monkeypatch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
    hold = Mock(side_effect=AssertionError("Unnecessary prefetch hold"))
    monkeypatch.setattr(dl_helpers, "hold_background_prefetch", hold)
    raw = command(2)
    expected = lower_measured_av1_parallelism(raw, HD)
    async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
        assert admitted == expected
    assert modes == [True, False]
    hold.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [None, -1, "900"])
async def test_confirmed_small_invalid_headroom_preserves_disabled_auto_tuning(monkeypatch, available):
    ctx = context()
    modes = []

    def sample(**kwargs):
        modes.append(kwargs["require_explicit_limit"])
        return dict(memory(900), available_bytes=available)

    @asynccontextmanager
    async def hold(qid):
        yield

    monkeypatch.setattr(telemetry, "read_container_memory", sample)
    monkeypatch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=False))
    monkeypatch.setattr(dl_helpers, "hold_background_prefetch", hold)
    retry = AsyncMock(return_value=True)
    monkeypatch.setattr(execution.tc, "schedule_retry", retry)
    raw = command(2)
    async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
        assert admitted is None
    assert modes == [True, True]
    assert not ctx.decisions.get("ram_lp")
    assert "lp=2:lookahead=10" in raw
    retry.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirmed_small_lp1_waits_for_fresh_complete_sample_under_hold(monkeypatch):
    ctx = context()
    samples = [dict(memory(900), stat_complete=False), memory(520)]
    held = []

    @asynccontextmanager
    async def hold(qid):
        held.append(qid)
        try:
            yield
        finally:
            held.pop()

    monkeypatch.setattr(telemetry, "read_container_memory", lambda **kw: samples.pop(0))
    monkeypatch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
    monkeypatch.setattr(dl_helpers, "hold_background_prefetch", hold)
    raw = command(1)
    async with execution._admit_measured_av1(ctx, raw, HD) as admitted:
        assert admitted is raw and held == ["q"]
    assert not held
