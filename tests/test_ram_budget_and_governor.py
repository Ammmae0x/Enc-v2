"""Linux RSS measurements use a fresh, isolated interpreter for reproducibility."""

import asyncio
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager

import pytest

from bot.utils import encode_ram_governor as ram
from bot.utils import encode_ram_state, telemetry
from bot.workers.encoders.encode_cmd import apply_cgroup_tune
from bot.workers.encoders.encode_progress import (
    FFmpegProgressParser,
    FFmpegProgressState,
    StderrProgressParser,
)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux peak RSS in KiB"
)
def test_import_budget():
    code = """
import os, sys
sys.path.insert(0, os.getcwd())
from bot.workers.auto import transcode, pipeline
from bot.workers.encoders import encode
# VmHWM is reset by exec. ru_maxrss can include an inherited pytest parent's RSS.
with open("/proc/self/status") as status:
    print(next(line.split()[1] for line in status if line.startswith("VmHWM:")))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        timeout=45,
        capture_output=True,
        check=True,
        text=True,
    )
    peak = int(result.stdout.splitlines()[-1])
    print(f"Isolated peak RSS {peak} KiB")
    assert peak < 128 * 1024


def test_progress_churn(monkeypatch):
    monkeypatch.setattr(telemetry, "_mem_ewma_pressure", {})
    state = FFmpegProgressState()
    readers = (FFmpegProgressParser(), StderrProgressParser())
    for parser in readers:
        parser.feed_chunk(b"x" * 65536, state)
        assert len(parser._buffer) <= 16384
    before = telemetry._self_rss_bytes()
    for job in range(500):
        state.update(str(job), "test", source="stdout")
        telemetry._attach_smoothed_pressure((str(job), "/", False), {"pct": 20})
        current = FFmpegProgressState()
        FFmpegProgressParser().feed_chunk(b"frame=25\nprogress=end\n", current)
        assert current.frame == 25
    assert len(state.raw_fields) == 64
    assert len(telemetry._mem_ewma_pressure) == 16
    if before:
        assert telemetry._self_rss_bytes() - before < 8 * 1024**2


def memory(gib=1, used=30, some=0.1, full=0):
    limit = gib * 1024**3
    return {
        "source": "cgroup_v2",
        "explicit_limit": True,
        "effective_limit_bytes": limit,
        "available_bytes": int(limit * (100 - used) / 100),
        "pct": used,
        "stat": {"anon": limit // 4, "file": limit // 10},
        "psi": {"some": {"avg10": some}, "full": {"avg10": full}},
    }


@pytest.fixture(autouse=True)
def reset_cooldown(monkeypatch):
    monkeypatch.setattr(encode_ram_state, "_cooldown_until", 0)
    monkeypatch.setattr(ram, "_last_reclaim", -1e9)


@pytest.mark.parametrize("gib", [1, 2, 4])
@pytest.mark.parametrize("height", [480, 720, 1080, 2160])
@pytest.mark.parametrize("codec", ["libx264", "libx265", "libsvtav1", "libaom-av1"])
@pytest.mark.parametrize("used", [30, 69, 80])
def test_launch_matrix(gib, height, codec, used):
    row = {}
    cmd = ["ffmpeg", "-i", "test.mkv", "-vf", "scale=640:-2", "-c:v", codec, "out.mkv"]
    result, _ = apply_cgroup_tune(
        cmd,
        src_width=height * 16 // 9,
        src_height=height,
        pix_fmt="yuv420p",
        cgroup_vcpus=4.75,
        memory=memory(gib, used),
        decisions=row,
    )
    strict = height >= 2160 or used >= 80 or codec == "libaom-av1"
    boost = used == 30  # The encoder sees the 640-wide downscale.
    assert row["ram_launch_tier"] == (
        "CONSERVATIVE" if strict else "BOOST" if boost else "BALANCED"
    )
    threads = int(result[result.index("-threads") + 1])
    assert threads <= 4
    if strict:
        assert threads <= 2
    if gib == 1 and boost and not strict:
        assert threads == {"libx264": 4, "libx265": 4, "libsvtav1": 3}[codec]
        assert result[result.index("-filter_threads") + 1] == "2"
        assert {
            "libx264": "lookahead-threads=2:rc-lookahead=16",
            "libx265": "pools=4:frame-threads=2:rc-lookahead=16",
            "libsvtav1": "lp=3:lookahead=12",
        }[codec] in " ".join(result)


def test_limits_cooldown_and_missing_psi(tmp_path, monkeypatch):
    src = tmp_path / "test.mkv"
    src.touch()
    cmd = [
        "ffmpeg",
        "-i",
        str(src),
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-rc-lookahead",
        "0",
        "out.mkv",
    ]
    opts = {"src_width": 1280, "src_height": 720, "cgroup_vcpus": 4, "memory": memory()}
    result, _ = apply_cgroup_tune(cmd, **opts)
    assert result[result.index("-threads") + 1] == "1"
    assert "lookahead-threads=1:rc-lookahead=0" in result
    assert result.index("-thread_queue_size") < result.index("-i")
    assert apply_cgroup_tune(result, **opts)[0] == result
    assert ram.normalize(dict(memory(), psi=None)) is None
    assert ram.normalize(dict(memory(), stat_complete=False)) is None
    assert (
        ram.plan_launch(memory(full=1), 4, "libx264", 1280, 720).tier == "CONSERVATIVE"
    )
    encode_ram_state.record_oom()
    assert ram.cooldown() in (599, 600)
    assert "oom_cooldown" in apply_cgroup_tune(cmd, **opts)[1]
    monkeypatch.setattr(encode_ram_state, "_cooldown_until", 0)
    assert "BOOST" in apply_cgroup_tune(cmd, **opts)[1]


async def test_governor_backpressure_and_cancellation(monkeypatch):
    calls = []

    @asynccontextmanager
    async def hold():
        calls.append("pause")
        try:
            yield
        finally:
            calls.append("resume")

    hooks = ram.RuntimeHooks({}, hold, lambda *_: None, "", "")
    governor = ram.EncodeRamGovernor(1, hooks)
    monkeypatch.setattr(
        telemetry, "reclaim_memory", lambda reason: calls.append(reason)
    )
    for pct, expected in [
        (30, "MODERATE"),
        (30, "LOW_USAGE"),
        (67, "LOW_USAGE"),
        (68, "MODERATE"),
        (79, "MODERATE"),
        (80, "PRESSURE"),
        (40, "PRESSURE"),
        (40, "LOW_USAGE"),
    ]:
        await governor.tick(memory(gib=2, used=pct))
        assert governor.state == expected
    assert calls == ["pause", "mid_encode_pressure", "resume"]
    monkeypatch.setattr(telemetry, "read_container_memory", lambda: memory(some=5))
    task = asyncio.create_task(governor.run())
    async with asyncio.timeout(3):
        while not governor.hold:
            await asyncio.sleep(0.01)
    assert ram.overlap_state() == "PRESSURE"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls[-1] == "resume" and governor not in ram._active


@pytest.mark.skipif(
    not hasattr(os, "posix_fadvise") or not sys.platform.startswith("linux"),
    reason="Linux advice",
)
def test_bounded_advice(tmp_path, monkeypatch):
    path = tmp_path / "test.mkv"
    calls = []
    monkeypatch.setattr(
        os, "posix_fadvise", lambda fd, pos, n, kind: calls.append((pos, n, kind))
    )
    advice = ram.FileAdvice(str(path))
    with path.open("wb") as f:
        f.truncate(48 * ram.MIB)
        f.seek(8 * ram.MIB)
        advice.apply(os.getpid(), 16 * ram.MIB)
        advice.apply(os.getpid(), 16 * ram.MIB)
        advice.apply(os.getpid())
    assert calls == [
        (8 * ram.MIB, 16 * ram.MIB, os.POSIX_FADV_SEQUENTIAL),
        (8 * ram.MIB, 16 * ram.MIB, os.POSIX_FADV_WILLNEED),
        (0, 4 * ram.MIB, os.POSIX_FADV_DONTNEED),
    ]
    assert advice.apply(-1, 16 * ram.MIB) == 0


async def test_governor_churn():
    before = telemetry._self_rss_bytes()
    start = time.perf_counter()
    for job in range(500):
        governor = ram.EncodeRamGovernor(job)
        await governor.tick(memory())
        await governor.tick(memory())
    print("500 governors seconds", time.perf_counter() - start)
    assert not ram._active
    if before:
        assert telemetry._self_rss_bytes() - before < 8 * ram.MIB


def test_timeline_keeps_only_selected_fields(monkeypatch):
    from collections import OrderedDict

    from bot.utils import job_timeline

    monkeypatch.setattr(job_timeline, "_jobs", OrderedDict())
    monkeypatch.setattr(job_timeline, "_owned_sizes", {})
    monkeypatch.setattr(job_timeline, "_ensure_loaded_locked", lambda: True)
    row = job_timeline.record_event(
        "ram",
        "encoded",
        enabled=True,
        meta={
            "ram_launch_tier": "BOOST",
            "ram_pools": 2,
            "ram_governor_state": "LOW_USAGE",
            "ram_private_path": "excluded",
        },
    )
    assert row["meta"]["ram_pools"] == 2
    assert row["meta"]["ram_launch_tier"] == "BOOST"
    assert "ram_private_path" not in row["meta"]


def test_private_caps_and_10bit_budget():
    decisions = {}
    cmd = [
        "ffmpeg",
        "-i",
        "in.mkv",
        "-c:v",
        "libx265",
        "-x265-params",
        "pools=1:frame-threads=1:rc-lookahead=7",
        "out.mkv",
    ]
    result, _ = apply_cgroup_tune(
        cmd,
        memory=memory(),
        cgroup_vcpus=4,
        src_width=1280,
        src_height=720,
        pix_fmt="yuv420p10le",
        decisions=decisions,
    )
    assert "pools=1:frame-threads=1:rc-lookahead=7" in result
    assert decisions["ram_pools"] == decisions["ram_frame_threads"] == 1
    assert decisions["ram_lookahead"] == 7
    assert (
        ram.plan_launch(memory(), 4, "libx265", 3600, 2000, "yuv444p10le", 10).reason
        == "frame_budget"
    )


async def test_unsupported_advice_and_missing_samples(monkeypatch):
    monkeypatch.delattr(os, "posix_fadvise", raising=False)
    assert ram.FileAdvice("/tmp/no-such-media").apply(1, 16 * ram.MIB) == 0
    g = ram.EncodeRamGovernor(1)
    await g.tick(memory())
    await g.tick(memory())
    assert g.state == "LOW_USAGE"
    await g.tick({"source": "host"})
    assert g.state == "MODERATE"


@pytest.mark.parametrize(
    "used,available,anon,shmem,expected",
    [
        (72, 307, 50, 21, "PRESSURE"),
        (35, 220, 25, 0, "PRESSURE"),
        (54, 491, 35, 18, "MODERATE"),
        (50, 512, 35, 5, "LOW_USAGE"),
        (60, 409, 35, 0, "LOW_USAGE"),
    ],
)
def test_pressure_counts_tmpfs_and_absolute_headroom(
    used, available, anon, shmem, expected
):
    mem = memory(used=used)
    limit = mem["effective_limit_bytes"]
    mem["available_bytes"] = available * ram.MIB
    mem["stat"] = {
        "anon": limit * anon // 100,
        "shmem": limit * shmem // 100,
        "file": limit * max(10, shmem) // 100,
    }
    sample = ram.normalize(mem)
    assert sample is not None
    governor = ram.EncodeRamGovernor(1)
    governor.transition(sample)
    governor.transition(sample)
    assert governor.state == expected
    if expected == "PRESSURE":
        assert ram.plan_launch(mem, 4, "libx264", 1280, 720).tier == "CONSERVATIVE"


async def test_low_absolute_headroom_holds_prefetch_until_recovered(monkeypatch):
    calls = []

    @asynccontextmanager
    async def hold():
        calls.append("pause")
        try:
            yield
        finally:
            calls.append("release")

    async def resume():
        calls.append("resume")

    monkeypatch.setattr(telemetry, "reclaim_memory", lambda **_: None)
    hooks = ram.RuntimeHooks({}, hold, lambda *_: None, "", "", resume)
    governor = ram.EncodeRamGovernor(1, hooks)
    low_headroom = dict(memory(), available_bytes=220 * ram.MIB)
    try:
        await governor.tick(low_headroom)
        await governor.tick(low_headroom)
        assert governor.state == "PRESSURE"
        assert calls == ["pause"]
        await governor.tick(memory())
        assert calls == ["pause"]
        await governor.tick(memory())
        assert governor.state == "LOW_USAGE"
        assert calls == ["pause", "release", "resume"]
    finally:
        await governor.release()


@pytest.mark.parametrize("available,pressure", [(299, True), (300, False)])
def test_active_headroom_boundary(available, pressure):
    sample = ram.normalize(dict(memory(), available_bytes=available * ram.MIB))
    assert sample.pressure is pressure
    assert sample.low is not pressure


@pytest.mark.parametrize("shmem", [-1, float("nan"), float("inf")])
def test_malformed_shared_memory_sample(shmem):
    mem = memory()
    mem["stat"]["shmem"] = shmem
    assert ram.normalize(mem) is None


@pytest.mark.parametrize(
    "available,tier,pools",
    [
        (259, "CONSERVATIVE", 1),
        (260, "CONSERVATIVE", 1),  # 1080p needs more than the floor.
        (271, "BALANCED", 1),
        (319, "BALANCED", 1),
        (320, "BALANCED", 4),
        (345, "BALANCED", 4),
        (379, "BALANCED", 4),
        (380, "BOOST", 4),
    ],
)
def test_wpp_floor(available, tier, pools):
    mem = dict(
        memory(used=66 if available == 345 else 60), available_bytes=available * ram.MIB
    )
    row = {}
    cmd, _ = apply_cgroup_tune(
        "ffmpeg -i in -vf setsar=1 -c:v libx265 out",
        src_width=1920,
        src_height=1080,
        memory=mem,
        cgroup_vcpus=8,
        pix_fmt="yuv420p",
        decisions=row,
    )
    assert row["ram_launch_tier"] == tier
    assert row["ram_effective_threads"] == max(2, pools)
    assert row["ram_filter_threads"] == (2 if tier == "BOOST" else 1)
    assert (
        f"pools={pools}:frame-threads=1:rc-lookahead={14 if tier == 'BOOST' else 12}"
        in cmd
    )


@pytest.mark.parametrize(
    "codec,fmt,expected",
    [
        ("libx265", "yuv420p", "pools=4:frame-threads=2:rc-lookahead=16"),
        ("libx265", "yuv420p10le", "pools=4:frame-threads=1:rc-lookahead=14"),
        ("libsvtav1", "yuv420p", "lp=3:lookahead=12"),
        ("libsvtav1", "yuv420p10le", "lp=3:lookahead=10"),
    ],
)
@pytest.mark.parametrize(
    "option,chain",
    [
        ("-vf", "scale=-2:720,setsar=1"),
        ("-filter:v", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos"),
        ("-filter_complex", "[0:v]scale=w=1280:h=720[vout]"),
    ],
)
def test_scaled_codec_caps(codec, fmt, expected, option, chain):
    cmd, _ = apply_cgroup_tune(
        ["ffmpeg", "-i", "in", option, chain, "-c:v", codec, "-pix_fmt", fmt, "out"],
        src_width=1920,
        src_height=1080,
        pix_fmt="yuv420p",
        memory=memory(),
        cgroup_vcpus=6,
    )
    assert expected in cmd


def test_source_budget_and_wpp_guards():
    opts = {"out_width": 1280, "out_height": 720}
    plan = ram.plan_launch(memory(), 4, "libx265", 1920, 1080, "yuv420p10le", **opts)
    assert (plan.tier, plan.pools, plan.frame_threads, plan.lookahead) == (
        "BOOST",
        4,
        1,
        14,
    )
    larger = ram.plan_launch(memory(), 4, "libx265", 2560, 1440, "yuv420p10le", **opts)
    assert larger.minimum_bytes > plan.minimum_bytes
    for available, expected in [(259, "CONSERVATIVE"), (260, "BALANCED")]:
        mem = dict(memory(), available_bytes=available * ram.MIB)
        assert ram.plan_launch(mem, 4, "libx265", 1280, 720, "yuv420p").tier == expected
    for mem, width, height in [(memory(), 3840, 2160), (memory(some=5), 1920, 1080)]:
        plan = ram.plan_launch(mem, 4, "libx265", width, height, "yuv420p", **opts)
        assert (plan.tier, plan.pools, plan.threads) == ("CONSERVATIVE", 1, 2)
    cmd = "ffmpeg -i in -c:v libx265 -threads 1 out"
    kwargs = dict(
        memory=memory(),
        cgroup_vcpus=6,
        src_width=1920,
        src_height=1080,
        pix_fmt="yuv420p",
        **opts,
    )
    assert (
        "pools=1:frame-threads=1:rc-lookahead=16" in apply_cgroup_tune(cmd, **kwargs)[0]
    )
    encode_ram_state.record_oom()
    assert (
        "pools=1:frame-threads=1:rc-lookahead=12"
        in apply_cgroup_tune(cmd.replace("-threads 1", ""), **kwargs)[0]
    )


@pytest.mark.parametrize(
    "key,low,pressure",
    [
        ("used", 68, 80),
        ("non_reclaimable", 52, 70),
        ("some", 1.5, 5),
        ("full", 0.3, 1),
    ],
)
def test_sample_thresholds(key, low, pressure):
    from dataclasses import replace

    sample = ram.Sample(345 * ram.MIB, 66, 40, 0, 1.4, 0.29)
    assert sample.low
    assert not replace(sample, **{key: low}).low
    assert not replace(sample, **{key: pressure - 0.01}).pressure
    assert replace(sample, **{key: pressure}).pressure


@pytest.mark.parametrize(
    "available,file_mb,window", [(449, 0, 24), (450, 319, 48), (450, 320, 24)]
)
async def test_read_ahead_window(monkeypatch, available, file_mb, window):
    governor = ram.EncodeRamGovernor(1)
    mem = dict(memory(), available_bytes=available * ram.MIB)
    mem["stat"]["file"] = file_mb * ram.MIB
    monkeypatch.setattr(ram.FileAdvice, "apply", lambda self, pid, size: size)
    await governor.tick(mem)
    await governor.tick(mem)
    assert governor.metrics["ram_read_ahead_mb"] == window


@pytest.mark.skipif(not hasattr(os, "posix_fadvise"), reason="POSIX advice")
async def test_pressure_output_batches(tmp_path, monkeypatch):
    calls = []
    path = tmp_path / "out.mkv"
    governor = ram.EncodeRamGovernor(1)
    governor.output = ram.FileAdvice(path)
    monkeypatch.setattr(
        os,
        "posix_fadvise",
        lambda fd, start, length, kind: calls.append((start, length, kind)),
    )
    monkeypatch.setattr(ram, "_position", lambda pid, info: info.st_size)
    monkeypatch.setattr(ram, "_last_reclaim", time.monotonic())
    with path.open("wb") as stream:
        for end, count in [(19, 0), (20, 1), (35, 1), (36, 2)]:
            stream.truncate(end * ram.MIB)
            await governor.tick(memory(used=80))
            assert len(calls) == count
    assert calls == [
        (i * ram.MIB, 16 * ram.MIB, os.POSIX_FADV_DONTNEED) for i in (0, 16)
    ]


@pytest.mark.parametrize(
    "chain,tier,lookahead",
    [
        ("scale=-2:720,format=yuv420p10le", "BOOST", 14),
        ("format=yuv420p10le", "BALANCED", 12),
        ("scale=-2:720,pad=1920:1080", "BOOST", 14),
        ("scale=-2:720,scale=1920:1080", "BOOST", 14),
    ],
)
def test_filter_depth_and_uncertain_geometry(chain, tier, lookahead):
    row = {}
    apply_cgroup_tune(
        ["ffmpeg", "-i", "in", "-vf", chain, "-c:v", "libx265", "out"],
        src_width=1920,
        src_height=1080,
        pix_fmt="yuv420p",
        memory=memory(),
        cgroup_vcpus=4,
        decisions=row,
    )
    assert row["ram_launch_tier"] == tier
    assert row["ram_frame_threads"] == 1
    assert row["ram_lookahead"] == lookahead


@pytest.mark.parametrize(
    "source_width,source_height,out_width,out_height,output_fmt,available",
    [
        (1280, 720, 3840, 2160, "yuv420p", 420),
        (1280, 720, 2560, 1440, "yuv420p10le", 420),
        (1920, 1080, 1920, 1080, "yuv444p10le", 420),
        (1920, 1080, 1920, 1080, "yuv422p10le", 420),
    ],
)
def test_launch_budget_counts_expanded_output_surfaces(
    source_width, source_height, out_width, out_height, output_fmt, available
):
    mem = dict(memory(), available_bytes=available * ram.MIB)
    plan = ram.plan_launch(
        mem, 4, "libx265", source_width, source_height, "yuv420p",
        out_width=out_width, out_height=out_height, out_pix_fmt=output_fmt,
    )
    assert plan.tier == "CONSERVATIVE"
    assert plan.reason == "frame_budget"
    assert plan.pools == 1


@pytest.mark.parametrize("pix_fmt_option", ["-pix_fmt", "-pix_fmt:v", "-pix_fmt:v:0"])
def test_static_scale_up_and_chroma_conversion_use_actual_output_budget(pix_fmt_option):
    mem = dict(memory(), available_bytes=420 * ram.MIB)
    decisions = {}
    cmd = [
        "ffmpeg", "-i", "in", "-vf", "scale=1920:1080", "-c:v", "libx265",
        pix_fmt_option, "yuv444p10le", "out",
    ]
    result, _ = apply_cgroup_tune(
        cmd, src_width=1280, src_height=720, pix_fmt="yuv420p",
        cgroup_vcpus=4, memory=mem, decisions=decisions,
    )
    assert decisions["ram_launch_tier"] == "CONSERVATIVE"
    assert "pools=1:frame-threads=1:rc-lookahead=12" in result
    assert result[result.index(pix_fmt_option) + 1] == "yuv444p10le"
    assert result[result.index("-vf") + 1] == "scale=1920:1080"


def test_expanded_surface_estimate_preserves_source_decoder_budget():
    mem = memory(used=20)
    plan = ram.plan_launch(
        mem, 4, "libx265", 1280, 720, "yuv420p",
        out_width=1920, out_height=1080, out_pix_fmt="yuv444p10le",
    )
    assert plan.tier == "BALANCED"
    assert plan.minimum_bytes == (
        128 * ram.MIB + 12 * 1280 * 720 * 3 // 2 + 36 * 1920 * 1080 * 6
    )
    assert plan.frame_threads == 1


@pytest.mark.parametrize("size_option", ["-s", "-s:v", "-s:v:0"])
@pytest.mark.parametrize("chain", [[], ["-vf", "scale=640:360"]])
def test_explicit_output_size_uses_final_encoder_surfaces(size_option, chain):
    mem = dict(memory(), available_bytes=420 * ram.MIB)
    decisions = {}
    cmd = [
        "ffmpeg", "-i", "in", *chain, "-c:v", "libx265",
        size_option, "3840x2160", "out",
    ]
    output, _ = apply_cgroup_tune(
        cmd, src_width=1280, src_height=720, pix_fmt="yuv420p",
        cgroup_vcpus=4, memory=mem, decisions=decisions,
    )
    assert decisions["ram_launch_tier"] == "CONSERVATIVE"
    assert output[output.index(size_option) + 1] == "3840x2160"


def test_input_size_not_treated_as_encoder_output_size():
    mem = dict(memory(), available_bytes=420 * ram.MIB)
    decisions = {}
    apply_cgroup_tune(
        ["ffmpeg", "-s", "3840x2160", "-i", "in", "-c:v", "libx265", "out"],
        src_width=1280, src_height=720, pix_fmt="yuv420p",
        cgroup_vcpus=4, memory=mem, decisions=decisions,
    )
    assert decisions["ram_launch_tier"] == "BOOST"


def test_last_output_size_option_wins():
    mem = dict(memory(), available_bytes=420 * ram.MIB)
    decisions = {}
    apply_cgroup_tune(
        ["ffmpeg", "-i", "in", "-c:v", "libx265", "-s", "3840x2160",
         "-s:v:0", "1280x720", "out"],
        src_width=1280, src_height=720, pix_fmt="yuv420p",
        cgroup_vcpus=4, memory=mem, decisions=decisions,
    )
    assert decisions["ram_launch_tier"] == "BOOST"


def test_explicit_downscale_does_not_hide_known_larger_intermediate():
    mem = dict(memory(), available_bytes=420 * ram.MIB)
    decisions = {}
    apply_cgroup_tune(
        ["ffmpeg", "-i", "in", "-vf", "scale=3840:2160", "-s", "1280x720",
         "-c:v", "libx265", "out"],
        src_width=1280, src_height=720, pix_fmt="yuv420p",
        cgroup_vcpus=4, memory=mem, decisions=decisions,
    )
    assert decisions["ram_launch_tier"] == "CONSERVATIVE"


_AV1_MEASURED_FILTER = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"


@pytest.mark.parametrize(
    "available,tier,lp",
    [(430, "BALANCED", 1), (512, "BALANCED", 1), (703, "BALANCED", 1), (704, "BOOST", 2)],
)
@pytest.mark.parametrize("filter_chain", ["scale=-2:720:flags=lanczos", _AV1_MEASURED_FILTER])
def test_measured_av1_720_boost_has_realistic_headroom(available, tier, lp, filter_chain):
    row = {}
    cmd = ["ffmpeg", "-i", "test.mkv", "-vf", filter_chain,
           "-c:v", "libsvtav1", "-preset", "8", "-crf", "40",
           "-pix_fmt", "yuv420p10le", "out.mkv"]
    result, _ = apply_cgroup_tune(
        cmd, src_width=1920, src_height=1080, pix_fmt="yuv420p", bit_depth=8,
        src_codec="h264", src_fps=30.0, cgroup_vcpus=2,
        memory=dict(memory(used=30), available_bytes=available * ram.MIB), decisions=row,
    )
    assert row["ram_launch_tier"] == tier
    assert row["ram_lp"] == lp
    assert result[result.index("-vf") + 1] == filter_chain
    assert result[result.index("-crf") + 1] == "40"
    assert result[result.index("-preset") + 1] == "8"
    assert result[result.index("-pix_fmt") + 1] == "yuv420p10le"
    if tier == "BOOST":
        assert row["ram_minimum_bytes"] >= 704 * ram.MIB


@pytest.mark.parametrize("vf,extra", [
    (_AV1_MEASURED_FILTER + ",fps=60", []),
    (_AV1_MEASURED_FILTER + ",scale=1920:1080", []),
    (_AV1_MEASURED_FILTER, ["-s", "1920x1080"]),
])
def test_av1_encoder_does_not_infer_unmeasured_output_geometry(vf, extra):
    row = {}
    cmd = ["ffmpeg", "-i", "test.mkv", "-vf", vf, *extra,
           "-c:v", "libsvtav1", "-pix_fmt", "yuv420p10le", "out.mkv"]
    result, _ = apply_cgroup_tune(
        cmd, src_width=1920, src_height=1080, pix_fmt="yuv420p", bit_depth=8,
        cgroup_vcpus=2, memory=memory(), decisions=row,
    )
    assert row["ram_launch_tier"] != "BOOST"
    assert row["ram_lp"] == 1
    assert result[result.index("-vf") + 1] == vf


def test_av1_explicit_lower_parallelism_preserved_at_boost():
    row = {}
    cmd = ["ffmpeg", "-i", "test.mkv", "-vf", _AV1_MEASURED_FILTER,
           "-c:v", "libsvtav1", "-pix_fmt", "yuv420p10le",
           "-svtav1-params", "lp=1:lookahead=6:tune=0", "out.mkv"]
    result, _ = apply_cgroup_tune(
        cmd, src_width=1920, src_height=1080, pix_fmt="yuv420p", bit_depth=8,
        cgroup_vcpus=2, memory=dict(memory(), available_bytes=800 * ram.MIB), decisions=row,
    )
    assert row["ram_launch_tier"] == "BOOST"
    assert result[result.index("-svtav1-params") + 1] == "lp=1:lookahead=6:tune=0"


@pytest.mark.parametrize("preset,available,tier", [
    ("7", 704, "BALANCED"), ("6", 767, "BALANCED"), ("7", 768, "BOOST"),
    (None, 704, "BALANCED"), (None, 768, "BOOST"),
])
def test_av1_slower_or_unknown_preset_needs_larger_measured_margin(preset, available, tier):
    row = {}
    cmd = ["ffmpeg", "-i", "test.mkv", "-vf", _AV1_MEASURED_FILTER,
           "-c:v", "libsvtav1", "-pix_fmt", "yuv420p10le"]
    if preset:
        cmd += ["-preset", preset]
    cmd.append("out.mkv")
    result, _ = apply_cgroup_tune(
        cmd, src_width=1920, src_height=1080, pix_fmt="yuv420p", bit_depth=8,
        cgroup_vcpus=2, memory=dict(memory(), available_bytes=available * ram.MIB),
        decisions=row,
    )
    assert row["ram_launch_tier"] == tier
    assert row["ram_lp"] == (2 if tier == "BOOST" else 1)
    if tier == "BOOST":
        assert row["ram_minimum_bytes"] >= 768 * ram.MIB
    if preset:
        assert result[result.index("-preset") + 1] == preset


def test_av1_private_preset_override_never_uses_smaller_boost_floor():
    row = {}
    cmd = ["ffmpeg", "-i", "test.mkv", "-vf", _AV1_MEASURED_FILTER,
           "-c:v", "libsvtav1", "-pix_fmt", "yuv420p10le", "-preset", "8",
           "-svtav1-params", "preset=7", "out.mkv"]
    result, _ = apply_cgroup_tune(
        cmd, src_width=1920, src_height=1080, pix_fmt="yuv420p", bit_depth=8,
        cgroup_vcpus=2, memory=dict(memory(), available_bytes=730 * ram.MIB),
        decisions=row,
    )
    assert row["ram_launch_tier"] == "BALANCED"
    assert "preset=7" in result[result.index("-svtav1-params") + 1]


@pytest.mark.parametrize("available,codec,fps,extra,tier,lp", [
    (639, "h264", 30, "", "BALANCED", 1),
    (640, "h264", 30, "", "BOOST", 2),
    (704, "hevc", 30, "", "BALANCED", 1),
    (704, "h264", 60, "", "BALANCED", 1),
    (704, "h264", 30, ":tune=0", "BALANCED", 1),
    (768, "h264", 60, "", "BOOST", 2),
])
def test_p9_fast_preset_lower_boost_floor_requires_exact_measured_path(available, codec, fps, extra, tier, lp):
    import shlex

    from bot.utils.preset_utils import BUILTIN_PRESETS

    cmd = shlex.split(BUILTIN_PRESETS["av1_railway720_fast"]["command"].format("in.mkv", "out.mkv"))
    cmd[cmd.index("-svtav1-params") + 1] += extra
    row = {}
    result, _ = apply_cgroup_tune(
        cmd, src_width=1920, src_height=1080, src_codec=codec, src_fps=fps,
        pix_fmt="yuv420p", bit_depth=8, cgroup_vcpus=2,
        memory=dict(memory(), available_bytes=available * ram.MIB), decisions=row,
    )
    assert row["ram_launch_tier"] == tier
    assert row["ram_lp"] == lp
    assert result[result.index("-crf") + 1] == "38"
    assert result[result.index("-preset") + 1] == "9"
    if tier == "BOOST":
        assert row["ram_minimum_bytes"] == (640 if fps == 30 else 768) * ram.MIB
