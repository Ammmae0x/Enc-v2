"""Report-only retention window orchestrates guarded tools and strict decisions."""
import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

import pytest

from bot.utils import av1_resolution_preview as preview


def _profile(shape, codec, fmt):
    w, h = shape
    stream = dict(width=w, height=h, codec_name=codec, pix_fmt=fmt,
                  sample_aspect_ratio="1:1", color_space="bt709", color_range="tv",
                  color_transfer="bt709", color_primaries="bt709")
    return dict(width=w, height=h, vcodec=codec, pix_fmt=fmt, video_streams=[stream])


def _stats(candidate, secondary, fps=30):
    w, h = (1600, 900) if candidate else (1280, 720)
    key = (f"cambi_hrs_1080_cmxv_17_vlt_0.06_encbd_10_ench_{h}_encw_{w}" if secondary
           else f"cambi_encbd_10_ench_{h}_encw_{w}")
    frames = []
    for i in range(4 * fps):
        m = dict(vmaf=88 if candidate else 86, float_ssim=.99, psnr_y=35, psnr_cb=34, psnr_cr=33)
        m[key] = .2 if candidate else .3
        if not secondary:
            m.update(cambi_source=.1, cambi_full_reference=.1 if candidate else .2)
        frames.append(dict(frameNum=i, metrics=m))
    return {"frames": frames}


def _fake_tools(monkeypatch, tmp_path, *, failure=None, fps=30, source_profile="h264-8bit", container="mkv"):
    from bot.utils import av1_adaptive_preview as adaptive
    calls = []
    prepared = []
    pts = (tuple(Fraction(i, fps) for i in range(4 * fps)) if container == "mp4"
           else tuple(Decimal(round(i * 1000 / fps)) / 1000 for i in range(4 * fps)))
    hashes = tuple(hashlib.sha256(str(i).encode()).hexdigest() for i in range(4 * fps))
    expected_fps = fps
    expected_source = source_profile
    expected_container = container
    codec, fmt, _ = preview.retention_source_settings(source_profile, fps)

    @asynccontextmanager
    async def context(source, work_dir, start, *, runner, fps=30, source_profile="h264-8bit", container="mkv"):
        assert start == 16 and fps == expected_fps and source_profile == expected_source
        assert container == expected_container
        with tempfile.TemporaryDirectory(dir=tmp_path) as td:
            stage = Path(td) / f"stage.{container}"
            stage.write_bytes(b"stage")
            yield dict(stage=stage, stage_bytes=5, original_profile=_profile((1920, 1080), codec, fmt),
                       stage_profile=_profile((1920, 1080), "ffv1", fmt),
                       source_pts=pts, stage_pts=pts, source_frame_hashes=hashes, stage_frame_hashes=hashes)

    async def prepare(argv):
        prepared.append(argv)
        if failure == "admission":
            raise RuntimeError("headroom")
        return argv, 800 * 1024**2

    async def tool(argv, runner, **kwargs):
        calls.append((argv, kwargs))
        if "libx265" in argv:
            Path(argv[-1]).write_bytes(b"a" * 100)
        elif "libsvtav1" in argv:
            Path(argv[-1]).write_bytes(b"b" * (101 if failure == "size" else 95))
        else:
            if failure == "metric_timeout":
                raise TimeoutError("metric deadline")
            graph = argv[argv.index("-filter_complex") + 1]
            candidate = "candidate-retention" in graph
            secondary = "retention-vmaf1" in graph
            name = preview.retention_stats_name(candidate=candidate, secondary=secondary)
            data = _stats(candidate, secondary, fps)
            if failure == "weak_frame" and candidate:
                data["frames"][10]["metrics"]["vmaf"] = 80
            if failure == "truncated_stats":
                data["frames"].pop()
            path = Path(kwargs["cwd"]) / name
            path.write_text(json.dumps(data))
            if failure == "mutated_output":
                (Path(kwargs["cwd"]) / "reference.mkv").write_bytes(b"changed")
        return "", .5

    async def sample(path, runner, fps):
        assert fps == expected_fps
        candidate = path.name == f"candidate.{container}"
        p = _profile((1600, 900) if candidate else (1280, 720),
                     "av1" if candidate else "hevc", "yuv420p10le")
        if candidate and failure == "profile":
            p["width"] = 1280
        if candidate and failure == "color":
            p["video_streams"][0]["color_space"] = "smpte170m"
        return p, pts[:-1] if candidate and failure == "cadence" else pts

    if container == "mp4":
        async def clock_sample(path, runner, fps, *, source_profile):
            assert source_profile == expected_source
            return await sample(path, runner, fps)

        monkeypatch.setattr(preview, "mp4_clock_witness", clock_sample)

        async def packet_bytes(path, runner, *, fps, file_bytes, source_profile):
            assert source_profile == expected_source
            if failure == "packet":
                raise ValueError("packet proof")
            return file_bytes - 10

        monkeypatch.setattr(preview, "mp4_packet_bytes", packet_bytes)
    monkeypatch.setattr(preview, "verified_retention_stage", context)
    monkeypatch.setattr(adaptive, "_run_bounded", tool)
    monkeypatch.setattr(adaptive, "_sample_witness", sample)
    monkeypatch.setitem(sys.modules, "bot.utils.sample_utils", SimpleNamespace(run_subprocess_exec=None))
    monkeypatch.setitem(sys.modules, "bot.utils.av1_probe_admission",
                        SimpleNamespace(prepare_av1_optional_probe=prepare))
    return calls, prepared


@pytest.mark.parametrize("candidate", [False, True])
def test_exact_measured_bounded_encode_parameters(candidate):
    argv = preview.retention_encode_argv("stage.mkv", "output.mkv", candidate=candidate)
    assert "-n" in argv and "-y" not in argv and "-an" in argv
    assert argv[argv.index("-fs") + 1] == str(32 * 1024**2)
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert argv[argv.index("-fps_mode") + 1] == "passthrough"
    if candidate:
        assert "scale=1600:900:flags=lanczos" in argv
        assert "crf=43.75" in argv[argv.index("-svtav1-params") + 1]
        assert "luminance-qp-bias=10" in argv[argv.index("-svtav1-params") + 1]
    else:
        assert argv[argv.index("-crf") + 1] == "28"
        assert "rc-lookahead=12" in argv[argv.index("-x265-params") + 1]


@pytest.mark.parametrize(("failure", "status"), [(None, "full_sample_passed"),
                                                ("weak_frame", "rejected"), ("size", "rejected")])
def test_runner_decision_never_selects_codec(monkeypatch, tmp_path, failure, status):
    calls, prepared = _fake_tools(monkeypatch, tmp_path, failure=failure)
    result = asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16))
    assert result["status"] == status and result["report_only"] is True
    assert result["sample_seconds"] == 4
    assert result["candidate_profile"] == "q43.75" and result["candidate_crf"] == "43.75"
    assert result["metric_workers"] == 2
    assert [kw["floor"] for _, kw in calls] == [768, 800, 768, 768, 768, 768]
    assert [kw["timeout"] for _, kw in calls] == [40, 80, 35, 35, 35, 35]
    assert len(prepared) == 1
    assert not any(kw.get("strict_stderr", False) for _, kw in calls[:2])
    assert all(kw.get("strict_stderr", False) for _, kw in calls[2:])
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", ["admission", "profile", "cadence", "color", "truncated_stats", "mutated_output"])
def test_runner_fails_closed_and_cleans_up(monkeypatch, tmp_path, failure):
    calls, _ = _fake_tools(monkeypatch, tmp_path, failure=failure)
    with pytest.raises((RuntimeError, ValueError)):
        asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16))
    if failure == "admission":
        assert len(calls) == 1
    if failure in ("profile", "cadence", "color"):
        assert len(calls) == 2
    assert not list(tmp_path.iterdir())


def test_fixed_q40_and_one_metric_worker_preserve_the_stage_gates(monkeypatch, tmp_path):
    calls, prepared = _fake_tools(monkeypatch, tmp_path)
    result = asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16,
                                                          candidate_profile="q40", metric_workers=1))
    assert result["status"] == "full_sample_passed" and result["report_only"] is True
    assert result["candidate_profile"] == "q40" and result["candidate_crf"] == "40"
    assert result["metric_workers"] == 1
    reference, reference_kw = calls[0]
    candidate, candidate_kw = calls[1]
    assert reference[reference.index("-crf") + 1] == "28"
    assert candidate[candidate.index("-svtav1-params") + 1].startswith("crf=40:")
    assert candidate_kw["floor"] == 800 and candidate_kw["timeout"] == 80
    assert reference_kw["floor"] == 768 and reference_kw["timeout"] == 40
    assert len(prepared) == 1
    for argv, kw in calls[2:]:
        graph = argv[argv.index("-filter_complex") + 1]
        assert "n_threads=1:" in graph and ":n_subsample=1:" in graph
        assert kw["floor"] == 768 and kw["timeout"] == 55
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("options", [{"candidate_profile": "q39"}, {"metric_workers": True}, {"metric_workers": 3}])
def test_unknown_retention_recipe_refused_before_acquisition(monkeypatch, tmp_path, options):
    calls, prepared = _fake_tools(monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16, **options))
    assert not calls and not prepared


def test_opt_in_25fps_observed_reference_stays_report_only(monkeypatch, tmp_path):
    calls, prepared = _fake_tools(monkeypatch, tmp_path, fps=25)
    result = asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16,
                                                          fps=25, reference_profile="q26-la14"))
    assert result["report_only"] and result["status"] == "full_sample_passed"
    assert result["fps"] == 25 and result["sample_frames"] == 100
    assert result["reference_profile"] == "q26-la14" and result["reference_crf"] == "26"
    assert result["reference_lookahead"] == 14 and result["reference_filter_threads"] == 2
    reference, ref_kw = calls[0]
    candidate, cand_kw = calls[1]
    assert reference[reference.index("-crf") + 1] == "26"
    assert "rc-lookahead=14" in reference[reference.index("-x265-params") + 1]
    assert reference[reference.index("-filter_threads") + 1] == "2"
    assert reference[reference.index("-g") + 1] == candidate[candidate.index("-g") + 1] == "100"
    assert ref_kw["floor"] == 768 and ref_kw["timeout"] == 40
    assert cand_kw["floor"] == 800 and cand_kw["timeout"] == 80
    assert len(prepared) == 1
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("options", [{"fps": 24}, {"fps": True}, {"fps": "25"}, {"reference_profile": "live"}])
def test_invalid_cadence_or_reference_refused_before_acquisition(monkeypatch, tmp_path, options):
    calls, prepared = _fake_tools(monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16, **options))
    assert not calls and not prepared


def test_opt_in_hevc10_24fps_runner_keeps_all_gates(monkeypatch, tmp_path):
    calls, prepared = _fake_tools(monkeypatch, tmp_path, fps=24, source_profile="hevc10")
    report = asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16,
                         fps=24, source_profile="hevc10", reference_profile="q26-la14",
                         metric_workers=1))
    assert report["status"] == "full_sample_passed" and report["report_only"]
    assert report["sample_frames"] == 96 and report["source_profile"] == "hevc10"
    assert all(argv[argv.index("-g") + 1] == "96" for argv, _ in calls[:2])
    assert [kw["floor"] for _, kw in calls] == [768, 800, 768, 768, 768, 768]
    assert len(prepared) == 1 and not list(tmp_path.iterdir())


def test_one_metric_worker_still_fails_closed_on_deadline(monkeypatch, tmp_path):
    calls, _ = _fake_tools(monkeypatch, tmp_path, failure="metric_timeout")
    with pytest.raises(TimeoutError, match="metric deadline"):
        asyncio.run(preview.run_av1_resolution_window("source.mkv", tmp_path, 16, metric_workers=1))
    assert [kw["timeout"] for _, kw in calls] == [40, 80, 55]
    assert calls[-1][1]["floor"] == 768
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", [None, "packet", "cadence", "color"])
def test_mp4_report_only_path_and_cleanup(monkeypatch, tmp_path, failure):
    calls, prepared = _fake_tools(monkeypatch, tmp_path, failure=failure, container="mp4")
    work = preview.run_av1_resolution_window("source.mp4", tmp_path, 16, container="mp4", metric_workers=1)
    if failure:
        with pytest.raises(ValueError):
            asyncio.run(work)
    else:
        result = asyncio.run(work)
        assert result["container"] == "mp4" and result["report_only"] is True
        assert result["packet_size_status"] == "passed"
        assert result["reference_packet_bytes"] == 90 and result["candidate_packet_bytes"] == 85
        assert result["status"] == "full_sample_passed"
        assert [kw["timeout"] for _, kw in calls] == [40, 80, 55, 55, 55, 55]
    for argv, kw in calls[:2]:
        assert argv[-3:-1] == ["-f", "mp4"] and "-video_track_timescale" in argv
        assert argv[argv.index("-video_track_timescale") + 1] == "90000"
        assert kw["floor"] >= 768
    assert not list(tmp_path.iterdir())


def test_hevc10_mp4_explicit_report_keeps_both_size_gates(monkeypatch, tmp_path):
    calls, _ = _fake_tools(monkeypatch, tmp_path, fps=24, source_profile="hevc10", container="mp4")
    report = asyncio.run(preview.run_av1_resolution_window("source.mp4", tmp_path, 16, fps=24,
                                                          source_profile="hevc10", container="mp4", metric_workers=1))
    assert report["status"] == "full_sample_passed" and report["packet_size_status"] == "passed"
    assert report["container"] == "mp4" and report["sample_frames"] == 96
    assert all(argv[-3:-1] == ["-f", "mp4"] for argv, _ in calls[:2])
    assert [kw["timeout"] for _, kw in calls] == [40, 80, 55, 55, 55, 55]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("workers", [1, 2])
def test_q385_explicit_native25_mp4_keeps_admission_deadlines_and_packet_gate(monkeypatch, tmp_path, workers):
    calls, prepared = _fake_tools(monkeypatch, tmp_path, fps=25, container="mp4")
    r = asyncio.run(preview.run_av1_resolution_window(
        "source.mp4", tmp_path, 16, candidate_profile="q38.5", fps=25,
        reference_profile="q26-la14", container="mp4", metric_workers=workers))
    assert r["report_only"] is True and r["status"] == "full_sample_passed"
    assert r["candidate_profile"] == "q38.5" and r["candidate_crf"] == "38.5"
    assert r["sample_frames"] == 100 and r["packet_size_status"] == "passed"
    assert r["reference_packet_bytes"] == 90 and r["candidate_packet_bytes"] == 85
    ref, cand = calls[0][0], calls[1][0]
    assert ref[ref.index("-crf") + 1] == "26"
    assert cand[cand.index("-svtav1-params") + 1].startswith("crf=38.5:")
    baseline = preview.retention_encode_argv("stage.mp4", "sample.mp4", candidate=True,
        candidate_profile="q40", fps=25, reference_profile="q26-la14", container="mp4")
    selected = preview.retention_encode_argv("stage.mp4", "sample.mp4", candidate=True,
        candidate_profile="q38.5", fps=25, reference_profile="q26-la14", container="mp4")
    assert selected == [x.replace("crf=40:", "crf=38.5:", 1) if x.startswith("crf=40:") else x for x in baseline]
    assert r["metric_workers"] == workers
    assert [kw["timeout"] for _, kw in calls] == [40, 80] + [55 if workers == 1 else 35] * 4
    assert all(f"n_threads={workers}:" in argv[argv.index("-filter_complex") + 1] for argv, _ in calls[2:])
    assert [kw["floor"] for _, kw in calls] == [768, 800, 768, 768, 768, 768]
    assert len(prepared) == 1 and not list(tmp_path.iterdir())


@pytest.mark.parametrize("options", [
    {"fps": 30, "container": "mp4", "reference_profile": "q26-la14"},
    {"fps": 25, "container": "mkv", "reference_profile": "q26-la14"},
    {"fps": 25, "container": "mp4", "reference_profile": "q28-la12"},
    {"fps": 24, "container": "mp4", "source_profile": "hevc10", "reference_profile": "q26-la14"},
])
def test_q385_wrong_scope_refused_before_acquisition(monkeypatch, tmp_path, options):
    calls, prepared = _fake_tools(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="Q38.5 retention requires"):
        asyncio.run(preview.run_av1_resolution_window(
            "source.mp4", tmp_path, 16, candidate_profile="q38.5", **options))
    with pytest.raises(ValueError, match="Q38.5 retention requires"):
        preview.retention_encode_argv("stage.mp4", "candidate.mp4", candidate=True,
                                      candidate_profile="q38.5", **options)
    assert not calls and not prepared
