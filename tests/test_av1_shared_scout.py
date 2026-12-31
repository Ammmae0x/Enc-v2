"""Shared source PSNR scout only supplies rejection evidence."""
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import telemetry
from bot.utils.av1_shared_scout import (
    direct_source_shape,
    parse_shared_psnr_stats,
    quality_first_display_color_qualified,
    read_bounded_scout_stats,
    run_shared_psnr_scout,
    shared_psnr_scout_argv,
    shared_scout_decision,
    shared_scout_qualified,
)


SOURCE = {"width": 1280, "height": 720, "vcodec": "hevc", "pix_fmt": "yuv420p10le",
          "bit_depth": 10, "field_order": "progressive"}
REF = dict(SOURCE, vcodec="hevc")
AV1 = dict(SOURCE, vcodec="av1")


def pts(fps=24):
    return tuple(Decimal(i) / fps for i in range(4 * fps))


def stats(fps=24, cr=40.0):
    return "\n".join(
        f"n:{i + 1} mse_avg:12.0 psnr_y:40.00 psnr_u:40.00 psnr_v:{cr:.2f}"
        for i in range(4 * fps)
    )


def memory(available=512):
    return {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
            "effective_limit_bytes": 1024**3, "available_bytes": available * 1024**2}


def test_measurement_scope_and_exact_witness():
    p = pts()
    assert shared_scout_qualified(SOURCE, REF, AV1, 24, p, p, p)
    p25 = pts(25)
    assert shared_scout_qualified(SOURCE, REF, AV1, 25, p25, p25, p25)
    p60 = pts(60)
    assert shared_scout_qualified(SOURCE, REF, AV1, 60, p60, p60, p60)
    for src in (dict(SOURCE, width=1920, height=1080), dict(SOURCE, rotation=90),
                dict(SOURCE, field_order="tt"), dict(SOURCE, is_hdr=True),
                dict(SOURCE, video_streams=[{"sample_aspect_ratio": "4:3"}])):
        assert not shared_scout_qualified(src, REF, AV1, 24, p, p, p)
    assert not shared_scout_qualified(SOURCE, REF, AV1, 24, p, p, p[:-1])
    assert not shared_scout_qualified(SOURCE, REF, AV1, 24, p, p, (Decimal("NaN"),) + p[1:])
    assert not shared_scout_qualified(SOURCE, REF, dict(AV1, vcodec="h264"), 24, p, p, p)


@pytest.mark.parametrize("raw", [
    {"width": 1920}, {"codec_name": "h264"}, {"pix_fmt": "yuv420p"},
    {"bits_per_raw_sample": "8"}, {"color_transfer": "smpte2084"},
    {"side_data_list": [{"rotation": 90}]}, {"tags": {"rotate": "-90"}},
    {"disposition": {"attached_pic": 1}}, {"interlaced": True},
])
def test_shared_witness_rejects_raw_stream_contradictions(raw):
    p = pts()
    source = dict(SOURCE, video_streams=[raw])
    reference = dict(REF, video_streams=[raw])
    candidate = dict(AV1, video_streams=[raw])
    assert not shared_scout_qualified(source, REF, AV1, 24, p, p, p)
    assert not shared_scout_qualified(SOURCE, reference, AV1, 24, p, p, p)
    assert not shared_scout_qualified(SOURCE, REF, candidate, 24, p, p, p)
    assert not direct_source_shape(dict(source, video_streams=[{
        "field_order": "progressive", "sample_aspect_ratio": "1:1", **raw,
    }]), 24)


def test_shared_witness_retains_matching_or_optional_raw_metadata():
    p = pts()
    raw = {"width": 1280, "height": 720, "codec_name": "hevc",
           "pix_fmt": "yuv420p10le", "bits_per_raw_sample": "10",
           "field_order": "progressive", "sample_aspect_ratio": "1:1",
           "tags": {"rotate": "0"}, "disposition": {"attached_pic": 0}}
    source = dict(SOURCE, video_streams=[raw])
    candidate = dict(AV1, video_streams=[dict(raw, codec_name="av1")])
    assert direct_source_shape(source, 24)
    assert shared_scout_qualified(source, source, candidate, 24, p, p, p)
    assert shared_scout_qualified(SOURCE, REF, AV1, 24, p, p, p)


def test_argv_has_one_source_path_two_outputs_and_fixed_local_filters():
    command = shared_psnr_scout_argv("source one.mkv", "reference.mkv", "candidate.mkv")
    assert command.count("-i") == 3
    assert command.count("source one.mkv") == 1
    assert command.count("-protocol_whitelist") == 3
    assert command.count("file") == 3
    assert command.count("-xerror") == 1
    assert command[command.index("-filter_complex") + 1].count("hqdn3d") == 1
    assert "split=2[r1][r2]" in command[command.index("-filter_complex") + 1]
    prefiltered = shared_psnr_scout_argv("filtered.mkv", "ref.mkv", "av1.mkv", prefiltered=True)
    graph = prefiltered[prefiltered.index("-filter_complex") + 1]
    assert "hqdn3d" not in graph and "scale=" not in graph and "split=2[r1][r2]" in graph


def perfect_stats(fps=24):
    # Actual FFmpeg PSNR output for a constant gray, fully reconstructed plane.
    return "\n".join(
        f"n:{i + 1} mse_avg:0.00 mse_y:0.00 mse_u:0.00 mse_v:0.00 "
        "psnr_avg:inf psnr_y:inf psnr_u:inf psnr_v:inf"
        for i in range(4 * fps)
    )


def test_paired_perfect_planes_are_ties_not_missing_evidence():
    perfect = perfect_stats()
    result = shared_scout_decision(perfect, perfect, 24)
    assert result["status"] == "full_evidence_required"
    assert result["worst_second_psnr_delta"] == {"psnr_y": 0.0, "psnr_u": 0.0, "psnr_v": 0.0}


def test_perfect_planes_do_not_hide_finite_local_losses():
    perfect = perfect_stats().splitlines()
    ref = stats().splitlines()
    cand = stats(cr=39.86).splitlines()
    ref[:24] = perfect[:24]
    cand[:24] = perfect[:24]
    result = shared_scout_decision("\n".join(ref), "\n".join(cand), 24)
    assert result["status"] == "rejected"
    assert result["worst_second_psnr_delta"]["psnr_v"] < -0.05


@pytest.mark.parametrize("swap", [False, True])
def test_asymmetric_perfect_evidence_stays_inconclusive(swap):
    ref, cand = perfect_stats(), stats()
    if swap:
        ref, cand = cand, ref
    with pytest.raises(ValueError, match="Asymmetric perfect"):
        shared_scout_decision(ref, cand, 24)


def test_nonfinite_window_sum_cannot_supply_evidence():
    oversized = stats().replace("psnr_y:40.00", "psnr_y:" + "1" + "0" * 308)
    with pytest.raises(ValueError, match="Unqualified PSNR scout delta"):
        shared_scout_decision(stats(), oversized, 24)


def test_scout_cannot_admit_only_reject():
    assert shared_scout_decision(stats(), stats(), 24)["status"] == "full_evidence_required"
    assert shared_scout_decision(stats(), stats(cr=39.98), 24)["status"] == "full_evidence_required"
    assert shared_scout_decision(stats(), stats(cr=39.86), 24)["status"] == "rejected"


@pytest.mark.parametrize("bad", [
    stats().replace("n:2 ", "n:1 ", 1),
    stats().replace("psnr_v:40.00", "psnr_v:inf", 1),
    perfect_stats().replace("mse_v:0.00", "mse_v:1.00", 1),
    perfect_stats().replace("mse_v:0.00", "mse_v:0.00 mse_v:0.00", 1),
    perfect_stats().replace("psnr_v:inf", "psnr_v:" + "9" * 400, 1),
    "\n".join(stats().splitlines()[:-1]),
    stats().replace("psnr_u:40.00", "", 1),
])
def test_malformed_stats_cannot_qualify(bad):
    with pytest.raises(ValueError):
        parse_shared_psnr_stats(bad, 24)


@pytest.mark.asyncio
async def test_runner_reuses_source_and_bounds_memory(monkeypatch, tmp_path):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: memory())
    paths = [tmp_path / name for name in ("source.mkv", "reference.mkv", "candidate.mkv")]
    for path in paths:
        path.touch()

    async def fake_runner(argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        (cwd / "reference.psnr").write_text(stats(), encoding="utf-8")
        (cwd / "candidate.psnr").write_text(stats(cr=39.86), encoding="utf-8")
        assert argv.count(str(paths[0].resolve())) == 1
        assert kwargs["timeout"] == 20.0
        return 0, "", ""

    p = pts()
    run = AsyncMock(side_effect=fake_runner)
    result = await run_shared_psnr_scout(
        *paths, work_dir=tmp_path, source_profile=SOURCE,
        reference_profile=REF, candidate_profile=AV1,
        fps=24, source_pts=p, reference_pts=p, candidate_pts=p, runner=run,
    )
    assert result["status"] == "rejected"
    run.assert_awaited_once()
    assert not list(tmp_path.glob("shared-av1-scout-*"))

    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: memory(319))
    run.reset_mock()
    with pytest.raises(RuntimeError, match="Insufficient headroom"):
        await run_shared_psnr_scout(
            *paths, work_dir=tmp_path, source_profile=SOURCE,
            reference_profile=REF, candidate_profile=AV1,
            fps=24, source_pts=p, reference_pts=p, candidate_pts=p, runner=run,
        )
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_prefiltered_scout_rejects_non_lossless_source(tmp_path):
    p = pts(25)
    runner = AsyncMock()
    with pytest.raises(RuntimeError, match="lossless 10-bit"):
        await run_shared_psnr_scout(
            "source", "ref", "candidate", work_dir=tmp_path,
            source_profile=SOURCE, reference_profile=REF, candidate_profile=AV1,
            fps=25, source_pts=p, reference_pts=p, candidate_pts=p,
            runner=runner, prefiltered=True,
        )
    runner.assert_not_awaited()


def test_portrait_scout_only_verified_lossless_geometry():
    p = pts(30)
    source = dict(SOURCE, width=406, height=720, vcodec="ffv1",
                  video_streams=[{"sample_aspect_ratio": "405:406"}])
    ref = dict(REF, width=406, height=720, video_streams=[{"sample_aspect_ratio": "405:406"}])
    av1 = dict(AV1, width=406, height=720, video_streams=[{"sample_aspect_ratio": "405:406"}])
    assert shared_scout_qualified(source, ref, av1, 30, p, p, p)
    assert not shared_scout_qualified(dict(source, vcodec="h264"), ref, av1, 30, p, p, p)
    p25 = pts(25)
    assert not shared_scout_qualified(source, ref, av1, 25, p25, p25, p25)
    fractional = tuple(Decimal(i) * 1001 / 30000 for i in range(120))
    assert shared_scout_qualified(source, ref, av1, 30, fractional, fractional, fractional,
                                  cadence_rate=(30000, 1001))
    assert not shared_scout_qualified(dict(source, width=404), ref, av1, 30, p, p, p)
    assert not shared_scout_qualified(source, ref, dict(av1, video_streams=[{"sample_aspect_ratio": "1:1"}]), 30, p, p, p)


@pytest.mark.asyncio
async def test_portrait_scout_cannot_repeat_source_filter(tmp_path):
    p = pts(30)
    runner = AsyncMock()
    source = dict(SOURCE, width=406, height=720, vcodec="ffv1",
                  video_streams=[{"sample_aspect_ratio": "405:406"}])
    with pytest.raises(RuntimeError, match="prefiltered source"):
        await run_shared_psnr_scout(
            "source", "ref", "candidate", work_dir=tmp_path,
            source_profile=source, reference_profile=dict(REF, width=406, height=720, video_streams=[{"sample_aspect_ratio": "405:406"}]),
            candidate_profile=dict(AV1, width=406, height=720, video_streams=[{"sample_aspect_ratio": "405:406"}]),
            fps=30, source_pts=p, reference_pts=p, candidate_pts=p, runner=runner,
        )
    runner.assert_not_awaited()


@pytest.mark.parametrize("nominal", [24, 30, 60])
def test_shared_scout_uses_exact_fractional_clock(nominal):
    rate = (nominal * 1000, 1001)
    p = tuple(Decimal(i) * rate[1] / rate[0] for i in range(4 * nominal))
    assert shared_scout_qualified(SOURCE, REF, AV1, nominal, p, p, p, cadence_rate=rate)
    assert not shared_scout_qualified(SOURCE, REF, AV1, nominal, p, p, p)
    assert not shared_scout_qualified(SOURCE, REF, AV1, nominal, p, p, p, cadence_rate=(rate[0], 1000))
    changed = (p[0], p[1] + Decimal(".001"), *p[2:])
    assert not shared_scout_qualified(SOURCE, REF, AV1, nominal, p, p, changed, cadence_rate=rate)


def test_direct_source_seek_is_only_applied_to_reference_input():
    cmd = shared_psnr_scout_argv("original", "reference", "candidate", source_window_offset=9)
    assert cmd.count("-ss") == cmd.count("-t") == 1
    assert cmd[cmd.index("-ss"):cmd.index("-i") + 2] == ["-ss", "9", "-t", "4", "-i", "original"]


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, True, 1.5, 9])
async def test_direct_scout_rejects_unqualified_source(tmp_path, offset):
    p = pts()
    runner = AsyncMock()
    with pytest.raises(RuntimeError, match="Unqualified direct"):
        await run_shared_psnr_scout(
            "source", "reference", "candidate", work_dir=tmp_path, source_profile=SOURCE,
            reference_profile=REF, candidate_profile=AV1, fps=24, source_pts=p,
            reference_pts=p, candidate_pts=p, runner=runner, source_window_offset=offset)
    runner.assert_not_awaited()


def test_direct_source_family_and_cadence_pairs_are_exact():
    source = dict(SOURCE, video_streams=[{"field_order": "progressive", "sample_aspect_ratio": "1:1"}])
    h264 = dict(source, vcodec="h264", pix_fmt="yuv420p", bit_depth=8)
    assert direct_source_shape(source, 24)
    assert not direct_source_shape(source, 30)
    native480 = dict(source, width=854, height=480)
    assert direct_source_shape(native480, 24)
    assert not direct_source_shape(native480, 30)
    assert not direct_source_shape(dict(native480, width=852), 24)
    native480_hevc8 = dict(native480, pix_fmt="yuv420p", bit_depth=8)
    assert direct_source_shape(native480_hevc8, 24)
    assert not direct_source_shape(native480_hevc8, 30)
    assert not direct_source_shape(dict(native480_hevc8, video_streams=[]), 24)
    assert not direct_source_shape(dict(native480, video_streams=[]), 24)
    assert not direct_source_shape(dict(native480, video_streams=[{"field_order": "unknown", "sample_aspect_ratio": "1:1"}]), 24)
    assert not direct_source_shape(dict(native480, video_streams=[{"field_order": "progressive", "sample_aspect_ratio": "4:3"}]), 24)
    assert direct_source_shape(h264, 30)
    assert not direct_source_shape(h264, 24)
    native480_h264 = dict(h264, width=854, height=480)
    assert direct_source_shape(native480_h264, 24)
    assert not direct_source_shape(native480_h264, 25)
    assert not direct_source_shape(dict(native480_h264, width=852), 24)
    assert not direct_source_shape(dict(native480_h264, video_streams=[]), 24)
    assert not direct_source_shape(h264, 60)
    assert not direct_source_shape(dict(h264, video_streams=[]), 30)
    assert not direct_source_shape(dict(h264, video_streams=[{"field_order": "tt", "sample_aspect_ratio": "1:1"}]), 30)


@pytest.mark.asyncio
async def test_direct_h2648_30fps_scout_rejects_unverified_pts(tmp_path):
    h264 = dict(SOURCE, vcodec="h264", pix_fmt="yuv420p", bit_depth=8,
                video_streams=[{"field_order": "progressive", "sample_aspect_ratio": "1:1"}])
    p = pts(30)
    runner = AsyncMock()
    with pytest.raises(RuntimeError, match="verified aligned"):
        await run_shared_psnr_scout(
            "source", "reference", "candidate", work_dir=tmp_path, source_profile=h264,
            reference_profile=REF, candidate_profile=AV1, fps=30, source_pts=p,
            reference_pts=p[:-1], candidate_pts=p, runner=runner, source_window_offset=9)
    runner.assert_not_awaited()


@pytest.mark.parametrize("which", ["reference", "candidate", "both"])
def test_scout_rejects_unexpected_eight_bit_encoder_output(which):
    p = pts()
    source = dict(SOURCE, vcodec="h264", pix_fmt="yuv420p", bit_depth=8)
    # The original input can be 8-bit, but both measured encoder outputs
    # must remain 10-bit; promotion inside a PSNR filter cannot prove that.
    assert shared_scout_qualified(source, REF, AV1, 24, p, p, p)
    ref = dict(REF, pix_fmt="yuv420p", bit_depth=8) if which != "candidate" else REF
    av1 = dict(AV1, pix_fmt="yuv420p", bit_depth=8) if which != "reference" else AV1
    assert not shared_scout_qualified(source, ref, av1, 24, p, p, p)


@pytest.mark.asyncio
async def test_scout_does_not_launch_metrics_for_wrong_encoder_precision(tmp_path):
    p = pts()
    runner = AsyncMock()
    with pytest.raises(RuntimeError, match="verified aligned"):
        await run_shared_psnr_scout(
            "source", "reference", "candidate", work_dir=tmp_path,
            source_profile=SOURCE, reference_profile=REF,
            candidate_profile=dict(AV1, pix_fmt="yuv420p", bit_depth=8),
            fps=24, source_pts=p, reference_pts=p, candidate_pts=p, runner=runner,
        )
    runner.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("fps", "cadence", "portrait"), [
    (25, None, False), (30, None, False), (30, (30000, 1001), False),
    (25, None, True), (30, None, True), (30, (30000, 1001), True),
])
@pytest.mark.parametrize("verified,wrong_chroma", [(False, False), (True, True), (True, False)])
async def test_h264_prefilter_requires_verified_stage_and_measured_metadata(monkeypatch, tmp_path,
                                                                            verified, wrong_chroma, fps, cadence, portrait):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: memory())
    paths = [tmp_path / name for name in ("source.mkv", "reference.mkv", "candidate.mkv")]
    for path in paths:
        path.touch()

    width, sar = (406, "405:406") if portrait else (1280, "1:1")
    def metadata(codec, chroma):
        stream = {"width": width, "height": 720, "codec_name": codec, "pix_fmt": "yuv420p10le",
                  "field_order": "progressive", "sample_aspect_ratio": sar, "color_range": "tv"}
        if chroma is not None:
            stream["chroma_location"] = chroma
        return dict(SOURCE, width=width, height=720, vcodec=codec, video_streams=[stream])

    async def fake_runner(argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        (cwd / "reference.psnr").write_text(stats(fps), encoding="utf-8")
        (cwd / "candidate.psnr").write_text(stats(fps, cr=39.86), encoding="utf-8")
        return 0, "", ""

    run = AsyncMock(side_effect=fake_runner)
    p = pts(fps) if cadence is None else tuple(Decimal(i) * cadence[1] / cadence[0] for i in range(4 * fps))
    kwargs = dict(work_dir=tmp_path, source_profile=metadata("h264", "left"),
                  reference_profile=metadata("hevc", "left"),
                  candidate_profile=metadata("av1", "left" if wrong_chroma else None),
                  fps=fps, source_pts=p, reference_pts=p, candidate_pts=p, runner=run,
                  prefiltered=True, verified_h264_stage=verified, cadence_rate=cadence)
    if not verified or wrong_chroma:
        with pytest.raises(RuntimeError):
            await run_shared_psnr_scout(*paths, **kwargs)
        run.assert_not_awaited()
    else:
        report = await run_shared_psnr_scout(*paths, **kwargs)
        assert report["status"] == "rejected"
        run.assert_awaited_once()




def test_verified_portrait_needs_exact_sar_and_measured_clock():
    def metadata(codec, chroma, sar="405:406"):
        stream = {"width": 406, "height": 720, "codec_name": codec, "pix_fmt": "yuv420p10le",
                  "field_order": "progressive", "sample_aspect_ratio": sar, "color_range": "tv"}
        if chroma is not None:
            stream["chroma_location"] = chroma
        return dict(SOURCE, width=406, height=720, vcodec=codec, video_streams=[stream])
    source, ref, candidate = metadata("h264", "left"), metadata("hevc", "left"), metadata("av1", None)
    p = pts(30)
    assert shared_scout_qualified(source, ref, candidate, 30, p, p, p, verified_h264_stage=True)
    assert not shared_scout_qualified(source, ref, candidate, 30, p, p, p)
    assert not shared_scout_qualified(source, ref, metadata("av1", None, "1:1"), 30, p, p, p,
                                      verified_h264_stage=True)
    cadence = (30000, 1001)
    fractional = tuple(Decimal(i) * cadence[1] / cadence[0] for i in range(120))
    assert shared_scout_qualified(source, ref, candidate, 30, fractional, fractional, fractional,
                                  cadence_rate=cadence, verified_h264_stage=True)
    assert not shared_scout_qualified(source, ref, candidate, 30, p, p, p,
                                      cadence_rate=cadence, verified_h264_stage=True)
    assert not shared_scout_qualified(source, ref, candidate, 30, fractional, fractional[:-1], fractional,
                                      cadence_rate=cadence, verified_h264_stage=True)
    p25 = pts(25)
    assert shared_scout_qualified(source, ref, candidate, 25, p25, p25, p25, verified_h264_stage=True)
    assert not shared_scout_qualified(source, ref, candidate, 25, p25, p25[:-1], p25, verified_h264_stage=True)
    assert not shared_scout_qualified(source, ref, candidate, 25, p25, p25, p25)
    ffv1 = dict(source, vcodec="ffv1")
    assert not shared_scout_qualified(ffv1, ref, candidate, 25, p25, p25, p25)



@pytest.mark.parametrize("limit", [64 * 1024, 1024 * 1024])
def test_stats_reader_enforces_byte_cap_even_after_stale_stat(monkeypatch, tmp_path, limit):
    from bot.utils import av1_shared_scout as scout

    path = tmp_path / "stats"
    valid = "é" * (limit // 2)
    path.write_bytes(valid.encode("utf-8"))
    assert read_bounded_scout_stats(path, limit=limit) == valid
    path.write_bytes(b"x" * (limit + 4096))
    old_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **kw: (
        SimpleNamespace(st_size=1) if self == path else old_stat(self, *a, **kw)))
    real_reader = scout.read_size_limited_file
    calls = []

    def record(file, max_bytes, size_hint):
        data = real_reader(file, max_bytes, size_hint)
        calls.append((max_bytes, size_hint, len(data)))
        return data

    monkeypatch.setattr(scout, "read_size_limited_file", record)
    with pytest.raises(ValueError, match="Oversized AV1 scout stats"):
        read_bounded_scout_stats(path, limit=limit)
    assert calls == [(limit, 1, limit + 1)]
    path.write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        read_bounded_scout_stats(path, limit=limit)


@pytest.mark.asyncio
async def test_shared_scout_rejects_grown_stats_with_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: memory())
    paths = [tmp_path / name for name in ("source.mkv", "reference.mkv", "candidate.mkv")]
    for path in paths:
        path.touch()
    original_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **kw: (
        SimpleNamespace(st_size=1) if self.name == "reference.psnr" else original_stat(self, *a, **kw)))

    async def fake_runner(argv, **kwargs):
        cwd = Path(kwargs["cwd"])
        (cwd / "reference.psnr").write_bytes(b"x" * (64 * 1024 + 1))
        (cwd / "candidate.psnr").write_text(stats(), encoding="utf-8")
        return 0, "", ""

    p = pts()
    with pytest.raises(RuntimeError, match="evidence is incomplete"):
        await run_shared_psnr_scout(
            *paths, work_dir=tmp_path, source_profile=SOURCE, reference_profile=REF,
            candidate_profile=AV1, fps=24, source_pts=p, reference_pts=p, candidate_pts=p,
            runner=AsyncMock(side_effect=fake_runner))
    assert not list(tmp_path.glob("shared-av1-scout-*"))


@pytest.mark.parametrize(("needle", "replacement"), [
    ("n:1 ", "n:1 n:999 "),
    ("n:1 ", "n:1 n:bad "),
    ("n:1 ", "n:1 n: "),
    ("psnr_y:40.00", "psnr_y:bad psnr_y:40.00"),
    ("psnr_y:40.00", "psnr_y: psnr_y:40.00"),
])
def test_shared_scout_rejects_conflicting_or_malformed_duplicate_evidence(needle, replacement):
    valid = stats()
    malformed = valid.replace(needle, replacement, 1)
    assert malformed != valid
    with pytest.raises(ValueError):
        shared_scout_decision(valid, malformed, 24)


def test_direct_native720_hevc8_witness_requires_measured_metadata():
    raw = {"width": 1280, "height": 720, "codec_name": "hevc", "pix_fmt": "yuv420p",
           "field_order": "progressive", "sample_aspect_ratio": "1:1",
           "color_range": "tv", "chroma_location": "left"}
    source = dict(SOURCE, pix_fmt="yuv420p", bit_depth=8, video_streams=[raw])
    assert direct_source_shape(source, 30)
    assert not direct_source_shape(source, 24)
    for fault in ({"color_transfer": "bt709"}, {"color_range": "pc"},
                  {"chroma_location": "center"}, {"sample_aspect_ratio": "4:3"},
                  {"field_order": "unknown"}, {"pix_fmt": "yuv420p10le"}):
        assert not direct_source_shape(dict(source, video_streams=[dict(raw, **fault)]), 30)


def test_direct_native720_hevc8_only_all_three_bt709_tags_or_absent():
    raw = {"width": 1280, "height": 720, "codec_name": "hevc", "pix_fmt": "yuv420p",
           "field_order": "progressive", "sample_aspect_ratio": "1:1",
           "color_range": "tv", "chroma_location": "left",
           "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}
    source = dict(SOURCE, pix_fmt="yuv420p", bit_depth=8, video_streams=[raw])
    assert direct_source_shape(source, 30)
    assert not direct_source_shape(source, 24)
    for key in ("color_space", "color_transfer", "color_primaries"):
        assert not direct_source_shape(dict(source, video_streams=[dict(raw, **{key: None})]), 30)
        assert not direct_source_shape(dict(source, **{key: "bt2020"}), 30)
    for raw_change in ({"color_transfer": "arib-std-b67"}, {"color_space": "bt2020nc"},
                       {"color_range": "pc"}, {"chroma_location": "center"}, {"pix_fmt": "yuv420p10le"}):
        assert not direct_source_shape(dict(source, video_streams=[dict(raw, **raw_change)]), 30)


@pytest.mark.parametrize(("field", "a", "b"), [
    ("color_range", "tv", "pc"),
    ("color_space", "bt709", "smpte170m"),
    ("color_transfer", "bt709", "gamma22"),
    ("color_primaries", "bt709", "smpte170m"),
])
@pytest.mark.parametrize("where", ["candidate_raw", "source_raw", "raw_vs_flattened"])
def test_explicit_display_color_conflicts_cannot_supply_quality_evidence(field, a, b, where):
    p = pts()
    source, reference, candidate = (dict(x, video_streams=[{field: a}])
                                    for x in (SOURCE, REF, AV1))
    if where == "candidate_raw":
        candidate["video_streams"][0][field] = b
    elif where == "source_raw":
        source["video_streams"][0][field] = b
    else:
        candidate[field] = b
    assert not shared_scout_qualified(source, reference, candidate, 24, p, p, p)


@pytest.mark.parametrize("metadata", [
    {},
    {"color_range": "unknown", "color_space": "unspecified"},
    {"color_range": "tv", "color_space": "bt709", "color_transfer": "bt709",
     "color_primaries": "bt709"},
])
def test_missing_or_matching_display_color_keeps_existing_evidence(metadata):
    p = pts()
    a = dict(SOURCE, video_streams=[{"color_range": "tv", "color_space": "bt709",
                                    "color_transfer": "bt709", "color_primaries": "bt709"}])
    b = dict(REF, video_streams=[metadata])
    c = dict(AV1, video_streams=[metadata])
    assert shared_scout_qualified(a, b, c, 24, p, p, p)


@pytest.mark.asyncio
async def test_scout_does_not_launch_metrics_for_color_conflict(tmp_path):
    p = pts()
    runner = AsyncMock()
    source = dict(SOURCE, video_streams=[{"color_space": "bt709"}])
    reference = dict(REF, video_streams=[{"color_space": "bt709"}])
    candidate = dict(AV1, video_streams=[{"color_space": "smpte170m"}])
    with pytest.raises(RuntimeError, match="verified aligned"):
        await run_shared_psnr_scout(
            "source", "reference", "candidate", work_dir=tmp_path,
            source_profile=source, reference_profile=reference,
            candidate_profile=candidate, fps=24, source_pts=p,
            reference_pts=p, candidate_pts=p, runner=runner,
        )
    runner.assert_not_awaited()

@pytest.mark.parametrize(("field", "value"), [
    ("color_range", "tv"), ("color_space", "bt709"),
    ("color_transfer", "bt709"), ("color_primaries", "bt709"),
])
@pytest.mark.parametrize("missing", ["stage", "reference", "candidate"])
def test_quality_first_requires_known_source_color_to_survive(field, value, missing):
    original = {field: value}
    profiles = {part: {"video_streams": [{field: value}]}
                for part in ("stage", "reference", "candidate")}
    profiles[missing]["video_streams"][0][field] = "unknown"
    assert not quality_first_display_color_qualified(
        original, profiles["stage"], profiles["reference"], profiles["candidate"],
    )


def test_quality_first_declines_asymmetric_output_color_when_source_unknown():
    assert not quality_first_display_color_qualified({}, {}, {"color_space": "bt709"}, {})
    assert not quality_first_display_color_qualified({}, {}, {}, {"color_space": "bt709"})
    assert quality_first_display_color_qualified({}, {}, {}, {})
    assert quality_first_display_color_qualified(
        {}, {}, {"color_space": "bt709"}, {"video_streams": [{"color_space": "bt709"}]},
    )


def test_quality_first_stage_color_must_survive_and_explicit_conflicts_reject():
    known = {"color_range": "tv", "color_space": "bt709"}
    assert quality_first_display_color_qualified(known, known, known, known)
    assert not quality_first_display_color_qualified({}, known, {}, {})
    assert not quality_first_display_color_qualified(known, known, known, {"color_range": "pc"})
    assert not quality_first_display_color_qualified(
        known, known, known, dict(known, video_streams=[{"color_space": "smpte170m"}]),
    )
