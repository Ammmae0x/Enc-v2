"""AV1 disposable encodes need a verified geometry before allocating a codec."""
import shutil
import subprocess

import pytest

from bot.utils import media_sampling, sample_utils, telemetry
from bot.utils.av1_probe_admission import (
    av1_probe_memory_floor,
    prepare_av1_optional_probe,
    require_fresh_av1_probe_headroom,
)


MIB = 1024**2


def memory(avail=800, limit=1024):
    return {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
            "effective_limit_bytes": limit * MIB, "available_bytes": avail * MIB}


def cmd(src, out, *vf):
    return ["ffmpeg", "-i", str(src), "-c:v", "libsvtav1", "-preset", "8",
            "-crf", "40", "-pix_fmt", "yuv420p10le", "-svtav1-params",
            "lp=2:lookahead=10:tune=0", *vf, str(out)]


@pytest.mark.parametrize("shape,vf,floor", [
    ((1920, 1080), ["-vf", "scale=-2:720,hqdn3d=1.2:1.2:4:4"], 512),
    ((3840, 2160), ["-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"], 640),
    ((2160, 3840), ["-vf", "scale=-2:720,hqdn3d=1.2:1.2:4:4"], 640),
    ((1920, 1080), [], 768),
])
def test_optional_sample_floors_follow_output_and_source_geometry(shape, vf, floor):
    # Geometry-only cases use the verified conventional 8-bit decoder layout.
    profile = dict(width=shape[0], height=shape[1], pix_fmt="yuv420p", bit_depth=8)
    assert av1_probe_memory_floor(cmd("in", "out", *vf), profile) == floor * MIB


@pytest.mark.parametrize("shape", [(3840, 2160), (2160, 3840)])
def test_uhd_geometry_without_precision_requires_conservative_floor(shape):
    profile = dict(width=shape[0], height=shape[1])
    assert av1_probe_memory_floor(cmd("in", "out", "-vf", "scale=-2:720"), profile) == 768 * MIB


@pytest.mark.parametrize("shape,vf", [
    ((3840, 2160), []),
    ((2160, 3840), []),
    ((3840, 2160), ["-vf", "hqdn3d=1.2:1.2:4:4"]),
    ((3840, 2160), ["-vf", "crop=1280:720"]),
    ((3840, 2160), ["-filter_complex", "[0:v]scale=1280:720[v]"]),
    ((4096, 2160), ["-vf", "scale=-2:720"]),
    ((1920, 1080), ["-s:v", "3840x2160"]),
])
def test_unknown_or_unsafe_geometry_skips_optional_probe(shape, vf):
    with pytest.raises(RuntimeError, match="AV1 sample skipped"):
        av1_probe_memory_floor(cmd("in", "out", *vf),
                               dict(width=shape[0], height=shape[1]))


def real_neutral_fixture(tmp_path, size):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    path = tmp_path / (size + ".mp4")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"color=c=gray:s={size}:r=24", "-frames:v", "2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
                    "-pix_fmt", "yuv420p", str(path)], check=True,
                   capture_output=True, timeout=25)
    return path


@pytest.mark.asyncio
async def test_native_uhd_real_source_is_blocked_before_sample_launch(monkeypatch, tmp_path):
    source = real_neutral_fixture(tmp_path, "3840x2160")
    output = tmp_path / "sample.mkv"
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory())
        async def should_not_run(*args, **kwargs):
            pytest.fail("unsafe AV1 sample launched")
        patch.setattr(media_sampling, "run", should_not_run)
        with pytest.raises(RuntimeError, match="native/high-resolution"):
            await media_sampling.sample(cmd(source, output), str(output), str(output), 0, 1)


@pytest.mark.asyncio
async def test_real_scaled_source_probe_is_bounded_and_keeps_quality(monkeypatch, tmp_path):
    source = real_neutral_fixture(tmp_path, "1920x1080")
    original = cmd(source, tmp_path / "out.mkv", "-vf", "scale=-2:720,hqdn3d=1.2:1.2:4:4")
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(800))
        bounded, floor = await prepare_av1_optional_probe(original)
        assert floor == 512 * MIB
        assert bounded[bounded.index("-crf") + 1] == "40"
        assert bounded[bounded.index("-preset") + 1] == "8"
        assert bounded[bounded.index("-vf") + 1] == original[original.index("-vf") + 1]
        assert bounded[bounded.index("-svtav1-params") + 1] == "tune=0:lp=1:lookahead=8"
        assert bounded[-1] == original[-1]
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(500))
        with pytest.raises(RuntimeError, match="512 MiB required"):
            await require_fresh_av1_probe_headroom(floor)


@pytest.mark.asyncio
async def test_low_headroom_scaled_real_source_skips_sample(monkeypatch, tmp_path):
    source = real_neutral_fixture(tmp_path, "1920x1080")
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(400))
        with pytest.raises(RuntimeError, match="512 MiB required"):
            await prepare_av1_optional_probe(cmd(source, "out", "-vf", "scale=-2:720"))


@pytest.mark.asyncio
async def test_manual_crftest_rejects_unsafe_uhd_before_subprocess(monkeypatch, tmp_path):
    source = real_neutral_fixture(tmp_path, "2160x3840")
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory())
        async def should_not_run(*args, **kwargs):
            pytest.fail("unsafe CRF test launched")
        patch.setattr(sample_utils, "run_subprocess_exec", should_not_run)
        with pytest.raises(RuntimeError, match="native/high-resolution"):
            await sample_utils._run_crftest_encoder(cmd(source, tmp_path / "out.mkv"))


@pytest.mark.asyncio
async def test_large_and_non_av1_optional_commands_unchanged(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(limit=2048))
        original = cmd("in", "out")
        bounded, floor = await prepare_av1_optional_probe(original)
        assert bounded is original and floor is None
        x265 = ["ffmpeg", "-i", "in", "-c:v", "libx265", "out"]
        bounded, floor = await prepare_av1_optional_probe(x265)
        assert bounded is x265 and floor is None


@pytest.mark.parametrize("depth,pix_fmt", [(10, "yuv420p10le"), (None, "yuv420p10le"), (12, "yuv420p12le")])
def test_high_bit_depth_uhd_optional_probe_has_larger_margin(depth, pix_fmt):
    profile = dict(width=3840, height=2160, bit_depth=depth, pix_fmt=pix_fmt)
    assert av1_probe_memory_floor(
        cmd("in", "out", "-vf", "scale=-2:720"), profile,
    ) == 768 * MIB


@pytest.mark.asyncio
async def test_real_uhd_ten_bit_source_disposable_probe_checks_new_floor(monkeypatch, tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    source = tmp_path / "ten-bit.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "color=c=gray:s=3840x2160:r=24", "-frames:v", "2",
                    "-c:v", "ffv1", "-threads", "1", "-pix_fmt", "yuv420p10le", str(source)],
                   check=True, capture_output=True, timeout=25)
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory(750))
        with pytest.raises(RuntimeError, match="768 MiB required"):
            await prepare_av1_optional_probe(cmd(source, "out", "-vf", "scale=-2:720"))


@pytest.mark.asyncio
async def test_real_two_video_source_rejects_unbounded_disposable_mapping(monkeypatch, tmp_path):
    source = real_neutral_fixture(tmp_path, "1920x1080")
    dual = tmp_path / "two.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(source),
                    "-map", "0:V:0", "-map", "0:V:0", "-c", "copy", str(dual)],
                   check=True, capture_output=True, timeout=20)
    with monkeypatch.context() as patch:
        patch.setattr(telemetry, "read_container_memory", lambda **kw: memory())
        for maps in (["-map", "0:V"], ["-map", "0:V:0", "-map", "0:V:0"], []):
            with pytest.raises(RuntimeError, match="single-video output"):
                await prepare_av1_optional_probe(cmd(dual, "out", "-vf", "scale=-2:720", *maps))
        bounded, floor = await prepare_av1_optional_probe(
            cmd(dual, "out", "-vf", "scale=-2:720", "-map", "0:V:0?"),
        )
        assert floor == 512 * MIB
        assert "0:V:0?" in bounded


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,lookahead", [(2048, 0), (2048, 4), (1024, 4), (2048, 10)])
async def test_real_av1_sample_preserves_lower_lookahead(monkeypatch, tmp_path, limit, lookahead):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], check=True,
                              capture_output=True, text=True, timeout=10)
    if "libsvtav1" not in encoders.stdout:
        pytest.skip("SVT-AV1 unavailable on host")
    source = tmp_path / "neutral.mkv"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=240x136:rate=24:duration=1",
                    "-c:v", "libx264", "-threads", "1", str(source)],
                   check=True, capture_output=True, timeout=15)
    out = tmp_path / "sample.mkv"
    original = cmd(source, out)
    params = original.index("-svtav1-params") + 1
    original[params] = f"lp=2:lookahead={lookahead}:hierarchical-levels=3"
    snapshot = list(original)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **kw: memory(800, limit))
    monkeypatch.setattr(media_sampling, "read_container_memory", lambda **kw: memory(800, limit))
    calls = []
    real_run = media_sampling.run

    async def record(*args, **kw):
        calls.append(list(args))
        return await real_run(*args, **kw)

    monkeypatch.setattr(media_sampling, "run", record)
    rate = await media_sampling.sample(original, str(out), str(out), 0, 1)
    argv, = calls
    settings = argv[argv.index("-svtav1-params") + 1].split(":")
    assert [v for v in settings if v.startswith("lookahead=")] == [f"lookahead={min(lookahead, 8)}"]
    assert [v for v in settings if v.startswith("lp=")] == ["lp=1"]
    assert "hierarchical-levels=3" in settings
    assert original == snapshot and rate > 0 and out.stat().st_size > 0


@pytest.mark.parametrize("params,expected", [
    ("", "lp=1:lookahead=8"),
    ("lp=2:lookahead=10:hierarchical-levels=4", "hierarchical-levels=4:lp=1:lookahead=8"),
    ("lp=2:lookahead=0:lookahead=4:tune=0", "tune=0:lp=1:lookahead=0"),
    ("LP=2:LookAhead=4:hierarchical-levels=3", "hierarchical-levels=3:lp=1:lookahead=4"),
])
def test_shared_svt_probe_cap_is_idempotent(params, expected):
    from bot.workers.encoders.encode_cmd import bound_svtav1_probe_params

    assert bound_svtav1_probe_params(params) == expected
    assert bound_svtav1_probe_params(expected) == expected



@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["sampling", "crftest", "target_size"])
async def test_explicit_av1_admission_snapshot_drives_watcher(monkeypatch, tmp_path, route):
    """A general telemetry read can miss the limit even when raw admission sees it."""
    import asyncio
    from unittest.mock import AsyncMock

    from bot.utils import av1_probe_admission, os_utils, probe_memory, target_size

    source = tmp_path / "source.mkv"
    source.touch()
    output = tmp_path / "sample.mkv"
    calls = []
    completed = []
    freshly_approved = memory(800)

    def read_memory(**kwargs):
        if kwargs.get("require_explicit_limit"):
            calls.append("explicit")
            return freshly_approved if calls.count("explicit") == 1 else memory(127)
        calls.append("general")
        # Stale/less-specific snapshot: a host budget would disable the
        # small-cgroup watcher. After it starts polling, simulate pressure.
        return memory(127 if "explicit" in calls else 800, 2048)

    async def guarded_operation(*args, **kwargs):
        try:
            await asyncio.Event().wait()
            completed.append("finished")
            return 0, "", ""
        finally:
            completed.append("reaped")

    monkeypatch.setattr(telemetry, "read_container_memory", read_memory)
    monkeypatch.setattr(media_sampling,"read_container_memory",read_memory)
    monkeypatch.setattr(probe_memory, "_POLL_SECONDS", 0.001)
    monkeypatch.setattr(os_utils,"_helper_ffmpeg_threads",lambda: 2)
    monkeypatch.setattr(telemetry,"read_container_vcpus",lambda: 0)
    monkeypatch.setattr(av1_probe_admission,"prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda argv:(argv,512*MIB)))
    monkeypatch.setattr(media_sampling,"_run_probe_process",guarded_operation)
    monkeypatch.setattr(sample_utils,"run_subprocess_exec",guarded_operation)
    monkeypatch.setattr(target_size,"run_subprocess_exec",guarded_operation)
    if route == "sampling":
        work = media_sampling.run("-i",str(source),"-c:v","libsvtav1",str(output),
                                 encode_sample=True,av1_probe_floor=512*MIB)
    elif route == "crftest":
        work = sample_utils._run_crftest_encoder(cmd(source,output))
    else:
        work = target_size._run_probe_slices(str(source),["-c:v","libsvtav1"],
                       "-crf",[(0,1)],38,str(tmp_path),"test")
    with pytest.raises(probe_memory.ProbeHeadroomError,match="Insufficient headroom"):
        await asyncio.wait_for(work, timeout=2.0)
    assert completed == ["reaped"]
    assert "explicit" in calls
    assert sorted(p.name for p in tmp_path.iterdir()) == ["source.mkv"]


@pytest.mark.asyncio
async def test_fresh_av1_admission_returns_the_exact_checked_snapshot(monkeypatch):
    snapshot=memory(800)
    monkeypatch.setattr(telemetry,"read_container_memory",lambda **_:snapshot)
    assert await require_fresh_av1_probe_headroom(512*MIB) is snapshot
