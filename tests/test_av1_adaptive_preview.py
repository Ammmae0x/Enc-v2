"""Report-only adaptive preview: conservative qualification and cleanup."""
import asyncio
import json
from decimal import Decimal
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import av1_adaptive_preview as preview
from bot.utils import av1_probe_admission, media_timing
from bot.workers.handlers import media_tools, media_trim


def profile(**changes):
    return {"width": 1280, "height": 720, "vcodec": "hevc", "pix_fmt": "yuv420p10le",
            "fps": 24, "duration": 60, **changes}


def _mock_sample_profile(path, base):
    """Generic witnesses should model the codec/precision of the output."""
    name = Path(path).name
    if name not in ("reference.mkv", "candidate.mkv"):
        return base
    codec = "hevc" if name == "reference.mkv" else "av1"
    result = dict(base, vcodec=codec, pix_fmt="yuv420p10le")
    if "bit_depth" in result:
        result["bit_depth"] = 10
    streams = base.get("video_streams")
    if isinstance(streams, list) and streams and isinstance(streams[0], dict):
        stream = dict(streams[0], codec_name=codec, pix_fmt="yuv420p10le")
        if "bits_per_raw_sample" in stream:
            stream["bits_per_raw_sample"] = "10"
        result["video_streams"] = [stream, *streams[1:]]
    return result


async def _mock_packet_witness(path, *_args, file_bytes, **_kwargs):
    """Only existing synthetic file/quality orchestration tests use this stand-in."""
    assert Path(path).stat().st_size == file_bytes
    return max(1, file_bytes - 2)


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, 36), ({"fps": 30}, 38), ({"fps": 25}, 38), ({"fps": 60}, 42),
    ({"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 25}, 38),
    ({"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 60}, None),
    ({"width": 1080, "height": 1920, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 30}, 38),
    ({"width": 1080, "height": 1920, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 25}, None),
    ({"width": 1080, "height": 1920, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 30, "rotation": 90}, None),
    ({"width": 720, "height": 1280, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 30}, None),
    ({"width": 406, "height": 720, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 30}, None),
    ({"height": 480, "width": 854, "vcodec": "h264", "pix_fmt": "yuv420p", "fps": 30}, 42),
    ({"width": 1920, "height": 1080}, None), ({"fps": 23.976}, None),
    ({"is_hdr": True}, None), ({"interlaced": True}, None), ({"vcodec": "av1"}, None),
])
def test_preview_only_measured_families(changes, expected):
    recipe = preview.preview_recipe(profile(**changes))
    assert (None if recipe is None else recipe["av1_crf"]) == expected


@pytest.mark.parametrize("raw", [
    {"width": 1920}, {"codec_name": "h264"}, {"pix_fmt": "yuv420p"},
    {"bits_per_raw_sample": "8"}, {"color_transfer": "arib-std-b67"},
    {"side_data_list": [{"rotation": 90}]}, {"disposition": {"attached_pic": 1}},
    {"interlaced": True},
])
def test_preview_rejects_explicit_raw_source_conflicts(raw):
    assert preview.preview_recipe(profile(video_streams=[raw])) is None


def test_preview_shape_projection_keeps_consistent_actual_hd_dimensions():
    raw = {"width": 1920, "height": 1080, "codec_name": "h264", "pix_fmt": "yuv420p",
           "bits_per_raw_sample": "8", "field_order": "progressive", "sample_aspect_ratio": "1:1"}
    source = profile(width=1920, height=1080, vcodec="h264", pix_fmt="yuv420p", fps=30,
                     video_streams=[raw])
    recipe = preview.preview_recipe(source)
    assert recipe is not None and recipe["prefiltered"]
    assert preview.preview_recipe(dict(source, video_streams=[dict(raw, width=1280)])) is None


@pytest.mark.parametrize("duration", [0, 8, float("nan"), float("inf"), None])
def test_invalid_span(duration):
    assert preview.preview_offsets(duration) == []


def test_offsets_distinct():
    offsets = preview.preview_offsets(60)
    assert offsets == [9, 30, 51]
    assert all(b - a >= 4 for a, b in zip(offsets, offsets[1:]))


@pytest.mark.asyncio
@pytest.mark.parametrize(("size", "status", "reason"), [
    (11, "rejected", "sample_size"), (9, "rejected", "local_psnr"),
])
async def test_early_rejection_cleans_workspaces(monkeypatch, tmp_path, size, status, reason):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)

    async def bounded(argv, *_args, **_kwargs):
        output = Path(argv[-1])
        amount = size if output.name == "candidate.mkv" else 10
        output.write_bytes(b"x" * amount)
        return "", 1.0 if output.name == "candidate.mkv" else 2.0

    point = (0, 1, 2)
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(
        preview, "_sample_witness",
        AsyncMock(side_effect=lambda path, *_a, **_kw: (_mock_sample_profile(path, profile()), point)),
    )
    scout = AsyncMock(return_value={"status": "rejected"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=profile()),
    )
    assert (report["status"], report["reason"]) == (status, reason)
    assert len(report["findings"]) == 1
    assert list(workspace.iterdir()) == []
    assert scout.await_count == (0 if size > 10 else 1)
    assert "active encoder and preset were not changed" in preview.format_av1_adaptive_preview(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["reference.mkv", "candidate.mkv"])
@pytest.mark.parametrize("fault", ["codec", "precision", "geometry", "raw"])
async def test_unqualified_output_never_supplies_size_or_speed_evidence(monkeypatch, tmp_path, which, fault):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))

    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    launches = []

    async def bounded(argv, *_args, **_kwargs):
        out = Path(argv[-1])
        launches.append(out.name)
        out.write_bytes(b"x" * (12 if out.name == "candidate.mkv" else 10))
        return "", 1.0 if out.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        name = Path(path).name
        p = _mock_sample_profile(path, profile())
        if name == which:
            if fault == "codec":
                p["vcodec"] = "h264"
            elif fault == "precision":
                p["pix_fmt"] = "yuv420p"
            elif fault == "geometry":
                p["width"] = 854
            else:
                p["video_streams"] = [{"width": 3840}]
        return p, (0, 1, 2)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock()
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    result = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=profile()),
    )
    assert (result["status"], result["reason"]) == ("inconclusive", "sample_alignment")
    assert not result["findings"]
    assert launches.count("candidate.mkv") == int(which == "candidate.mkv")
    scout.assert_not_awaited()
    assert not list(workspace.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(("args", "full", "reference", "quality_first", "grain_trial", "path_args"), [
    ("adaptive", False, 26, False, False, []),
    ("adaptive --full", True, 26, False, False, []),
    ("adaptive --reference 28", False, 28, False, False, []),
    ('adaptive --reference 28 --full "neutral sample.mkv"', True, 28, False, False, ["neutral sample.mkv"]),
    ("adaptive --full --reference 26", True, 26, False, False, []),
    ("adaptive --reference 28 -- --neutral.mkv", False, 28, False, False, ["--neutral.mkv"]),
    ("adaptive --quality-first", True, 26, True, False, []),
    ("adaptive --quality-first --reference 28", True, 28, True, False, []),
    ("adaptive --full --quality-first -- --video.mkv", True, 26, True, False, ["--video.mkv"]),
    ("adaptive --grain-trial --quality-first --reference 26", True, 26, True, True, []),
])
async def test_adaptive_command_has_no_apply_or_persist(monkeypatch, args, full, reference, quality_first, grain_trial, path_args):
    active = Mock(side_effect=AssertionError("preview cannot read active template"))
    monkeypatch.setattr(media_tools, "_get_active_ffmpeg_template", active)
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=SimpleNamespace(id=2)))
    monkeypatch.setattr(media_tools, "_acquire_media_source",
                        AsyncMock(return_value=("neutral-source", "neutral", None, None)))
    monkeypatch.setattr(media_tools, "edit_message", edit := AsyncMock())
    monkeypatch.setattr(media_tools, "async_rmtree", cleanup := AsyncMock())
    monkeypatch.setattr(media_tools, "ui_button", lambda label, data, style: data)
    monkeypatch.setattr(media_trim, "persist_override", persist := AsyncMock())
    run = AsyncMock(return_value={"status": "inconclusive", "reason": "preview_unavailable"})
    monkeypatch.setattr(preview, "run_av1_adaptive_preview", run)
    await media_trim.crftest_cmd(SimpleNamespace(id=1), args, None)
    run.assert_awaited_once()
    assert run.await_args.kwargs["full"] is full
    assert run.await_args.kwargs["reference_crf"] == reference
    assert run.await_args.kwargs["quality_first"] is quality_first
    assert run.await_args.kwargs.get("grain_trial", False) is grain_trial
    assert media_tools._acquire_media_source.await_args.args[1] == path_args
    assert edit.await_args.kwargs["buttons"] == [["crfd"]]
    active.assert_not_called()
    persist.assert_not_awaited()
    cleanup.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("fps", [24, 25, 30, 60])
@pytest.mark.parametrize("irregular", [False, True])
async def test_extraction_preserves_source_cadence(monkeypatch, tmp_path, fps, irregular):
    """Default FFV1 extraction used to wash timing jitter off the source PTS."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required")
    src = tmp_path / "source.mkv"
    sample = tmp_path / "sample.mkv"
    filt = "settb=1/1000"
    if irregular:
        filt += ",setpts='PTS+if(eq(mod(N,4),1),7,0)'"
    args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=160x90:r={fps}:d=6",
            "-vf", filt, "-fps_mode", "passthrough", "-enc_time_base", "1/1000",
            "-c:v", "ffv1", "-threads", "1", "-an", str(src)]
    await asyncio.to_thread(subprocess.run, args, check=True, timeout=20, capture_output=True)
    argv = preview._extract_argv(src, sample, "yuv420p", 1.0)
    await asyncio.to_thread(subprocess.run, argv, check=True, timeout=20, capture_output=True)

    async def bounded(argv, *_args, **_kwargs):
        p = await asyncio.to_thread(subprocess.run, argv, check=True, timeout=15, capture_output=True, text=True)
        assert not p.stderr
        return p.stdout, 0.1

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    if irregular:
        with pytest.raises(RuntimeError, match="sample witness failed"):
            await preview._sample_witness(sample, AsyncMock(), fps)
    else:
        _, pts = await preview._sample_witness(sample, AsyncMock(), fps)
        assert len(pts) == 4 * fps


def test_prefiltered_1080p_recipe_filters_once():
    recipe = preview.preview_recipe(profile(width=1920, height=1080, vcodec="h264", pix_fmt="yuv420p", fps=25))
    assert recipe["prefiltered"]
    argv = preview._extract_argv("hd", "sample", "yuv420p", 1, prefiltered=True)
    assert argv.count("-vf") == 1 and argv[argv.index("-pix_fmt") + 1] == "yuv420p10le"
    assert argv[argv.index("-enc_time_base") + 1] == "demux"
    for av1 in (True, False):
        args = preview._encode_argv("sample", "encoded", recipe, av1=av1)
        assert "-vf" not in args
        assert args[args.index("-g") + 1] == "100"
    assert not preview.preview_recipe(profile())["prefiltered"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("before_scout", "scout_calls"), [(1.0, 0), (0.001, 1)])
async def test_nonpositive_projected_net_stops_remaining_preview_windows(monkeypatch, tmp_path, before_scout, scout_calls):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 16))

    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)

    async def bounded(argv, *_args, **_kwargs):
        output = Path(argv[-1])
        output.write_bytes(b"x" * (9 if output.name == "candidate.mkv" else 10))
        return "", 1.0 if output.name == "candidate.mkv" else 1.001

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(
        preview, "_sample_witness",
        AsyncMock(side_effect=lambda path, *_a, **_kw: (_mock_sample_profile(path, profile()), (0, 1, 2))),
    )
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    # Do not patch the global time module used by asyncio; substitute only
    # the preview's module binding. First-window best possible projection is
    # 0.004 seconds, so 1 second elapsed is enough to disprove a positive net.
    clock = SimpleNamespace(monotonic=Mock(side_effect=[0.0, before_scout, 1.0, 1.0]))
    monkeypatch.setattr(preview, "time", clock)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=profile(duration=16)),
    )
    assert (report["status"], report["reason"]) == ("rejected", "probe_overhead")
    assert report["observed_projected_net_saving_seconds"] < 0
    assert len(report["findings"]) == 1
    assert scout.await_count == scout_calls
    assert list(workspace.iterdir()) == []


def test_portrait_projection_is_exact_and_prefilter_only():
    src = profile(width=1080, height=1920, vcodec="h264", pix_fmt="yuv420p", fps=30)
    assert preview._preview_source_shape(src) == ((406, 720), True)
    recipe = preview.preview_recipe(src)
    assert recipe["prefiltered"] and recipe["gop"] == 120
    assert preview._preview_source_shape(dict(src, width=1078)) == (None, False)
    assert preview._preview_source_shape(dict(src, width=1080.0)) == (None, False)
    assert preview._preview_source_shape(dict(src, video_streams=[{"sample_aspect_ratio": "4:3"}])) == (None, False)


@pytest.mark.parametrize("nominal", [24, 30, 60])
def test_exact_rational_cadence_requires_matching_metadata(nominal):
    value = nominal * 1000 / 1001
    rate = f"{nominal * 1000}/1001"
    src = profile(fps=value, r_frame_rate=rate, avg_frame_rate=rate)
    recipe = preview.preview_recipe(src)
    assert recipe["fps"] == nominal and recipe["cadence_rate"] == (nominal * 1000, 1001)
    assert preview.preview_recipe(dict(src, avg_frame_rate=f"{nominal}/1")) is None
    assert preview.preview_recipe(dict(src, r_frame_rate=None)) is None
    if nominal == 30:
        for width, height in ((1920, 1080), (1080, 1920)):
            hd = dict(src, width=width, height=height, vcodec="h264", pix_fmt="yuv420p")
            assert preview.preview_recipe(hd)["cadence_rate"] == (30000, 1001)
            assert preview.preview_recipe(hd)["prefiltered"]
    for av1 in (True, False):
        argv = preview._encode_argv("sample", "result", recipe, av1=av1)
        assert argv[argv.index("-fps_mode") + 1] == "passthrough"
        assert argv[argv.index("-enc_time_base") + 1] == "demux"


@pytest.mark.asyncio
@pytest.mark.parametrize("irregular", [False, True])
async def test_real_fractional_cadence_witness(monkeypatch, tmp_path, irregular):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required")
    src = tmp_path / "source.mkv"
    sample = tmp_path / "sample.mkv"
    filt = "settb=1/1000"
    if irregular:
        filt += ",setpts='PTS+if(eq(mod(N,4),1),7,0)'"
    args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=60000/1001:d=6",
            "-vf", filt, "-fps_mode", "passthrough", "-enc_time_base", "1/1000",
            "-c:v", "ffv1", "-threads", "1", "-an", str(src)]
    await asyncio.to_thread(subprocess.run, args, check=True, timeout=20, capture_output=True)
    argv = preview._extract_argv(src, sample, "yuv420p", 1.0)
    await asyncio.to_thread(subprocess.run, argv, check=True, timeout=20, capture_output=True)

    async def bounded(argv, *_args, **_kwargs):
        result = await asyncio.to_thread(subprocess.run, argv, check=True, timeout=15, capture_output=True, text=True)
        assert not result.stderr
        return result.stdout, 0.1

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    if irregular:
        with pytest.raises(RuntimeError, match="sample witness failed"):
            await preview._sample_witness(sample, AsyncMock(), 60, cadence_rate=(60000, 1001))
    else:
        _, pts = await preview._sample_witness(sample, AsyncMock(), 60, cadence_rate=(60000, 1001))
        assert len(pts) == 240
        assert all(abs(p - Decimal(i) * 1001 / 60000) <= Decimal(".001") for i, p in enumerate(pts))


def packet_rows(offset, fps, size=100):
    return [{"pts_time": str(Decimal(offset) + Decimal(i) / fps), "size": str(size)}
            for i in range(4 * fps)]


def test_packet_proxy_checks_complete_regular_window():
    rows = packet_rows(22, 24)
    assert preview._packet_window_bytes(json.dumps({"packets": rows[::-1]}), 22, 24) == 9600
    with pytest.raises(ValueError, match="Incomplete"):
        preview._packet_window_bytes(json.dumps({"packets": rows[:-1]}), 22, 24)
    changed = list(rows)
    changed[1] = dict(changed[0])
    with pytest.raises(ValueError, match="cadence"):
        preview._packet_window_bytes(json.dumps({"packets": changed}), 22, 24)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_packet_proxy_orders_existing_offsets_or_falls_back(monkeypatch, invalid):
    offsets = [6, 22, 38]
    calls = []
    async def bounded(argv, *_args, **kwargs):
        interval = argv[argv.index("-read_intervals") + 1]
        offset = int(interval.split("%")[0])
        calls.append(offset)
        assert kwargs["timeout"] == 2 and kwargs["max_stdout"] == 131072
        assert argv[argv.index("-protocol_whitelist") + 1] == "file"
        rows = packet_rows(offset, 24, {6: 100, 22: 20, 38: 101}[offset])
        if invalid and offset == 22:
            rows.pop()
        return json.dumps({"packets": rows}), .02
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    recipe = preview.preview_recipe(profile())
    result = await preview._order_preview_offsets(
        "sample", offsets, recipe, {"format": {"start_time": "0.000000"}}, 0, 45, AsyncMock(),
    )
    assert result == (offsets if invalid else [22, 38, 6])
    assert calls == ([6, 22] if invalid else offsets)
    calls.clear()
    assert await preview._order_preview_offsets(
        "sample", offsets, recipe, {"format": {"start_time": "1.000000"}}, 1, 45, AsyncMock(),
    ) == offsets
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize(("fidelity", "expected", "count"), [
    ("rejected", "rejected", 1),
    ("full_sample_passed", "full_sample_evidence", 3),
])
async def test_full_preview_gates_all_samples_without_admitting(monkeypatch, tmp_path, fidelity, expected, count):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 120))

    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)

    async def bounded(argv, *_args, **_kwargs):
        output = Path(argv[-1])
        output.write_bytes(b"x" * (9 if output.name == "candidate.mkv" else 10))
        return "", 1.0 if output.name == "candidate.mkv" else 2.0

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(
        preview, "_sample_witness",
        AsyncMock(side_effect=lambda path, *_a, **_kw: (_mock_sample_profile(path, profile()), (0, 1, 2))),
    )
    monkeypatch.setattr(preview, "run_shared_psnr_scout", AsyncMock(return_value={"status": "full_evidence_required"}))
    full_run = AsyncMock(return_value={"status": fidelity, "weak_frames": int(fidelity == "rejected")})
    monkeypatch.setattr(preview, "_full_quality_window", full_run)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=profile(duration=120)), full=True,
    )
    assert report["status"] == expected
    assert full_run.await_count == count
    assert len(report["findings"]) == count
    assert not list(workspace.iterdir())
    assert "active encoder and preset were not changed" in preview.format_av1_adaptive_preview(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [False, True])
async def test_busy_media_tool_cannot_extend_preview_deadline(monkeypatch, tmp_path, full):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    semaphore = asyncio.Semaphore(0)
    from bot.utils import sample_utils

    monkeypatch.setattr(sample_utils, "get_media_tool_semaphore", lambda: semaphore)
    monkeypatch.setattr(preview, "_QUICK_PREVIEW_TIMEOUT_SECONDS", .025)
    monkeypatch.setattr(preview, "_FULL_PREVIEW_TIMEOUT_SECONDS", .025)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    runner = AsyncMock()
    async with asyncio.timeout(1):
        result = await preview.run_av1_adaptive_preview(
            source, workspace, runner=runner, probe_profile=AsyncMock(return_value=profile()), full=full,
        )
    assert (result["status"], result["reason"]) == ("inconclusive", "preview_deadline")
    runner.assert_not_awaited()
    assert semaphore.locked()
    assert not list(workspace.glob("av1-preview-*"))
    assert not result["findings"]


def direct_profile(**changes):
    return profile(format={"start_time": "0.000000"},
                   video_streams=[{"field_order": "progressive", "sample_aspect_ratio": "1:1"}],
                   **changes)


def test_native480p24_hevc10_candidate_preserves_measured_recipe():
    source = direct_profile(width=854, height=480)
    recipe = preview.preview_recipe(source)
    assert recipe["av1_crf"] == 32.5
    assert recipe["av1_preset"] == 7 and recipe["av1_tune"] == 1 and recipe["av1_qpc"] == 2
    candidate = preview._encode_argv("source", "candidate", recipe, av1=True)
    assert candidate[candidate.index("-preset") + 1] == "7"
    assert "-crf" not in candidate
    assert candidate[candidate.index("-svtav1-params") + 1] == (
        "crf=32.5:lp=1:lookahead=8:hierarchical-levels=4:tune=1:qp-scale-compress-strength=2"
    )
    reference = preview._encode_argv("source", "reference", recipe, av1=False)
    assert reference[reference.index("-crf") + 1] == "26"
    assert "SVT P7 CRF32.5, Tune 1, QPC 2" in preview.format_av1_adaptive_preview({"recipe": recipe})
    for changed in (
        dict(source, width=852),
        dict(source, fps=30),
        dict(source, vcodec="h264", pix_fmt="yuv420p"),
        dict(source, video_streams=[]),
        dict(source, video_streams=[{"field_order": "unknown", "sample_aspect_ratio": "1:1"}]),
    ):
        other = preview.preview_recipe(changed)
        assert other is None or other.get("av1_preset", 9) == 9


def test_direct_preview_scope():
    p = direct_profile()
    recipe = preview.preview_recipe(p)
    assert preview._direct_preview_source(p, recipe, 0, 60)
    assert preview._direct_preview_source(p, recipe, 0, 60, full=True)
    assert not preview._direct_preview_source(p, recipe, 1, 60)
    assert not preview._direct_preview_source(p, recipe, 0, 44)
    for changed in (dict(p, format={"start_time": "1"}),
                    dict(p, video_streams=[]),
                    dict(p, video_streams=[{"field_order": "unknown", "sample_aspect_ratio": "1:1"}]),
                    dict(p, pix_fmt="yuv420p"), dict(p, width=852, height=480)):
        assert not preview._direct_preview_source(changed, recipe, 0, 60)


@pytest.mark.asyncio
async def test_direct_witness_absolute_origin(monkeypatch):
    frames = [{"best_effort_timestamp_time": str(Decimal(i) / 24)} for i in range(120, 264)]
    stream = {"width": 1280, "height": 720, "codec_name": "hevc", "pix_fmt": "yuv420p10le",
              "field_order": "progressive", "sample_aspect_ratio": "1:1"}
    bounded = AsyncMock(return_value=(json.dumps({"streams": [stream], "frames": frames}), 1))
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    p, points = await preview._sample_witness("local", AsyncMock(), 24, window_offset=6)
    assert preview.direct_source_shape(p, 24)
    assert len(points) == 96 and points[0] == 0
    assert "6%11" in bounded.await_args.args[0]
    frames.pop(24)
    bounded.return_value = (json.dumps({"streams": [stream], "frames": frames}), 1)
    with pytest.raises(RuntimeError, match="witness failed"):
        await preview._sample_witness("local", AsyncMock(), 24, window_offset=6)


@pytest.mark.asyncio
@pytest.mark.parametrize(("width", "height"), [(1280, 720), (854, 480)])
@pytest.mark.parametrize("direct_fails", [False, True])
async def test_direct_preview_only_stages_on_failed_witness(monkeypatch, tmp_path, direct_fails, width, height):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    p = direct_profile(width=width, height=height)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    commands = []
    async def bounded(argv, *_args, **_kwargs):
        commands.append(argv)
        out = Path(argv[-1])
        out.write_bytes(b"x" * (9 if out.name == "candidate.mkv" else 10))
        return "", 1.0 if out.name == "candidate.mkv" else 2.0
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    async def witness(path, *_args, **kwargs):
        if path == source and direct_fails:
            raise RuntimeError("bad witness")
        return _mock_sample_profile(path, p), (0, 1, 2)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "rejected"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p))
    assert report["reason"] == "local_psnr"
    assert report["findings"][0]["direct_source"] is not direct_fails
    assert len(commands) == (3 if direct_fails else 2)
    assert scout.await_args.kwargs["source_window_offset"] == (None if direct_fails else 9)
    if not direct_fails:
        for cmd in commands:
            assert cmd[cmd.index("-ss") + 1] == "9"
            assert cmd[cmd.index("-i") + 1] == str(source)
            assert cmd[cmd.index("-t") + 1] == "4"
    assert not list(workspace.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(("width", "height"), [(1280, 720), (854, 480)])
@pytest.mark.parametrize("direct_fails", [False, True])
async def test_full_preview_passes_same_direct_window_to_full_metrics(monkeypatch, tmp_path, direct_fails, width, height):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    p = direct_profile(width=width, height=height)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    async def bounded(argv, *_args, **_kwargs):
        out = Path(argv[-1])
        out.write_bytes(b"x" * (9 if out.name == "candidate.mkv" else 10))
        return "", 1.0 if out.name == "candidate.mkv" else 2.0
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    async def witness(path, *_args, **kwargs):
        if path == source and direct_fails:
            raise RuntimeError("bad witness")
        return _mock_sample_profile(path, p), (0, 1, 2)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full = AsyncMock(return_value={"status": "rejected", "weak_frames": 1})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p), full=True)
    assert report["reason"] == "local_full_quality"
    assert report["findings"][0]["direct_source"] is not direct_fails
    expected = None if direct_fails else 9
    assert scout.await_args.kwargs["source_window_offset"] == expected
    assert full.await_args.kwargs["window_offset"] == expected
    assert not list(workspace.iterdir())


def test_h2648_720p30_direct_preview_is_quick_only():
    p = direct_profile(vcodec="h264", pix_fmt="yuv420p", fps=30)
    recipe = preview.preview_recipe(p)
    assert preview._direct_preview_source(p, recipe, 0, 60)
    assert not preview._direct_preview_source(p, recipe, 0, 60, full=True)
    assert not preview._direct_preview_source(p, recipe, 1, 60)
    assert not preview._direct_preview_source(p, recipe, 0, 44)
    assert not preview._direct_preview_source(dict(p, pix_fmt="yuv420p10le"), recipe, 0, 60)
    assert not preview._direct_preview_source(dict(p, vcodec="hevc"), recipe, 0, 60)
    assert not preview._direct_preview_source(dict(p, width=854, height=480), recipe, 0, 60)
    assert not preview._direct_preview_source(p, dict(recipe, cadence_rate=(30000, 1001)), 0, 60)
    assert not preview._direct_preview_source(p, dict(recipe, fps=24), 0, 60)


@pytest.mark.asyncio
async def test_h2648_direct_witness_proves_120_frames(monkeypatch):
    frames = [{"best_effort_timestamp_time": str(Decimal(i) / 30)} for i in range(150, 330)]
    stream = {"width": 1280, "height": 720, "codec_name": "h264", "pix_fmt": "yuv420p",
              "field_order": "progressive", "sample_aspect_ratio": "1:1"}
    bounded = AsyncMock(return_value=(json.dumps({"streams": [stream], "frames": frames}), 1))
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    p, points = await preview._sample_witness("local", AsyncMock(), 30, window_offset=6)
    assert preview.direct_source_shape(p, 30)
    assert not preview.direct_source_shape(p, 24)
    assert len(points) == 120 and points[0] == 0
    assert "6%11" in bounded.await_args.args[0]
    frames.pop(30)
    bounded.return_value = (json.dumps({"streams": [stream], "frames": frames}), 1)
    with pytest.raises(RuntimeError, match="witness failed"):
        await preview._sample_witness("local", AsyncMock(), 30, window_offset=6)


@pytest.mark.asyncio
@pytest.mark.parametrize(("full", "direct_fails"), [(False, False), (False, True), (True, False)])
async def test_h264_quick_direct_fallback_and_full_staging(monkeypatch, tmp_path, full, direct_fails):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    p = direct_profile(vcodec="h264", pix_fmt="yuv420p", fps=30)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    commands = []
    async def bounded(argv, *_args, **_kwargs):
        commands.append(argv)
        out = Path(argv[-1])
        out.write_bytes(b"x" * (9 if out.name == "candidate.mkv" else 10))
        return "", 1.0 if out.name == "candidate.mkv" else 2.0
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    async def witness(path, *_args, **kwargs):
        if path == source and direct_fails:
            raise RuntimeError("bad witness")
        return _mock_sample_profile(path, p), (0, 1, 2)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "rejected"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p), full=full)
    direct = not full and not direct_fails
    assert report["reason"] == "local_psnr"
    assert report["findings"][0]["direct_source"] is direct
    assert len(commands) == (2 if direct else 3)
    assert scout.await_args.kwargs["source_window_offset"] == (9 if direct else None)
    assert not list(workspace.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(("phase", "full", "staged"), [
    ("before_candidate", False, False),
    ("during_prepare", False, False),
    ("during_scout", False, False),
    ("during_full", True, False),
    ("replace_inode", False, False),
    ("disappear", False, False),
    ("before_candidate", True, True),
    ("timeout_after_mutation", False, False),
    ("timeout_stable", False, False),
    ("stable", False, False),
])
async def test_preview_discards_evidence_if_source_changes(monkeypatch, tmp_path, phase, full, staged):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutralA")
    workspace = tmp_path / "work"
    p = direct_profile(vcodec="h264", pix_fmt="yuv420p", fps=30) if staged else direct_profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    async def prepare(cmd):
        if phase == "during_prepare":
            change_file()
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    def change_file():
        source.write_bytes(b"neutralB")  # same bytes length, different source data
    launched = []
    async def bounded(argv, *_args, **_kwargs):
        out = Path(argv[-1])
        launched.append(out.name)
        out.write_bytes(b"x" * (9 if out.name == "candidate.mkv" else 10))
        if out.name == "reference.mkv":
            if phase == "before_candidate":
                change_file()
            elif phase == "replace_inode":
                replacement = tmp_path / "replacement"
                replacement.write_bytes(b"neutralA")
                replacement.replace(source)
            elif phase == "disappear":
                source.unlink()
        return "", 1.0 if out.name == "candidate.mkv" else 2.0
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(
        preview, "_sample_witness",
        AsyncMock(side_effect=lambda path, *_a, **_kw: (_mock_sample_profile(path, p), (0, 1, 2))),
    )
    async def scout(*args, **kwargs):
        if phase in ("during_scout", "timeout_after_mutation"):
            change_file()
        if phase in ("timeout_after_mutation", "timeout_stable"):
            raise TimeoutError("controlled media-tool timeout")
        return {"status": "full_evidence_required" if full else "rejected"}
    async def quality(*args, **kwargs):
        if phase == "during_full":
            change_file()
        return {"status": "rejected", "weak_frames": 1}
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", quality)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p), full=full)
    if phase in ("stable", "timeout_stable"):
        assert report["reason"] == ("local_psnr" if phase == "stable" else "preview_deadline")
        assert len(report["findings"]) == 1
    else:
        assert (report["status"], report["reason"]) == ("inconclusive", "source_changed")
        assert report["findings"] == []
        assert "measurements discarded" in preview.format_av1_adaptive_preview(report)
    if phase in ("before_candidate", "during_prepare", "replace_inode", "disappear"):
        assert "candidate.mkv" not in launched
    assert not list(workspace.iterdir())


def verified_hd_source():
    stream = {"width": 1920, "height": 1080, "codec_name": "h264",
              "pix_fmt": "yuv420p", "field_order": "progressive",
              "sample_aspect_ratio": "1:1", "color_range": "tv", "chroma_location": "left",
              "r_frame_rate": "30/1", "avg_frame_rate": "30/1", "disposition": {"attached_pic": 0}}
    return profile(width=1920, height=1080, vcodec="h264", pix_fmt="yuv420p",
                   fps=30, r_frame_rate="30/1", avg_frame_rate="30/1",
                   video_streams=[stream], format={"start_time": "0.000000"})


def test_verified_hd_recipe_preserves_existing_encoder_quality():
    source = verified_hd_source()
    recipe = preview.preview_recipe(source)
    assert recipe["verified_h264_stage"] and recipe["prefiltered"] and recipe["av1_crf"] == 38
    for av1 in (True, False):
        argv = preview._encode_argv("source", "output", recipe, av1=av1)
        assert argv[argv.index("-vf") + 1] == "setparams=chroma_location=unspecified"
        assert argv[argv.index("-chroma_sample_location") + 1] == "unspecified"
        assert argv[argv.index("-pix_fmt") + 1] == "yuv420p10le"
    source["video_streams"][0]["color_primaries"] = "bt709"
    fallback = preview.preview_recipe(source)
    assert fallback["prefiltered"] and not fallback.get("verified_h264_stage")
    assert "-vf" not in preview._encode_argv("stage", "output", fallback, av1=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("fps", "cadence", "portrait"), [
    (25, None, False), (30, None, False), (30, (30000, 1001), False),
    (25, None, True), (30, None, True), (30, (30000, 1001), True),
])
@pytest.mark.parametrize("fault", ["none", "pixel", "missing_row", "stage_metadata", "output_metadata", "cancel"])
async def test_verified_hd_stage_witness_before_any_candidate_evidence(monkeypatch, tmp_path, fault, fps, cadence,
                                                                      portrait):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 120))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[18, 60, 102]))

    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    num, den = cadence or (fps, 1)
    seconds = tuple(Decimal(round(i * 1000 * den / num)) / 1000 for i in range(fps * 4))
    src_profile = verified_hd_source()
    rate = f"{num}/{den}"
    src_profile.update(fps=num / den, r_frame_rate=rate, avg_frame_rate=rate)
    src_profile["video_streams"][0].update(r_frame_rate=rate, avg_frame_rate=rate)
    width = 406 if portrait else 1280
    sar = "405:406" if portrait else "1:1"
    if portrait:
        src_profile.update(width=1080, height=1920)
        src_profile["video_streams"][0].update(width=1080, height=1920)

    def witness_text(changed=False, missing=False):
        rows = ["#hash: SHA256", "#tb 0: 1/1000", "#media_type 0: video",
                "#codec_id 0: rawvideo", f"#dimensions 0: {width}x720", f"#sar 0: {sar.replace(':', '/')}"]
        for i in range(fps * 4 - (1 if missing else 0)):
            pts = round(i * 1000 * den / num)
            digest = ("b" if changed and i == 57 else "a") * 64
            rows.append(f"0, {pts}, {pts}, {round(1000 * den / num)}, {width * 720 * 3}, {digest}")
        return "\n".join(rows)

    launches = []
    async def bounded(argv, *_args, **_kwargs):
        output = Path(argv[-1])
        if "framehash" in argv:
            if "libx264" in argv:
                (output.parent / "source.mkv").write_bytes(b"stage")
                output.write_text(witness_text(), encoding="ascii")
            else:
                if fault == "cancel":
                    raise asyncio.CancelledError
                output.write_text(witness_text(changed=fault == "pixel", missing=fault == "missing_row"),
                                  encoding="ascii")
        else:
            launches.append(output.name)
            output.write_bytes(b"x" * (9 if output.name == "candidate.mkv" else 10))
        return "", 1.0 if output.name == "candidate.mkv" else 2.0

    def sample_profile(codec, chroma):
        stream = {"width": width, "height": 720, "codec_name": codec, "pix_fmt": "yuv420p10le",
                  "field_order": "progressive", "sample_aspect_ratio": sar, "color_range": "tv"}
        if chroma is not None:
            stream["chroma_location"] = chroma
        return profile(width=width, height=720, vcodec=codec, video_streams=[stream])

    async def witness(path, *_args, **_kw):
        if Path(path).name == "source.mkv":
            return sample_profile("h264", "center" if fault == "stage_metadata" else "left"), seconds
        if Path(path).name == "reference.mkv":
            return sample_profile("hevc", "left"), seconds
        return sample_profile("av1", "left" if fault == "output_metadata" else None), seconds

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "rejected"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    if fault == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await preview.run_av1_adaptive_preview(
                source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=src_profile),
            )
        assert not launches and not list(workspace.iterdir())
        scout.assert_not_awaited()
        return
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=src_profile),
    )
    if fault == "none":
        assert report["reason"] == "local_psnr"
        assert scout.await_args.kwargs["verified_h264_stage"] is True
        assert len(report["findings"]) == 1
    else:
        assert report["reason"] == "stage_verification"
        assert not report["findings"]
        scout.assert_not_awaited()
        if fault != "output_metadata":
            assert not launches
    assert list(workspace.iterdir()) == []

def test_verified_stage_filter_memory_geometry_remains_exact():
    source = profile()
    cmd = ["ffmpeg", "-i", "sample.mkv", "-vf", "setparams=chroma_location=unspecified",
           "-c:v", "libsvtav1", "output.mkv"]
    assert av1_probe_admission._sample_geometry(cmd, source) == (1280, 720, 1280, 720)
    cmd[cmd.index("-vf") + 1] = "setparams=chroma_location=center"
    assert av1_probe_admission._sample_geometry(cmd, source) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "staged", "direct_fallback"])
async def test_preview_aborts_stale_source_before_reference_or_fallback(monkeypatch, tmp_path, mode):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutralA")
    workspace = tmp_path / "work"
    p = direct_profile(vcodec="h264", pix_fmt="yuv420p", fps=30) if mode == "staged" else direct_profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare := AsyncMock())
    launched = []
    async def bounded(argv, *_args, **_kwargs):
        out = Path(argv[-1])
        launched.append(out.name)
        out.write_bytes(b"x" * 10)
        return "", 2.0
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    async def witness(path, *_args, **_kwargs):
        source.write_bytes(b"neutralB")
        if mode == "direct_fallback":
            raise RuntimeError("controlled failed direct witness")
        return _mock_sample_profile(path, p), (0, 1, 2)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock()
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p),
        full=mode == "staged",
    )
    assert (report["status"], report["reason"]) == ("inconclusive", "source_changed")
    assert not report["findings"]
    assert launched == (["source.mkv"] if mode == "staged" else [])
    prepare.assert_not_awaited()
    scout.assert_not_awaited()
    assert not list(workspace.iterdir())


def test_verified_hd_25fps_recipe_keeps_reference_and_duration():
    source = verified_hd_source()
    source.update(fps=25, r_frame_rate="25/1", avg_frame_rate="25/1")
    source["video_streams"][0].update(r_frame_rate="25/1", avg_frame_rate="25/1")
    recipe = preview.preview_recipe(source)
    assert recipe["verified_h264_stage"] and recipe["gop"] == 100
    assert recipe["reference_crf"] == 26 and recipe["av1_crf"] == 38
    for av1 in (True, False):
        argv = preview._encode_argv("source", "result", recipe, av1=av1)
        assert argv[argv.index("-g") + 1] == "100"


def test_verified_hd_fractional_recipe_preserves_exact_timestamps():
    source = verified_hd_source()
    rate = "30000/1001"
    source.update(fps=30000 / 1001, r_frame_rate=rate, avg_frame_rate=rate)
    source["video_streams"][0].update(r_frame_rate=rate, avg_frame_rate=rate)
    recipe = preview.preview_recipe(source)
    assert recipe["verified_h264_stage"] and recipe["cadence_rate"] == (30000, 1001)
    assert recipe["gop"] == 120 and recipe["reference_crf"] == 26 and recipe["av1_crf"] == 38
    for av1 in (True, False):
        argv = preview._encode_argv("source", "result", recipe, av1=av1)
        assert argv[argv.index("-fps_mode") + 1] == "passthrough"
        assert argv[argv.index("-enc_time_base") + 1] == "demux"


def test_verified_portrait_recipe_requires_exact_fractional_clock():
    source = verified_hd_source()
    source.update(width=1080, height=1920)
    source["video_streams"][0].update(width=1080, height=1920)
    recipe = preview.preview_recipe(source)
    assert recipe["verified_h264_stage"] and recipe["prefiltered"] and recipe["gop"] == 120
    rate = "30000/1001"
    source.update(fps=30000 / 1001, r_frame_rate=rate, avg_frame_rate=rate)
    source["video_streams"][0].update(r_frame_rate=rate, avg_frame_rate=rate)
    recipe = preview.preview_recipe(source)
    assert recipe["prefiltered"] and recipe["verified_h264_stage"]
    assert recipe["cadence_rate"] == (30000, 1001) and recipe["gop"] == 120
    source["video_streams"][0]["avg_frame_rate"] = "30/1"
    fallback = preview.preview_recipe(source)
    assert fallback["prefiltered"] and not fallback.get("verified_h264_stage")


@pytest.mark.asyncio
async def test_full_quality_reader_rejects_grown_reference_before_candidate(monkeypatch, tmp_path):
    original_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *args, **kwargs: (
        SimpleNamespace(st_size=1) if self.name == "reference-vmaf.json"
        else original_stat(self, *args, **kwargs)))

    async def write_oversized(argv, runner, **kwargs):
        (Path(kwargs["cwd"]) / "reference-vmaf.json").write_bytes(b"x" * (preview.MAX_FULL_STATS_BYTES + 1))
        return "", 1.0

    bounded = AsyncMock(side_effect=write_oversized)
    decision = Mock(side_effect=AssertionError("Incomplete quality evidence must not decide"))
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "full_scout_decision", decision)
    with pytest.raises(ValueError, match="Oversized AV1 scout stats"):
        await preview._full_quality_window("source", "reference", "candidate", tmp_path,
                                           {"prefiltered": True, "fps": 30}, AsyncMock())
    bounded.assert_awaited_once()
    decision.assert_not_called()


def portrait_25_source():
    source = verified_hd_source()
    source.update(width=1080, height=1920, fps=25, r_frame_rate="25/1", avg_frame_rate="25/1")
    source["video_streams"][0].update(width=1080, height=1920, r_frame_rate="25/1", avg_frame_rate="25/1")
    return source


def test_verified_portrait_25_requires_exact_primary_metadata():
    source = portrait_25_source()
    recipe = preview.preview_recipe(source)
    assert recipe["verified_h264_stage"] and recipe["prefiltered"] and recipe["gop"] == 100
    assert recipe["reference_crf"] == 26 and recipe["av1_crf"] == 38
    assert recipe["cadence_rate"] is None
    source["video_streams"][0]["avg_frame_rate"] = "30/1"
    assert preview.preview_recipe(source) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "format_start"), [(1, "0.000000"), (0, "1.000000"), (0, None)])
async def test_portrait_25_never_falls_back_to_unmeasured_origin(monkeypatch, tmp_path, start, format_start):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    profile = portrait_25_source()
    profile["format"] = {"start_time": format_start}
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (start, 60))
    bounded = AsyncMock(side_effect=AssertionError("Must not allocate an unmeasured stage"))
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    report = await preview.run_av1_adaptive_preview(source, workspace, runner=AsyncMock(),
                                                     probe_profile=AsyncMock(return_value=profile))
    assert report["reason"] == "unmatched_source" and not workspace.exists()
    bounded.assert_not_awaited()


def test_long_portrait_p8_proposal_keeps_short_quick_fractional_and_landscape_unchanged():
    source = verified_hd_source()
    source.update(width=1080, height=1920)
    source["video_streams"][0].update(width=1080, height=1920)
    original = preview.preview_recipe(source)
    proposal = preview._long_portrait_full_proposal(source, original, 600, full=True)
    assert proposal is not original
    assert original["av1_crf"] == 38 and "av1_preset" not in original
    assert proposal == dict(original, av1_crf=38.25, av1_preset=8, av1_tune=4, av1_qpc=0)
    argv = preview._encode_argv("source", "result", proposal, av1=True)
    assert argv[argv.index("-preset") + 1] == "8"
    params = argv[argv.index("-svtav1-params") + 1].split(":")
    assert "crf=38.25" in params and "tune=4" in params and "qp-scale-compress-strength=0" in params
    for duration in (599.999, float("nan"), float("inf")):
        assert preview._long_portrait_full_proposal(source, original, duration, full=True) is original
    assert preview._long_portrait_full_proposal(source, original, 600, full=False) is original
    unverified = dict(original)
    unverified.pop("verified_h264_stage")
    assert preview._long_portrait_full_proposal(source, unverified, 600, full=True) is unverified
    fractional = dict(original, cadence_rate=(30000, 1001))
    assert preview._long_portrait_full_proposal(source, fractional, 600, full=True) is fractional
    portrait25 = dict(original, fps=25)
    assert preview._long_portrait_full_proposal(source, portrait25, 600, full=True) is portrait25
    assert preview._long_portrait_full_proposal(verified_hd_source(), original, 600, full=True) is original


@pytest.mark.asyncio
@pytest.mark.parametrize(("duration", "start", "format_start", "full", "expected"), [
    (600, 0, "0.000000", True, 38.25),
    (599.999, 0, "0.000000", True, 38),
    (600, 0, "0.000000", False, 38),
    (600, 1, "0.000000", True, 38),
    (600, 0, "1.000000", True, 38),
])
async def test_long_portrait_proposal_uses_verified_origin_and_actual_window(
        monkeypatch, tmp_path, duration, start, format_start, full, expected):
    path = tmp_path / "input.mkv"
    path.write_bytes(b"neutral")
    source = verified_hd_source()
    source.update(width=1080, height=1920, duration=60)
    source["video_streams"][0].update(width=1080, height=1920)
    source["format"] = {"start_time": format_start}
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (start, duration))
    monkeypatch.setattr(preview, "_order_preview_offsets",
                        AsyncMock(side_effect=RuntimeError("stop before any encode")))
    report = await preview.run_av1_adaptive_preview(
        path, tmp_path / "work", probe_profile=AsyncMock(return_value=source),
        runner=AsyncMock(), full=full)
    assert report["reason"] == "preview_unavailable"
    assert report["recipe"]["av1_crf"] == expected
    assert ("av1_preset" in report["recipe"]) == (expected == 38.25)
    assert not list((tmp_path / "work").iterdir())


@pytest.mark.parametrize("duplicate", ["time", "shape", "frames", "streams"])
@pytest.mark.asyncio
async def test_sample_witness_rejects_duplicate_json_evidence(monkeypatch, duplicate):
    frames = [{"best_effort_timestamp_time": str(Decimal(i) / 24)} for i in range(96)]
    stream = {"width": 1280, "height": 720, "codec_name": "hevc", "pix_fmt": "yuv420p10le",
              "field_order": "progressive", "sample_aspect_ratio": "1:1"}
    healthy = json.dumps({"streams": [stream], "frames": frames})
    if duplicate == "time":
        invalid = healthy.replace('"best_effort_timestamp_time": "0"',
                                  '"best_effort_timestamp_time": "3", "best_effort_timestamp_time": "0"', 1)
    elif duplicate == "shape":
        invalid = healthy.replace('"width": 1280', '"width": 640, "width": 1280', 1)
    elif duplicate == "frames":
        invalid = healthy.replace('"frames":', '"frames": [], "frames":', 1)
    else:
        invalid = healthy.replace('"streams":', '"streams": [], "streams":', 1)
    assert invalid != healthy
    bounded = AsyncMock(return_value=(healthy, 1))
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    _, pts = await preview._sample_witness("local", AsyncMock(), 24)
    assert len(pts) == 96
    bounded.return_value = (invalid, 1)
    with pytest.raises(RuntimeError, match="sample witness failed"):
        await preview._sample_witness("local", AsyncMock(), 24)


@pytest.mark.parametrize("duplicate", ["pts", "size", "packets"])
@pytest.mark.asyncio
async def test_ambiguous_packet_proxy_keeps_original_sample_order(monkeypatch, duplicate):
    offsets = [6, 22, 38]
    healthy = json.dumps({"packets": packet_rows(6, 24)})
    if duplicate == "pts":
        invalid = healthy.replace('"pts_time": "6"', '"pts_time": "7", "pts_time": "6"', 1)
    elif duplicate == "size":
        invalid = healthy.replace('"size": "100"', '"size": "100000", "size": "100"', 1)
    else:
        invalid = healthy.replace('"packets":', '"packets": [], "packets":', 1)
    assert invalid != healthy
    assert preview._packet_window_bytes(healthy, 6, 24) == 9600
    with pytest.raises(ValueError, match="Ambiguous ffprobe evidence"):
        preview._packet_window_bytes(invalid, 6, 24)
    bounded = AsyncMock(return_value=(invalid, 1))
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    recipe = {"fps": 24, "cadence_rate": None}
    source_profile = {"format": {"start_time": "0.000000"}}
    assert await preview._order_preview_offsets("local", offsets, recipe, source_profile, 0, 45, AsyncMock()) == offsets
    assert bounded.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["first_size", "second_size", "first_speed", "retry_size", "retry_quality",
                                   "retry_cancel", "retry_mutation", "retry_overhead", "quick", "short"])
async def test_long_portrait_size_retry_is_single_recipe_and_bounded(monkeypatch, tmp_path, case):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    src_profile = verified_hd_source()
    src_profile.update(width=1080, height=1920)
    src_profile["video_streams"][0].update(width=1080, height=1920)
    duration = 599 if case == "short" else 600
    full = case != "quick"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, duration))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[300, 90, 510]))
    admission = AsyncMock(side_effect=lambda cmd: (cmd, None))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", admission)
    points = tuple(Decimal(round(i * 1000 / 30)) / 1000 for i in range(120))
    header = ["#hash: SHA256", "#tb 0: 1/1000", "#media_type 0: video", "#codec_id 0: rawvideo",
              "#dimensions 0: 406x720", "#sar 0: 405/406"]
    rows = [f"0, {round(i * 1000 / 30)}, {round(i * 1000 / 30)}, 33, {406 * 720 * 3}, {'a' * 64}"
            for i in range(120)]
    witness_text = "\n".join(header + rows)
    reference_count = 0
    reference_witness_count = 0
    candidate_crfs = []
    clock = [100.0]
    if case == "retry_overhead":
        monkeypatch.setattr(preview, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def bounded(argv, *_args, **_kwargs):
        nonlocal reference_count
        output = Path(argv[-1])
        if "framehash" in argv:
            if "libx264" in argv:
                (output.parent / "source.mkv").write_bytes(b"stage")
            output.write_text(witness_text, encoding="ascii")
            return "", 0.01
        if output.name == "reference.mkv":
            reference_count += 1
            output.write_bytes(b"r" * 10)
            return "", 2.01 if case == "retry_overhead" else 4.0
        assert output.name == "candidate.mkv" and not output.exists()
        params = argv[argv.index("-svtav1-params") + 1]
        crf = float(params.split("crf=", 1)[1].split(":", 1)[0]) if "crf=" in params else float(argv[argv.index("-crf") + 1])
        candidate_crfs.append(crf)
        if crf == 41 and case == "retry_cancel":
            raise asyncio.CancelledError
        if crf == 41 and case == "retry_mutation":
            source.write_bytes(b"changed source")
        oversized = ((reference_count == 1 and crf != 41 and case != "second_size")
                     or (reference_count == 2 and case == "second_size")
                     or (crf == 41 and case == "retry_size"))
        output.write_bytes(b"c" * (11 if oversized else 9))
        if case == "retry_overhead":
            if crf == 38.25:
                clock[0] += 3.0  # charge the discarded candidate to total probe time
            return "", 2.0
        return "", 4.0 if case == "first_speed" else 1.0

    async def witness(path, *_args, **_kwargs):
        nonlocal reference_witness_count
        name = Path(path).name
        reference_witness_count += int(name == "reference.mkv")
        codec = {"source.mkv": "h264", "reference.mkv": "hevc", "candidate.mkv": "av1"}[name]
        stream = {"width": 406, "height": 720, "codec_name": codec, "pix_fmt": "yuv420p10le",
                  "field_order": "progressive", "sample_aspect_ratio": "405:406", "color_range": "tv"}
        if codec != "av1":
            stream["chroma_location"] = "left"
        return profile(width=406, height=720, vcodec=codec, video_streams=[stream]), points

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    quality = AsyncMock(return_value={"status": "rejected" if case == "retry_quality" else "full_sample_passed"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", quality)
    run = preview.run_av1_adaptive_preview(source, workspace, runner=AsyncMock(),
                                           probe_profile=AsyncMock(return_value=src_profile), full=full)
    if case == "retry_cancel":
        with pytest.raises(asyncio.CancelledError):
            await run
        assert candidate_crfs == [38.25, 41]
        assert reference_witness_count == reference_count == 1
        assert not list(workspace.iterdir())
        return
    report = await run
    assert reference_witness_count == reference_count
    assert not list(workspace.iterdir())
    if case == "first_size":
        assert report["status"] == "full_sample_evidence"
        assert candidate_crfs == [38.25, 41, 41, 41] and reference_count == 3
        assert report["recipe"]["av1_crf"] == 41 and admission.await_count == 4
        assert scout.await_count == quality.await_count == 3
        assert report["findings"][0]["size_retry"]["candidate_bytes"] == 11
        assert all("size_retry" not in row for row in report["findings"][1:])
        assert report["observed_projected_net_saving_seconds"] < 450
    elif case == "second_size":
        assert report["reason"] == "sample_size" and candidate_crfs == [38.25, 38.25]
    elif case == "first_speed":
        assert report["reason"] == "sample_size" and candidate_crfs == [38.25]
    elif case == "retry_size":
        assert report["reason"] == "sample_size" and candidate_crfs == [38.25, 41]
    elif case == "retry_quality":
        assert report["reason"] == "local_full_quality" and candidate_crfs == [38.25, 41]
    elif case == "retry_overhead":
        assert report["reason"] == "probe_overhead" and candidate_crfs == [38.25, 41]
        assert report["observed_projected_net_saving_seconds"] < 0
        assert not quality.await_count and not scout.await_count
    elif case == "retry_mutation":
        assert report["reason"] == "source_changed" and not report["findings"]
    else:
        assert report["reason"] == "sample_size" and candidate_crfs == [38]


@pytest.mark.asyncio
@pytest.mark.parametrize(("full", "duration", "start", "origin", "fps", "expected"), [
    (True, 600, 0, "0.000000", 30, True),
    (False, 600, 0, "0.000000", 30, False),
    (True, 599.999, 0, "0.000000", 30, False),
    (True, 600, 1, "0.000000", 30, False),
    (True, 600, 0, "1.000000", 30, False),
    (True, 600, 0, None, 30, False),
    (True, 600, 0, "0.000000", 25, True),
    (False, 600, 0, "0.000000", 25, False),
    (True, 599.999, 0, "0.000000", 25, False),
    (True, 600, 1, "0.000000", 25, False),
    (True, 600, 0, "1.000000", 25, False),
    (True, 600, 0, None, 25, False),
    (True, 600, 0, "0.000000", 30000 / 1001, False),
])
async def test_720x1280_proposal_only_full_verified_long_integer25_or30(
        monkeypatch, tmp_path, full, duration, start, origin, fps, expected):
    src = tmp_path / "input.mkv"
    src.write_bytes(b"neutral")
    source = verified_hd_source()
    rate = "30000/1001" if fps == 30000 / 1001 else f"{int(fps)}/1"
    source.update(width=720, height=1280, fps=fps, r_frame_rate=rate, avg_frame_rate=rate,
                  format={"start_time": origin})
    source["video_streams"][0].update(width=720, height=1280, r_frame_rate=rate, avg_frame_rate=rate)
    assert preview.preview_recipe(source) is None  # no generic/quick candidate
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (start, duration))
    order = AsyncMock(side_effect=RuntimeError("stop before encoding"))
    monkeypatch.setattr(preview, "_order_preview_offsets", order)
    runner = AsyncMock()
    work = tmp_path / "work"
    report = await preview.run_av1_adaptive_preview(src, work, runner=runner,
                                                     probe_profile=AsyncMock(return_value=source), full=full)
    runner.assert_not_awaited()
    if expected:
        order.assert_awaited_once()
        assert report["reason"] == "preview_unavailable"
        assert report["recipe"]["av1_crf"] == (43 if fps == 25 else 42)
        assert report["recipe"]["fps"] == fps and report["recipe"]["gop"] == 4 * fps
        cmd = preview._encode_argv("stage", "candidate", report["recipe"], av1=True)
        assert f"crf={report['recipe']['av1_crf']}" in cmd[cmd.index("-svtav1-params") + 1]
        assert cmd[cmd.index("-g") + 1] == str(4 * fps)
        assert report["recipe"]["verified_h264_stage"] and report["recipe"]["av1_preset"] == 8
        assert not list(work.iterdir())
    else:
        order.assert_not_awaited()
        assert report["reason"] == "unmatched_source" and not work.exists()


def test_report_displays_exact_size_and_early_shared_scout_loss():
    report = {"status": "rejected", "reason": "local_psnr", "full": True,
              "findings": [{"offset": 300, "reference_bytes": 200617, "candidate_bytes": 154490,
                            "reference_encode_seconds": 2.166, "candidate_encode_seconds": 1.832,
                            "scout": {"status": "rejected", "worst_second_psnr_delta": {
                                "psnr_y": 0.475333, "psnr_u": 0.688, "psnr_v": -0.178}}}]}
    message = preview.format_av1_adaptive_preview(report)
    assert "200,617 → 154,490 B (-46,127 B; -22.99%)" in message
    assert "shared scout worst PSNR Δ Y/Cb/Cr: +0.475/+0.688/-0.178 dB (not full fidelity)" in message
    assert "weak VMAF frames" not in message and "active encoder and preset were not changed" in message


def test_report_tiny_size_rejection_and_first_retry_show_exact_bytes():
    report = {"status": "rejected", "reason": "sample_size", "full": True,
              "findings": [{"offset": 270, "reference_bytes": 29931, "candidate_bytes": 29948,
                            "reference_encode_seconds": 1.529, "candidate_encode_seconds": 1.070,
                            "size_retry": {"crf": 38.25, "candidate_bytes": 32543,
                                           "candidate_encode_seconds": 1.082}}]}
    message = preview.format_av1_adaptive_preview(report)
    assert "CRF38.25 exceeded reference by +2,612 B (32,543 B)" in message
    assert "29,931 → 29,948 B (+17 B; +0.06%)" in message
    assert "shared scout worst PSNR" not in message and "larger than the reference" in message


@pytest.mark.parametrize("invalid", [None, float("nan"), float("inf"), True, "bad"])
def test_report_omits_unverified_shared_scout_deltas(invalid):
    report = {"findings": [{"offset": 90, "reference_bytes": 1000, "candidate_bytes": 999,
                           "reference_encode_seconds": 2, "candidate_encode_seconds": 1,
                           "scout": {"worst_second_psnr_delta": {
                               "psnr_y": 0.5, "psnr_u": 0.5, "psnr_v": invalid}}}]}
    assert "shared scout worst PSNR" not in preview.format_av1_adaptive_preview(report)


def test_report_full_metrics_do_not_duplicate_shared_scout():
    report = {"status": "full_sample_evidence", "reason": "sample_only", "full": True,
              "findings": [{"offset": 90, "reference_bytes": 1000, "candidate_bytes": 999,
                            "reference_encode_seconds": 2, "candidate_encode_seconds": 1,
                            "scout": {"worst_second_psnr_delta": {"psnr_y": 1, "psnr_u": 1, "psnr_v": 1}},
                            "full_quality": {"weak_frames": 0, "worst_second_delta": {
                                "vmaf": 1, "float_ssim": .001, "psnr_y": 1, "psnr_cb": 1, "psnr_cr": 1}}}]}
    message = preview.format_av1_adaptive_preview(report)
    assert "full fidelity: 0 weak VMAF frames" in message and "Worst local Δ" in message
    assert "shared scout worst PSNR" not in message


def test_report_one_byte_size_loss_is_not_hidden_by_rounding():
    report = {"status": "rejected", "reason": "sample_size",
              "findings": [{"offset": 10, "reference_bytes": 10_000_000, "candidate_bytes": 10_000_001,
                            "reference_encode_seconds": 2, "candidate_encode_seconds": 1}]}
    message = preview.format_av1_adaptive_preview(report)
    assert "+1 B; +0.00%" in message and "larger than the reference" in message


def test_report_quick_shared_scout_positive_remains_not_full_fidelity():
    report = {"status": "full_evidence_required", "reason": "not_admitted", "full": False,
              "findings": [{"offset": 90, "reference_bytes": 1000, "candidate_bytes": 999,
                            "reference_encode_seconds": 2, "candidate_encode_seconds": 1,
                            "scout": {"worst_second_psnr_delta": {"psnr_y": .1, "psnr_u": .2, "psnr_v": .3}}}]}
    message = preview.format_av1_adaptive_preview(report)
    assert "shared scout worst PSNR Δ Y/Cb/Cr: +0.100/+0.200/+0.300 dB (not full fidelity)" in message
    assert "More fidelity evidence required" in message and "weak VMAF frames" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["packet", "direct", "admission", "shared", "full", "mutate"])
async def test_preview_headroom_denial_stops_optional_work(monkeypatch, tmp_path, phase):
    from bot.utils.probe_memory import ProbeHeadroomError

    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    p = direct_profile(duration=120) if phase in ("packet", "direct") else profile(duration=120)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 120))
    if phase != "packet":
        monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[18, 60, 102]))
    calls = []

    async def bounded(argv, *_args, **_kwargs):
        calls.append(argv[0] if argv[0] == "ffprobe" else Path(argv[-1]).name)
        if phase == "packet":
            raise ProbeHeadroomError("known memory denial")
        output = Path(argv[-1])
        output.write_bytes(b"x" * (9 if output.name == "candidate.mkv" else 10))
        return "", 1.0 if output.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        if phase == "direct" and path == source:
            raise ProbeHeadroomError("known memory denial")
        return _mock_sample_profile(path, p), (0, 1, 2)

    async def prepare(cmd):
        if phase == "admission":
            raise ProbeHeadroomError("known memory denial")
        return cmd, None

    async def scout(*_args, **_kwargs):
        if phase == "shared":
            raise ProbeHeadroomError("known memory denial")
        return {"status": "full_evidence_required"}

    async def quality(*_args, **_kwargs):
        if phase == "mutate":
            source.write_bytes(b"changed source")
        raise ProbeHeadroomError("known memory denial")

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    scout_mock = AsyncMock(side_effect=scout)
    quality_mock = AsyncMock(side_effect=quality)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout_mock)
    monkeypatch.setattr(preview, "_full_quality_window", quality_mock)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p), full=True,
    )
    assert report["status"] == "inconclusive"
    assert report["reason"] == ("source_changed" if phase == "mutate" else "memory_headroom")
    expected = {
        "packet": ["ffprobe"],
        "direct": [],
        "admission": ["source.mkv", "reference.mkv"],
        "shared": ["source.mkv", "reference.mkv", "candidate.mkv"],
        "full": ["source.mkv", "reference.mkv", "candidate.mkv"],
        "mutate": ["source.mkv", "reference.mkv", "candidate.mkv"],
    }
    assert calls == expected[phase]
    assert scout_mock.await_count == int(phase in ("shared", "full", "mutate"))
    assert quality_mock.await_count == int(phase in ("full", "mutate"))
    if phase == "mutate":
        assert report["findings"] == []
    else:
        assert "memory headroom" in preview.format_av1_adaptive_preview(report).lower()
    assert not list(workspace.iterdir())


@pytest.mark.asyncio
async def test_bounded_preview_denial_never_launches_runner(monkeypatch):
    from bot.utils import telemetry
    from bot.utils.probe_memory import ProbeHeadroomError

    memory = {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
              "effective_limit_bytes": 1024**3, "available_bytes": 319 * 1024**2}
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: memory)
    runner = AsyncMock()
    with pytest.raises(ProbeHeadroomError):
        await preview._run_bounded(["ffprobe"], runner, floor=320)
    runner.assert_not_awaited()


@pytest.mark.asyncio
async def test_watched_preview_memory_denial_reaps_operation(monkeypatch):
    from bot.utils import probe_memory

    monkeypatch.setattr(probe_memory, "_POLL_SECONDS", 0.001)
    cleaned = asyncio.Event()

    async def operation():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    with pytest.raises(probe_memory.ProbeHeadroomError):
        await probe_memory.run_watched_probe(
            operation, memory={"effective_limit_bytes": 1024**3},
            read_memory=lambda **_: {"available_bytes": 127 * 1024**2},
            stage="controlled-test",
        )
    assert cleaned.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["empty", "pts", "shape", "probe", "witness_mutation",
                                  "admission_mutation", "encode_mutation", "scout_mutation",
                                  "quality_mutation", "scout_error", "quality_error", "stable"])
async def test_reference_verified_before_candidate_and_cached_only_while_stable(monkeypatch, tmp_path, fault):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    p = profile(duration=120)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 120))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[18, 60, 102]))
    launched, witnesses = [], []
    ref = None

    async def bounded(argv, *_args, **_kwargs):
        nonlocal ref
        output = Path(argv[-1])
        launched.append(output.name)
        if output.name == "reference.mkv":
            ref = output
        size = 0 if output.name == "reference.mkv" and fault == "empty" else (
            9 if output.name == "candidate.mkv" else 10)
        output.write_bytes(b"x" * size)
        if output.name == "candidate.mkv" and fault == "encode_mutation":
            ref.write_bytes(b"changed")
        return "", 1.0 if output.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        name = Path(path).name
        witnesses.append(name)
        if name == "reference.mkv":
            if fault == "probe":
                raise RuntimeError("controlled probe failure")
            if fault == "pts":
                return p, (0, 1, 3)
            if fault == "shape":
                return profile(width=854, height=480), (0, 1, 2)
            if fault == "witness_mutation":
                ref.write_bytes(b"changed")
        return _mock_sample_profile(path, p), (0, 1, 2)

    async def prepare(cmd):
        if fault == "admission_mutation":
            ref.write_bytes(b"changed")
        return cmd, None

    async def scout(*_args, **_kwargs):
        if fault in ("scout_mutation", "scout_error"):
            ref.write_bytes(b"changed")
            if fault == "scout_error":
                raise RuntimeError("controlled scout failure")
        return {"status": "full_evidence_required"}

    async def quality(*_args, **_kwargs):
        if fault in ("quality_mutation", "quality_error"):
            ref.write_bytes(b"changed")
            if fault == "quality_error":
                raise RuntimeError("controlled fidelity failure")
        return {"status": "rejected"}

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    admission = AsyncMock(side_effect=prepare)
    scout_mock = AsyncMock(side_effect=scout)
    quality_mock = AsyncMock(side_effect=quality)
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", admission)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout_mock)
    monkeypatch.setattr(preview, "_full_quality_window", quality_mock)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p), full=True,
    )
    early = fault in ("empty", "pts", "shape", "probe", "witness_mutation", "admission_mutation")
    assert launched == (["source.mkv", "reference.mkv"] if early else
                        ["source.mkv", "reference.mkv", "candidate.mkv"])
    assert admission.await_count == int(not early or fault == "admission_mutation")
    assert witnesses.count("reference.mkv") == int(fault != "empty")
    expected = {"empty": "empty_sample", "pts": "sample_alignment", "shape": "sample_alignment",
                "probe": "preview_unavailable", "stable": "local_full_quality"}.get(fault, "reference_changed")
    assert report["reason"] == expected
    assert len(report["findings"]) == int(fault == "stable")
    assert scout_mock.await_count == int(fault in ("scout_mutation", "scout_error", "quality_mutation", "quality_error", "stable"))
    assert quality_mock.await_count == int(fault in ("quality_mutation", "quality_error", "stable"))
    assert not list(workspace.iterdir())

@pytest.mark.asyncio
@pytest.mark.parametrize(("full", "duration", "start", "origin", "fps", "expected"), [
    (True, 600, 0, "0.000000", 30, True),
    (False, 600, 0, "0.000000", 30, False),
    (True, 599.999, 0, "0.000000", 30, False),
    (True, 600, 1, "0.000000", 30, False),
    (True, 600, 0, "1.000000", 30, False),
    (True, 600, 0, None, 30, False),
    (True, 600, 0, "0.000000", 25, False),
    (True, 600, 0, "0.000000", 30000 / 1001, False),
])
async def test_540x960_proposal_only_full_verified_long_integer30(
        monkeypatch, tmp_path, full, duration, start, origin, fps, expected):
    src = tmp_path / "input.mkv"
    src.write_bytes(b"neutral")
    source = verified_hd_source()
    rate = "30000/1001" if fps == 30000 / 1001 else f"{int(fps)}/1"
    source.update(width=540, height=960, fps=fps, r_frame_rate=rate, avg_frame_rate=rate,
                  format={"start_time": origin})
    source["video_streams"][0].update(width=540, height=960, r_frame_rate=rate, avg_frame_rate=rate)
    assert preview.preview_recipe(source) is None  # no generic/quick candidate
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (start, duration))
    order = AsyncMock(side_effect=RuntimeError("stop before encoding"))
    monkeypatch.setattr(preview, "_order_preview_offsets", order)
    runner = AsyncMock()
    work = tmp_path / "work"
    report = await preview.run_av1_adaptive_preview(src, work, runner=runner,
                                                     probe_profile=AsyncMock(return_value=source), full=full)
    runner.assert_not_awaited()
    if expected:
        order.assert_awaited_once()
        assert report["reason"] == "preview_unavailable" and report["recipe"]["av1_crf"] == 44
        assert report["recipe"]["verified_h264_stage"] and report["recipe"]["av1_preset"] == 8
        assert not list(work.iterdir())
    else:
        order.assert_not_awaited()
        assert report["reason"] == "unmatched_source" and not work.exists()




@pytest.mark.parametrize(("full", "duration", "start", "change", "expected"), [
    (True, 600, 0, None, True),
    (False, 600, 0, None, False),
    (True, 599.999, 0, None, False),
    (True, 600, 1, None, False),
    (True, 600, 0, "origin", False),
    (True, 600, 0, "missing_origin", False),
    (True, 600, 0, "raw_rate", False),
    (True, 600, 0, "top_rate", False),
    (True, 600, 0, "aspect", False),
    (True, 600, 0, "field", False),
    (True, 600, 0, "attached", False),
    (True, 600, 0, "depth", False),
])
def test_native480_h2648_full_proposal_is_exact_scope(full, duration, start, change, expected):
    source=verified_hd_source()
    source.update(width=854,height=480,fps=24,r_frame_rate="24/1",avg_frame_rate="24/1")
    raw=source["video_streams"][0]
    raw.update(width=854,height=480,r_frame_rate="24/1",avg_frame_rate="24/1")
    recipe=preview.preview_recipe(source)
    assert recipe["av1_crf"]==42
    if change=="origin":source["format"]["start_time"]="1.000"
    elif change=="missing_origin":source["format"].pop("start_time")
    elif change=="raw_rate":raw["avg_frame_rate"]="24000/1001"
    elif change=="top_rate":source["avg_frame_rate"]="24000/1001"
    elif change=="aspect":raw["sample_aspect_ratio"]="4:3"
    elif change=="field":raw["field_order"]="tt"
    elif change=="attached":raw["disposition"]["attached_pic"]=1
    elif change=="depth":raw["pix_fmt"]="yuv420p10le"
    got=preview._long_native480_full_proposal(source,recipe,duration,start,full=full)
    if expected:
        assert (got["av1_crf"],got["av1_preset"],got["av1_tune"],got["av1_qpc"])==(32.5,7,1,2)
        assert got["fps"]==24 and got["prefiltered"] is False
    else:
        assert got is recipe


def _native480_h26424_profile():
    source = verified_hd_source()
    source.update(width=854, height=480, fps=24, r_frame_rate="24/1", avg_frame_rate="24/1")
    source["video_streams"][0].update(width=854, height=480, r_frame_rate="24/1", avg_frame_rate="24/1")
    return source


def test_native480_h2648_direct_quick_scope_preserves_recipe():
    source = _native480_h26424_profile()
    recipe = preview.preview_recipe(source)
    assert recipe["av1_crf"] == 42 and recipe.get("av1_preset", 9) == 9
    assert preview._direct_preview_source(source, recipe, 0, 60, full=False)
    assert not preview._direct_preview_source(source, recipe, 0, 60, full=True)
    assert not preview._direct_preview_source(source, recipe, 0, 44, full=False)
    assert not preview._direct_preview_source(source, recipe, 1, 60, full=False)
    source["video_streams"][0]["avg_frame_rate"] = "24000/1001"
    assert not preview._direct_preview_source(source, recipe, 0, 60, full=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("full", "direct_fails", "expected_direct"), [
    (False, False, True), (False, True, False), (True, False, False),
])
async def test_native480_h2648_quick_direct_or_lossless_fallback(
    monkeypatch, tmp_path, full, direct_fails, expected_direct,
):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    work = tmp_path / "work"
    source = _native480_h26424_profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))

    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    launches = []

    async def bounded(argv, *_args, **_kwargs):
        out = Path(argv[-1])
        launches.append((out.name, argv))
        out.write_bytes(b"x" * (12 if out.name == "candidate.mkv" else 10))
        return "", 1.0 if out.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        if Path(path) == source_path and direct_fails:
            raise RuntimeError("controlled seek witness failed")
        return _mock_sample_profile(path, source), (0, 1, 2)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    result = await preview.run_av1_adaptive_preview(
        source_path, work, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source), full=full,
    )
    assert result["reason"] == "sample_size"
    assert result["recipe"]["av1_crf"] == 42
    assert result["findings"][0]["direct_source"] is expected_direct
    assert any(name == "source.mkv" for name, _ in launches) is not expected_direct
    candidate = next(argv for name, argv in launches if name == "candidate.mkv")
    assert candidate[candidate.index("-crf") + 1] == "42"
    assert not list(work.iterdir())


def _native480_hevc8_profile():
    source = _native480_h26424_profile()
    source["vcodec"] = "hevc"
    source["video_streams"][0]["codec_name"] = "hevc"
    return source


def test_native480_hevc8_quick_direct_does_not_change_hevc10_recipe_or_full_scope():
    source = _native480_hevc8_profile()
    recipe = preview.preview_recipe(source)
    assert recipe["av1_crf"] == 42 and recipe.get("av1_preset", 9) == 9
    assert preview._direct_preview_source(source, recipe, 0, 60, full=False)
    assert not preview._direct_preview_source(source, recipe, 0, 600, full=True)
    source["video_streams"][0]["r_frame_rate"] = "24000/1001"
    assert not preview._direct_preview_source(source, recipe, 0, 60, full=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("full", "direct_fails", "expected_direct"), [
    (False, False, True), (False, True, False), (True, False, False),
])
async def test_native480_hevc8_direct_quick_or_staged_full(
    monkeypatch, tmp_path, full, direct_fails, expected_direct,
):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    work = tmp_path / "work"
    source = _native480_hevc8_profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))

    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    launches = []

    async def bounded(argv, *_args, **_kwargs):
        out = Path(argv[-1])
        launches.append((out.name, argv))
        out.write_bytes(b"x" * (12 if out.name == "candidate.mkv" else 10))
        return "", 1.0 if out.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        if Path(path) == source_path and direct_fails:
            raise RuntimeError("controlled seek witness failed")
        return _mock_sample_profile(path, source), (0, 1, 2)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    result = await preview.run_av1_adaptive_preview(
        source_path, work, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source), full=full,
    )
    assert result["reason"] == "sample_size"
    assert result["recipe"]["av1_crf"] == 42
    assert result["findings"][0]["direct_source"] is expected_direct
    assert any(name == "source.mkv" for name, _ in launches) is not expected_direct
    candidate = next(argv for name, argv in launches if name == "candidate.mkv")
    assert candidate[candidate.index("-crf") + 1] == "42"
    assert not list(work.iterdir())


def test_native480_h2648_long_full_direct_scope_is_exact_proposal():
    source = _native480_h26424_profile()
    quick = preview.preview_recipe(source)
    full = preview._long_native480_full_proposal(source, quick, 600, 0, full=True)
    assert (full["av1_crf"], full["av1_preset"], full["av1_tune"], full["av1_qpc"]) == (32.5, 7, 1, 2)
    assert preview._direct_preview_source(source, full, 0, 600, full=True)
    assert not preview._direct_preview_source(source, quick, 0, 600, full=True)
    assert not preview._direct_preview_source(source, full, 0, 599.999, full=True)
    assert not preview._direct_preview_source(source, dict(full, av1_qpc=0), 0, 600, full=True)
    source["video_streams"][0]["chroma_location"] = "center"
    assert not preview._direct_preview_source(source, full, 0, 600, full=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("direct_fails", [False, True])
async def test_native480_h2648_long_full_direct_metric_route(monkeypatch, tmp_path, direct_fails):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    work = tmp_path / "work"
    source = _native480_h26424_profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 600))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[90, 300, 510]))

    async def prepare(cmd):
        return cmd, None
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", prepare)
    launches = []

    async def bounded(argv, *_args, **_kwargs):
        out = Path(argv[-1])
        launches.append((out.name, argv))
        out.write_bytes(b"x" * (9 if out.name == "candidate.mkv" else 10))
        return "", 1.0 if out.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        if Path(path) == source_path and direct_fails:
            raise RuntimeError("controlled seek witness failed")
        return _mock_sample_profile(path, source), (0, 1, 2)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_scout = AsyncMock(return_value={"status": "rejected"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    result = await preview.run_av1_adaptive_preview(
        source_path, work, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source), full=True,
    )
    assert result["reason"] == "local_full_quality"
    assert result["recipe"]["av1_crf"] == 32.5
    assert result["findings"][0]["direct_source"] is (not direct_fails)
    assert any(name == "source.mkv" for name, _ in launches) is direct_fails
    assert full_scout.await_args.kwargs["window_offset"] == (None if direct_fails else 90)
    assert scout.await_args.kwargs["source_window_offset"] == (None if direct_fails else 90)
    assert not list(work.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(("full","duration","expected"), [
    (True,600,32.5),(False,600,42),(True,599.999,42),
])
async def test_native480_h2648_full_proposal_in_actual_entrypoint(monkeypatch,tmp_path,full,duration,expected):
    src=tmp_path/"source.mkv"
    src.write_bytes(b"neutral")
    source=verified_hd_source()
    source.update(width=854,height=480,fps=24,r_frame_rate="24/1",avg_frame_rate="24/1")
    source["video_streams"][0].update(width=854,height=480,r_frame_rate="24/1",avg_frame_rate="24/1")
    monkeypatch.setattr(media_timing,"visual_track_seek_window",lambda _:(0,duration))
    order=AsyncMock(side_effect=RuntimeError("stop before any media allocation"))
    monkeypatch.setattr(preview,"_order_preview_offsets",order)
    runner=AsyncMock()
    work=tmp_path/"work"
    report=await preview.run_av1_adaptive_preview(src,work,runner=runner,
                         probe_profile=AsyncMock(return_value=source),full=full)
    assert report["recipe"]["av1_crf"]==expected
    assert report["reason"]=="preview_unavailable"
    order.assert_awaited_once()
    runner.assert_not_awaited()
    assert not list(work.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", [
    "witness", "witness_error", "scout", "scout_error", "full_status",
    "full", "full_error", "full_remove", "stable",
])
async def test_candidate_identity_binds_size_and_fidelity(monkeypatch, tmp_path, phase):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    p = profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 120))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[18, 60, 102]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    candidate = None

    def replace_candidate(path):
        # Deliberately retain the size: a size-only check misses replacement.
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(b"z" * 9)
        replacement.replace(path)

    async def bounded(argv, *_args, **_kwargs):
        nonlocal candidate
        path = Path(argv[-1])
        if path.name == "candidate.mkv":
            candidate = path
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 1.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        if Path(path).name == "candidate.mkv" and phase in ("witness", "witness_error"):
            replace_candidate(Path(path))
            if phase == "witness_error":
                raise RuntimeError("controlled witness failure")
        return _mock_sample_profile(path, p), (0, 1, 2)

    async def scout(*_args, **_kwargs):
        if phase in ("scout", "scout_error"):
            replace_candidate(candidate)
            if phase == "scout_error":
                raise RuntimeError("controlled scout failure")
        return {"status": "full_evidence_required"}

    async def full_quality(*_args, **_kwargs):
        if phase in ("full", "full_error", "full_remove"):
            if phase == "full_remove":
                candidate.unlink()
            else:
                replace_candidate(candidate)
            if phase == "full_error":
                raise RuntimeError("controlled full-quality failure")
        return {"status": "rejected", "weak_frames": 0}

    async def status(text):
        if phase == "full_status" and text.startswith("Evaluating"):
            replace_candidate(candidate)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout_mock = AsyncMock(side_effect=scout)
    quality_mock = AsyncMock(side_effect=full_quality)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout_mock)
    monkeypatch.setattr(preview, "_full_quality_window", quality_mock)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=p),
        full=True, on_status=status,
    )
    if phase == "stable":
        assert (report["status"], report["reason"]) == ("rejected", "local_full_quality")
        assert len(report["findings"]) == 1
    else:
        assert (report["status"], report["reason"]) == ("inconclusive", "candidate_changed")
        assert not report["findings"]
        assert "temporary candidate changed" in preview.format_av1_adaptive_preview(report)
    assert scout_mock.await_count == int(phase not in ("witness", "witness_error"))
    assert quality_mock.await_count == int(phase in ("full", "full_error", "full_remove", "stable"))
    assert not list(workspace.iterdir())


def _native720_hevc8_integer30():
    source = verified_hd_source()
    source.update(width=1280, height=720, vcodec="hevc")
    source["video_streams"][0].update(width=1280, height=720, codec_name="hevc")
    return source


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("fault", [
    None, "top_rate", "raw_rate", "aspect", "color", "depth", "attached",
    "multiple", "origin", "late", "short", "crf", "preset", "tune", "qpc",
])
def test_native720_hevc8_direct_path_is_exact_recipe_and_source(full, fault):
    source = _native720_hevc8_integer30()
    recipe = preview.preview_recipe(source)
    assert recipe["av1_crf"] == 38 and recipe.get("av1_preset", 9) == 9
    raw = source["video_streams"][0]
    start, duration = 0, 60
    if fault == "top_rate":
        source["avg_frame_rate"] = "30000/1001"
    elif fault == "raw_rate":
        raw["avg_frame_rate"] = "30000/1001"
    elif fault == "aspect":
        raw["sample_aspect_ratio"] = "4:3"
    elif fault == "color":
        raw["color_primaries"] = "bt709"
    elif fault == "depth":
        raw["pix_fmt"] = "yuv420p10le"
    elif fault == "attached":
        raw["disposition"]["attached_pic"] = 1
    elif fault == "multiple":
        source["video_streams"].append(dict(raw))
    elif fault == "origin":
        source["format"]["start_time"] = "1"
    elif fault == "late":
        start = 1
    elif fault == "short":
        duration = 44
    elif fault == "crf":
        recipe["av1_crf"] = 42
    elif fault == "preset":
        recipe["av1_preset"] = 8
    elif fault == "tune":
        recipe["av1_tune"] = 5
    elif fault == "qpc":
        recipe["av1_qpc"] = 0
    assert preview._direct_preview_source(source, recipe, start, duration, full=full) is (fault is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("direct_fails", [False, True])
@pytest.mark.parametrize("bt709", [False, True])
async def test_native720_hevc8_direct_or_lossless_fallback(monkeypatch, tmp_path, full, direct_fails, bt709):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    work = tmp_path / "work"
    source = _native720_hevc8_integer30()
    if bt709:
        tags = {k: "bt709" for k in ("color_space", "color_transfer", "color_primaries")}
        source.update(tags)
        source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launches = []

    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launches.append((path.name, argv))
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 1.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        if Path(path) == source_path and direct_fails:
            raise RuntimeError("controlled unverified seek")
        return _mock_sample_profile(path, source), (0, 1, 2)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required" if full else "rejected"})
    full_scout = AsyncMock(return_value={"status": "rejected"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    result = await preview.run_av1_adaptive_preview(
        source_path, work, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source), full=full,
    )
    assert result["reason"] == ("local_full_quality" if full else "local_psnr")
    assert result["recipe"]["av1_crf"] == 38
    assert result["findings"][0]["direct_source"] is (not direct_fails)
    assert any(name == "source.mkv" for name, _ in launches) is direct_fails
    assert scout.await_args.kwargs["source_window_offset"] == (None if direct_fails else 9)
    assert full_scout.await_count == int(full)
    if full:
        assert full_scout.await_args.kwargs["window_offset"] == (None if direct_fails else 9)
    assert not list(work.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    "adaptive --reference", "adaptive --reference 27", "adaptive --reference 28.0",
    "adaptive --reference 28 --reference 26", "adaptive --full --full",
    "adaptive --grain-trial", "adaptive --full --grain-trial",
    "adaptive --quality-first --grain-trial --reference 28",
    "adaptive --quality-first --grain-trial --grain-trial",
    "adaptive --unknown", "adaptive --quality-first --quality-first", 'adaptive --reference 28 "unterminated',
])
async def test_adaptive_invalid_reference_never_acquires_media(monkeypatch, args):
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(media_tools, "reply_message", reply := AsyncMock())
    monkeypatch.setattr(media_tools, "_acquire_media_source", acquire := AsyncMock())
    monkeypatch.setattr(preview, "run_av1_adaptive_preview", run := AsyncMock())
    await media_trim.crftest_cmd(SimpleNamespace(id=1), args, None)
    reply.assert_awaited_once()
    assert "Invalid adaptive preview argument" in reply.await_args.args[1]
    acquire.assert_not_awaited()
    run.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fps", [24, 30])
@pytest.mark.parametrize("full", [False, True])
async def test_explicit_reference28_is_staged_and_matches_measured_argv(monkeypatch, tmp_path, fps, full):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    work = tmp_path / "work"
    source = _native480_hevc8_profile() if fps == 24 else _native720_hevc8_integer30()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launched = {}
    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launched[path.name] = argv
        path.write_bytes(b"x" * (12 if path.name == "candidate.mkv" else 10))
        return "", 1.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path  # Q28 keeps the established FFV1 stage.
        return _mock_sample_profile(path, source), (0, 1, 2)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    result = await preview.run_av1_adaptive_preview(
        source_path, work, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        full=full, reference_crf=28,
    )
    assert result["reason"] == "sample_size"
    assert result["recipe"]["reference_crf"] == 28
    assert not result["findings"][0]["direct_source"]
    assert "source.mkv" in launched
    ref = launched["reference.mkv"]
    cand = launched["candidate.mkv"]
    default = preview._encode_argv("staged.mkv", "reference.mkv",
                                  dict(result["recipe"], reference_crf=26), av1=False)
    assert ref[ref.index("-crf") + 1] == "28"
    assert "rc-lookahead=12" in ref[ref.index("-x265-params") + 1]
    assert ref[ref.index("-filter_threads") + 1] == "1"
    assert default[default.index("-crf") + 1] == "26"
    assert "rc-lookahead=14" in default[default.index("-x265-params") + 1]
    assert default[default.index("-filter_threads") + 1] == "2"
    assert cand[cand.index("-crf") + 1] == ("42" if fps == 24 else "38")
    assert "Fixed reference: x265 CRF28 / LA12 / filter threads 1" in preview.format_av1_adaptive_preview(result)
    assert not list(work.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["color", "raw_rate", "origin", "multiple", "h264", "prefiltered", "bad_reference"])
async def test_reference28_scope_fails_closed_before_media_process(monkeypatch, tmp_path, fault):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    work = tmp_path / "work"
    source = _native720_hevc8_integer30()
    reference = 28
    if fault == "color":
        source["video_streams"][0]["color_transfer"] = "bt709"
    elif fault == "raw_rate":
        source["video_streams"][0]["avg_frame_rate"] = "25/1"
    elif fault == "origin":
        source["format"]["start_time"] = "1"
    elif fault == "multiple":
        source["video_streams"].append(dict(source["video_streams"][0]))
    elif fault == "h264":
        source.update(vcodec="h264")
        source["video_streams"][0].update(codec_name="h264")
    elif fault == "prefiltered":
        source = verified_hd_source()
    else:
        reference = "28"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    bounded = AsyncMock(side_effect=AssertionError("unmeasured reference cannot launch media"))
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    report = await preview.run_av1_adaptive_preview(
        source_path, work, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        full=True, reference_crf=reference,
    )
    assert report["reason"] == ("unsupported_reference" if fault == "bad_reference" else "reference_scope")
    assert not report["findings"] and not work.exists()
    bounded.assert_not_awaited()


@pytest.mark.parametrize("full", [False, True])
def test_native720_hevc8_full_bt709_direct_is_limited_to_reference26(full):
    source = _native720_hevc8_integer30()
    raw = source["video_streams"][0]
    tags = {k: "bt709" for k in ("color_space", "color_transfer", "color_primaries")}
    raw.update(tags)
    source.update(tags)
    recipe = preview.preview_recipe(source)
    assert preview._direct_preview_source(source, recipe, 0, 60, full=full)
    assert not preview._direct_preview_source(source, dict(recipe, reference_crf=28), 0, 60, full=full)
    assert not preview._reference_28_source_qualified(source, recipe, 0)
    for key in tags:
        value = raw.pop(key)
        assert not preview._direct_preview_source(source, recipe, 0, 60, full=full)
        raw[key] = value
    source["color_primaries"] = "bt2020"
    assert not preview._direct_preview_source(source, recipe, 0, 60, full=full)


@pytest.mark.asyncio
@pytest.mark.parametrize(("quality_first", "fault", "status", "reason", "scout_count", "full_count"), [
    (False, None, "rejected", "sample_speed", 0, 0),
    (True, None, "quality_size_sample_evidence", "quality_size_sample_only", 3, 3),
    (True, "size", "rejected", "sample_size", 0, 0),
    (True, "psnr", "rejected", "local_psnr", 1, 0),
    (True, "full", "rejected", "local_full_quality", 1, 1),
    (True, "metrics", "inconclusive", "full_quality_unavailable", 1, 1),
    (True, "payload", "rejected", "sample_packet_size", 1, 1),
    (True, "packet_unavailable", "inconclusive", "sample_packet_unavailable", 1, 1),
    (True, "packet_tamper", "inconclusive", "candidate_changed", 1, 1),
    (True, "packet_memory", "inconclusive", "memory_headroom", 1, 1),
    (True, "packet_source_changed", "inconclusive", "source_changed", 1, 1),
    (True, "memory", "inconclusive", "memory_headroom", 0, 0),
    (True, "candidate_color_missing", "inconclusive", "display_color_unverified", 0, 0),
    (True, "stage_color_missing", "inconclusive", "display_color_unverified", 0, 0),
])
async def test_quality_first_ignores_time_only_and_still_requires_full_fidelity(
    monkeypatch, tmp_path, quality_first, fault, status, reason, scout_count, full_count,
):
    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    async def bounded(argv, *_args, **_kwargs):
        output = Path(argv[-1])
        candidate = output.name == "candidate.mkv"
        if candidate and fault == "memory":
            raise preview.ProbeHeadroomError("controlled memory denial")
        output.write_bytes(b"x" * ((11 if fault == "size" else 9) if candidate else 10))
        return "", 3.0 if candidate else 2.0
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    original = profile(color_space="bt709") if fault in ("candidate_color_missing", "stage_color_missing") else profile()

    async def witness(path, *_args, **_kwargs):
        sampled = _mock_sample_profile(path, original)
        if ((fault == "candidate_color_missing" and Path(path).name == "candidate.mkv")
                or (fault == "stage_color_missing" and Path(path).name == "source.mkv")):
            sampled = dict(sampled, color_space="unknown")
        return sampled, (0, 1, 2)

    monkeypatch.setattr(preview, "_sample_witness", witness)
    scout = AsyncMock(return_value={"status": "rejected" if fault == "psnr" else "full_evidence_required"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    fidelity = AsyncMock(return_value={"status": "rejected" if fault == "full" else "full_sample_passed",
                                      "weak_frames": int(fault == "full")})
    if fault == "metrics":
        fidelity.side_effect = TimeoutError("controlled full metric timeout")
    monkeypatch.setattr(preview, "_full_quality_window", fidelity)

    async def packets(path, *_args, **_kwargs):
        candidate = Path(path).name == "candidate.mkv"
        if candidate and fault == "packet_unavailable":
            raise ValueError("missing packets")
        if candidate and fault == "packet_tamper":
            Path(path).write_bytes(b"z" * 9)
        if fault == "packet_memory":
            raise preview.ProbeHeadroomError("controlled packet probe memory denial")
        if fault == "packet_source_changed":
            source.write_bytes(b"changed")
        if fault == "payload":
            return 8 if candidate else 6  # smaller file, larger payload
        return 7 if candidate else 8

    packet_probe = AsyncMock(side_effect=packets)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", packet_probe, raising=False)
    report = await preview.run_av1_adaptive_preview(
        source, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=original),
        full=False, quality_first=quality_first,
    )
    assert (report["status"], report["reason"]) == (status, reason)
    assert report["full"] is quality_first and report["quality_first"] is quality_first
    assert scout.await_count == scout_count and fidelity.await_count == full_count
    assert not list(workspace.iterdir())
    rendered = preview.format_av1_adaptive_preview(report)
    assert "active encoder and preset were not changed" in rendered
    if status == "quality_size_sample_evidence":
        assert len(report["findings"]) == 3 and report["observed_projected_net_saving_seconds"] < 0
        assert "not admitted" in rendered and "Quality-first" in rendered
        assert all((r["reference_packet_bytes"], r["candidate_packet_bytes"]) == (8, 7)
                   for r in report["findings"])
        assert packet_probe.await_count == 6
        assert "video packet bytes" in rendered.lower()
    elif fault == "payload":
        assert report["findings"][0]["reference_packet_bytes"] == 6
        assert report["findings"][0]["candidate_packet_bytes"] == 8
        assert packet_probe.await_count == 2
    elif fault in ("packet_tamper", "packet_source_changed"):
        assert not report["findings"]
        assert packet_probe.await_count == (2 if fault == "packet_tamper" else 1)
    elif fault == "packet_memory":
        assert packet_probe.await_count == 1
    elif fault == "packet_unavailable":
        assert packet_probe.await_count == 2
        assert "reference_packet_bytes" not in report["findings"][0]
    else:
        packet_probe.assert_not_awaited()  # skip optional packet probes after earlier rejection
    if not quality_first:
        assert "Quality-first" not in rendered


@pytest.mark.parametrize("fault", [None, "raw_color", "flat_color", "range", "chroma", "clock", "origin",
                                    "multiple", "size", "short", "recipe", "prefilter"])
def test_quality_first_p5_proposal_scope(fault):
    source = _native480_hevc8_profile()
    recipe = preview.preview_recipe(source)
    duration, start = 60, 0
    if fault == "raw_color":
        source["video_streams"][0]["color_space"] = "bt709"
    elif fault == "flat_color":
        source["color_primaries"] = "bt709"
    elif fault == "range":
        source["video_streams"][0]["color_range"] = "pc"
    elif fault == "chroma":
        source["video_streams"][0]["chroma_location"] = "center"
    elif fault == "clock":
        source["video_streams"][0]["avg_frame_rate"] = "24000/1001"
    elif fault == "origin":
        start = 1
    elif fault == "multiple":
        source["video_streams"].append(dict(source["video_streams"][0]))
    elif fault == "size":
        source["width"] = 856
    elif fault == "short":
        duration = 59.999
    elif fault == "recipe":
        recipe = dict(recipe, av1_crf=41)
    elif fault == "prefilter":
        recipe = dict(recipe, prefiltered=True)
    got = preview._quality_first_native480_proposal(source, recipe, duration, start)
    if fault is None:
        assert (got["av1_preset"], got["av1_crf"], got["av1_tune"], got["av1_qpc"]) == (5, 32.5, 1, 3)
        assert got["fps"] == 24 and got["gop"] == 96
        assert recipe["av1_crf"] == 42 and "av1_preset" not in recipe
        assert not preview._direct_preview_source(source, got, start, duration, full=True)
    else:
        assert got is recipe


@pytest.mark.asyncio
@pytest.mark.parametrize("quality_first", [False, True])
@pytest.mark.parametrize("reference", [26, 28])
async def test_quality_first_selects_p5_only_for_exact_native480(monkeypatch, tmp_path, quality_first, reference):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    work = tmp_path / "work"
    source = _native480_hevc8_profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launched = []
    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launched.append((path.name, argv))
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 3.0 if path.name == "candidate.mkv" else 2.0
    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path  # both full routes retain FFV1 staging
        return _mock_sample_profile(path, source), (0, 1, 2)
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_scout = AsyncMock(return_value={"status": "full_sample_passed", "weak_frames": 0})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    report = await preview.run_av1_adaptive_preview(
        source_path, work, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        full=True, reference_crf=reference, quality_first=quality_first,
    )
    assert report["recipe"]["reference_crf"] == reference
    assert report["reason"] == ("quality_size_sample_only" if quality_first else "sample_speed")
    candidates = [argv for name, argv in launched if name == "candidate.mkv"]
    assert len(candidates) == (3 if quality_first else 1)
    for argv in candidates:
        assert argv[argv.index("-preset") + 1] == ("5" if quality_first else "9")
        params = argv[argv.index("-svtav1-params") + 1]
        if quality_first:
            assert params == "crf=32.5:lp=1:lookahead=8:hierarchical-levels=4:tune=1:qp-scale-compress-strength=3"
        else:
            assert argv[argv.index("-crf") + 1] == "42"
    assert scout.await_count == full_scout.await_count == (3 if quality_first else 0)
    assert not list(work.iterdir())


def test_quality_first_report_means_totals_and_local_losses_remain_distinct():
    metrics = {"vmaf": .5, "float_ssim": .0002, "psnr_y": 1.0, "psnr_cb": 2.0, "psnr_cr": 3.0}
    negative = {k: 0 for k in metrics}
    negative["vmaf"] = 1
    report = {"status": "rejected", "reason": "local_full_quality", "full": True, "quality_first": True,
              "findings": [{"offset": 9, "reference_bytes": 1000, "candidate_bytes": 800,
                            "reference_encode_seconds": 1, "candidate_encode_seconds": 2,
                            "full_quality": {"weak_frames": 0, "mean_delta": metrics,
                                             "negative_second_windows": negative,
                                             "worst_second_delta": dict(metrics, vmaf=-.03)}}]}
    text = preview.format_av1_adaptive_preview(report)
    assert "Candidate rejected" in text and "Mean sampled Δ: VMAF +0.50" in text
    assert "Negative 1s windows VMAF/SSIM/Y/Cb/Cr: 1/0/0/0/0" in text
    assert "Worst local Δ: VMAF -0.03" in text
    assert "Measured sample totals (1 window, not full video): 1,000 → 800 B (-20.00%)" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("reference,alternate", [(26, 34), (28, 36.5)])
@pytest.mark.parametrize("fault,expected", [
    (None, "quality_size_sample_only"), ("retry_size", "sample_size"),
    ("retry_quality", "local_full_quality"), ("original_quality", "local_original_detail"), ("original_banding", "local_original_banding"), ("relative_original_banding", "local_original_banding"),
    ("later_size", "sample_size"),
    ("first_quality", "local_full_quality"), ("memory", "memory_headroom"),
])
async def test_quality_first_motion_size_retry_is_first_window_only_and_full_gate_remains(
    monkeypatch, tmp_path, reference, alternate, fault, expected,
):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native480_hevc8_profile()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    candidate_crfs = []
    ref_calls = []
    stages = []
    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        size = 10
        if path.name == "source.mkv":
            stages.append(path)
        elif path.name == "reference.mkv":
            ref_calls.append(path)
        elif path.name == "candidate.mkv":
            params = argv[argv.index("-svtav1-params") + 1]
            q = float(params.split(":", 1)[0].split("=")[1])
            candidate_crfs.append(q)
            if fault == "memory" and q == alternate:
                raise preview.ProbeHeadroomError("controlled memory denial")
            if fault == "later_size":
                size = 9 if len(candidate_crfs) == 1 else 11
            elif fault == "first_quality":
                size = 9
            elif q == 32.5 or fault == "retry_size":
                size = 11
            else:
                size = 9
        path.write_bytes(b"x" * size)
        return "", 3.0 if path.name == "candidate.mkv" else 2.0
    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path
        return _mock_sample_profile(path, source), (0, 1, 2)
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_result = {"status": "rejected" if fault in ("first_quality", "retry_quality", "original_quality", "original_banding", "relative_original_banding")
                   else "full_sample_passed", "weak_frames": 0}
    if fault == "original_quality":
        full_result["original_detail"] = {"status": "rejected", "weak_frames": 1}
    if fault == "original_banding":
        full_result["original_detail"] = {"status": "rejected", "weak_frames": 0,
                                          "five_metric_status": "full_sample_passed",
                                          "banding": {"status": "rejected"}}
    if fault == "relative_original_banding":
        full_result["original_detail"] = {"status": "rejected", "weak_frames": 0,
                                          "five_metric_status": "full_sample_passed",
                                          "banding": {"status": "passed"},
                                          "relative_banding": {"status": "rejected"}}
    full_scout = AsyncMock(return_value=full_result)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    report = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        reference_crf=reference, quality_first=True,
    )
    assert report["reason"] == expected
    if fault == "later_size":
        assert candidate_crfs == [32.5, 32.5] and len(stages) == len(ref_calls) == 2
        assert scout.await_count == full_scout.await_count == 1
        assert all("size_retry" not in row for row in report["findings"])
    elif fault == "first_quality":
        assert candidate_crfs == [32.5] and len(stages) == len(ref_calls) == 1
        assert scout.await_count == full_scout.await_count == 1
        assert "size_retry" not in report["findings"][0]
    elif fault is None:
        assert candidate_crfs == [32.5, alternate, alternate, alternate]
        assert len(stages) == len(ref_calls) == 3
        assert scout.await_count == full_scout.await_count == 3
        assert report["recipe"]["av1_crf"] == alternate
        assert report["findings"][0]["size_retry"] == {
            "crf": 32.5, "replacement_crf": alternate, "candidate_bytes": 11, "candidate_encode_seconds": 3.0,
        }
        assert all("size_retry" not in row for row in report["findings"][1:])
        assert report["observed_projected_net_saving_seconds"] < 0
    else:
        assert candidate_crfs == [32.5, alternate] and len(stages) == len(ref_calls) == 1
        assert scout.await_count == full_scout.await_count == int(fault in ("retry_quality", "original_quality", "original_banding", "relative_original_banding"))
        if fault != "memory":
            assert report["findings"][0]["size_retry"]["replacement_crf"] == alternate
    assert not list(workspace.iterdir())


@pytest.mark.parametrize("changes", [
    {"quality_first_native480": False}, {"fps": 25}, {"cadence_rate": (24000, 1001)},
    {"prefiltered": True}, {"av1_preset": 6}, {"av1_crf": 34}, {"av1_tune": 4},
    {"av1_qpc": 2}, {"reference_crf": 27},
])
def test_motion_retry_declines_other_quality_first_recipes(changes):
    recipe = dict(quality_first_native480=True, fps=24, cadence_rate=None,
                  prefiltered=False, av1_preset=5, av1_crf=32.5,
                  av1_tune=1, av1_qpc=3, reference_crf=26)
    assert preview._quality_first_native480_retry_crf(dict(recipe, **changes), (854, 480)) is None
    assert preview._quality_first_native480_retry_crf(recipe, (1280, 720)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,expected_calls,expected_status", [
    (None, 4, "full_sample_passed"),
    ("filtered_loss", 2, "rejected"),
    ("original_loss", 4, "rejected"),
    ("banding_loss", 4, "rejected"),
    ("relative_banding_loss", 4, "rejected"),
    ("relative_banding_peak_only", 4, "rejected"),
    ("relative_banding_improved", 4, "full_sample_passed"),
    ("banding_missing", 4, None),
    ("banding_source_mismatch", 4, None),
    ("original_invalid", 4, None),
    ("stage_changed", 3, None),
    ("normal_recipe", 2, "full_sample_passed"),
])
@pytest.mark.parametrize(("native_flag", "fps"), [("quality_first_native480", 24), ("quality_first_native720", 30)])
async def test_exact_native480_quality_first_requires_original_detail_gate(
    monkeypatch, tmp_path, fault, expected_calls, expected_status, native_flag, fps,
):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"neutral lossless stage")
    seen = []

    async def bounded(argv, _runner, **kwargs):
        graph = argv[argv.index("-filter_complex") + 1]
        stats_name = graph.split("log_path=", 1)[1].split(":", 1)[0]
        seen.append(stats_name)
        assert kwargs["floor"] == 512 and kwargs["timeout"] == 25 and kwargs["strict_stderr"]
        is_original = "-original-vmaf.json" in stats_name
        assert ("hqdn3d" not in graph) is is_original
        assert ("name=cambi" in graph) is is_original
        frames = []
        for i in range(4 * fps):
            metrics = {"vmaf": 95.0, "float_ssim": .99, "psnr_y": 40.,
                       "psnr_cb": 40., "psnr_cr": 40.}
            if ("candidate" in stats_name and i == 0
                    and ((fault == "filtered_loss" and not is_original)
                         or (fault == "original_loss" and is_original))):
                metrics["vmaf"] -= 2.1
            if is_original:
                metrics.update(cambi=1.2, cambi_source=1.0, cambi_full_reference=.2)
                if fault in ("relative_banding_loss", "relative_banding_peak_only", "relative_banding_improved"):
                    # Both decoded outputs are below the original's raw CAMBI,
                    # so full-reference CAMBI is clamped to zero for both.
                    metrics.update(cambi=1.2, cambi_source=2.0, cambi_full_reference=0.)
                    if "candidate" in stats_name:
                        if fault != "relative_banding_loss":
                            metrics["cambi"] = 1.1
                        if i == 0 and fault != "relative_banding_improved":
                            metrics["cambi"] = 1.3
                if "candidate" in stats_name and i == 0:
                    if fault == "banding_loss":
                        metrics.update(cambi=1.3, cambi_full_reference=.3)
                    elif fault == "banding_missing":
                        metrics.pop("cambi_full_reference")
                    elif fault == "banding_source_mismatch":
                        metrics.update(cambi=1.3, cambi_source=1.1)
            frames.append({"frameNum": i, "metrics": metrics})
        if fault == "original_invalid" and stats_name == "candidate-original-vmaf.json":
            frames.pop()
        (Path(kwargs["cwd"]) / stats_name).write_text(json.dumps({"frames": frames}))
        if fault == "stage_changed" and stats_name == "reference-original-vmaf.json":
            source.write_bytes(b"changed stage")
        return "", 1.0

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    recipe = {"prefiltered": False, "fps": fps,
              native_flag: fault != "normal_recipe"}
    if expected_status is None:
        with pytest.raises(ValueError):
            await preview._full_quality_window(source, "reference", "candidate", tmp_path,
                                               recipe, AsyncMock())
    else:
        result = await preview._full_quality_window(source, "reference", "candidate", tmp_path,
                                                    recipe, AsyncMock())
        assert result["status"] == expected_status
        if fault in (None, "original_loss", "banding_loss", "relative_banding_loss",
                     "relative_banding_peak_only", "relative_banding_improved"):
            assert result["filtered_status"] == "full_sample_passed"
            assert result["original_detail"]["status"] == expected_status
            assert result["original_detail"]["weak_frames"] == int(fault == "original_loss")
            assert result["original_detail"]["banding"]["status"] == ("rejected" if fault == "banding_loss" else "passed")
            relative = result["original_detail"]["relative_banding"]
            if fault in ("relative_banding_loss", "relative_banding_peak_only"):
                assert relative["status"] == "rejected" and relative["peak_increased"] is True
                assert relative["positive_window_indices"] == ([0] if fault == "relative_banding_loss" else [])
            elif fault == "relative_banding_improved":
                assert relative["status"] == "passed" and relative["peak_increased"] is False
        else:
            assert "original_detail" not in result
    assert seen == ["reference-vmaf.json", "candidate-vmaf.json",
                    "reference-original-vmaf.json", "candidate-original-vmaf.json"][:expected_calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefiltered,offset", [(True, None), (False, 9)])
async def test_original_detail_gate_refuses_nonlossless_stage(monkeypatch, tmp_path, prefiltered, offset):
    bounded = AsyncMock()
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    with pytest.raises(ValueError, match="unfiltered lossless stage"):
        await preview._full_quality_window("source", "ref", "cand", tmp_path,
                                           {"prefiltered": prefiltered, "fps": 24,
                                            "quality_first_native480": True},
                                           AsyncMock(), window_offset=offset)
    bounded.assert_not_awaited()


def test_original_detail_report_is_distinct_and_preserves_filtered_metrics():
    keys = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr")
    full = {"status": "rejected", "filtered_status": "full_sample_passed", "weak_frames": 0,
            "worst_second_delta": dict.fromkeys(keys, .1),
            "mean_delta": dict.fromkeys(keys, .2), "negative_second_windows": dict.fromkeys(keys, 0),
            "original_detail": {"status": "rejected", "weak_frames": 1,
                                "worst_second_delta": dict.fromkeys(keys, -.1),
                                "banding": {"mean_delta": .002, "worst_second_delta": .03},
                                "relative_banding": {"mean_delta": .01, "peak_delta": .1}}}
    recipe = {"quality_first_native480": True, "av1_preset": 5, "av1_crf": 34,
              "av1_qpc": 3, "av1_tune": 1, "gop": 96, "reference_crf": 26}
    report = {"status": "rejected", "reason": "local_original_detail", "recipe": recipe,
              "full": True, "quality_first": True,
              "findings": [{"offset": 9, "reference_bytes": 1000, "candidate_bytes": 900,
                            "reference_encode_seconds": 2., "candidate_encode_seconds": 3.,
                            "full_quality": full}]}
    text = preview.format_av1_adaptive_preview(report)
    assert "Scaled original-source fidelity detected" in text
    assert "requires both filtered and original-scale fidelity" in text
    assert "full fidelity: 0 weak VMAF frames" in text
    assert "Original-scale: 1 weak; worst Δ VMAF -0.10" in text
    assert "Original-scale full-reference CAMBI Δ mean +0.002000, worst local +0.030000" in text
    assert "Original-scale raw CAMBI Δ mean +0.010000, peak +0.100000" in text
    assert "Report only" in text


def test_quality_first_tail_diagnostics_show_filtered_and_original_separately():
    keys = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr")
    full = {"status": "rejected", "filtered_status": "full_sample_passed", "weak_frames": 0,
            "worst_second_delta": dict.fromkeys(keys, .1),
            "mean_delta": dict.fromkeys(keys, .2), "negative_second_windows": dict.fromkeys(keys, 0),
            "weak_frame_examples": [], "negative_window_indices": dict.fromkeys(keys, []),
            "original_detail": {"status": "rejected", "weak_frames": 2,
                                "worst_second_delta": dict.fromkeys(keys, -.1),
                                "weak_frame_examples": [{"frame": 19, "delta": -3.4},
                                                        {"frame": 33, "delta": -2.7}],
                                "negative_window_indices": {"vmaf": [1], "psnr_cr": [3]}}}
    recipe = {"quality_first_native480": True, "av1_preset": 5, "av1_crf": 34,
              "av1_qpc": 3, "av1_tune": 1, "gop": 96, "reference_crf": 26}
    report = {"status": "rejected", "reason": "local_original_detail", "recipe": recipe,
              "full": True, "quality_first": True,
              "findings": [{"offset": 9, "reference_bytes": 1000, "candidate_bytes": 900,
                            "reference_encode_seconds": 2., "candidate_encode_seconds": 3.,
                            "full_quality": full}]}
    text = preview.format_av1_adaptive_preview(report)
    assert "Filtered negative local" not in text
    assert "Original-scale weakest local decoded frames (0-based): #19 (-3.40 VMAF), #33 (-2.70 VMAF)." in text
    assert "Original-scale negative local 1s blocks (0-based): VMAF 1; Cr 3." in text
    assert "Filtered weakest" not in text and "Report only" in text
    filtered_only = dict(full, weak_frames=1, weak_frame_examples=[{"frame": 11, "delta": -2.5}],
                         negative_window_indices={"psnr_cr": [0, 2]})
    filtered_only.pop("original_detail")
    filtered_only.pop("filtered_status")
    report["reason"] = "local_full_quality"
    report["findings"][0]["full_quality"] = filtered_only
    text = preview.format_av1_adaptive_preview(report)
    assert "Filtered weakest local decoded frames (0-based): #11 (-2.50 VMAF)." in text
    assert "Filtered negative local 1s blocks (0-based): Cr 0,2." in text
    assert "Original-scale" not in text
    report["quality_first"] = False
    assert "weakest local decoded frames" not in preview.format_av1_adaptive_preview(report)


@pytest.mark.parametrize("bad", [
    [{"frame": 240, "delta": -3.}],
    [{"frame": True, "delta": -3.}],
    [{"frame": 4, "delta": float("nan")}],
    [{"frame": 4, "delta": -2.}],
    [{"frame": i, "delta": -3.} for i in range(4)],
])
def test_quality_first_malformed_tail_examples_not_displayed(bad):
    full = {"status": "rejected", "weak_frames": 1, "weak_frame_examples": bad,
            "negative_window_indices": {"vmaf": [4], "psnr_cr": [True]}}
    report = {"status": "rejected", "reason": "local_full_quality", "recipe": None,
              "full": True, "quality_first": True,
              "findings": [{"offset": 9, "reference_bytes": 1000, "candidate_bytes": 900,
                            "reference_encode_seconds": 2., "candidate_encode_seconds": 3.,
                            "full_quality": full}]}
    text = preview.format_av1_adaptive_preview(report)
    assert "1 weak VMAF frames" in text
    assert "weakest local decoded frames" not in text and "negative local 1s blocks" not in text

@pytest.mark.parametrize("fault", [None, "unknown_tags", "partial_tags", "reference28", "rate", "short", "recipe"])
def test_quality_first_native720_proposal_is_source_and_reference_scoped(fault):
    source = _native720_hevc8_integer30()
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    if fault != "unknown_tags":
        if fault == "partial_tags":
            tags.pop("color_primaries")
        source.update(tags)
        source["video_streams"][0].update(tags)
    recipe = preview.preview_recipe(source)
    if fault == "reference28":
        recipe = dict(recipe, reference_crf=28)
    if fault == "recipe":
        recipe = dict(recipe, av1_crf=39)
    duration = 44 if fault == "short" else 60
    if fault == "rate":
        source["avg_frame_rate"] = "30000/1001"
    got = preview._quality_first_native720_proposal(source, recipe, duration, 0)
    if fault is None:
        assert (got["av1_preset"], got["av1_crf"], got["av1_tune"], got["av1_qpc"]) == (4, 35.5, 1, 3)
        assert got["quality_first_native720"] is True
        assert not preview._direct_preview_source(source, got, 0, duration, full=True)
        assert recipe["av1_crf"] == 38
    else:
        assert got is recipe


@pytest.mark.asyncio
@pytest.mark.parametrize("banding_failure", [False, True])
async def test_quality_first_native720_stages_original_and_preserves_full_gate(monkeypatch, tmp_path, banding_failure):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native720_hevc8_integer30()
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launched = []

    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launched.append((path.name, argv))
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 3.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path
        return _mock_sample_profile(path, source), (0, 1, 2)

    async def full_gate(_source, _ref, _cand, _scratch, recipe, _runner, *, window_offset=None):
        assert window_offset is None
        assert recipe["quality_first_native720"] and not recipe["prefiltered"]
        if banding_failure:
            return {"status": "rejected", "weak_frames": 0,
                    "original_detail": {"status": "rejected", "five_metric_status": "full_sample_passed",
                                        "banding": {"status": "rejected"}}}
        return {"status": "full_sample_passed", "weak_frames": 0}

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_scout = AsyncMock(side_effect=full_gate)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    result = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        quality_first=True,
    )
    assert result["reason"] == ("local_original_banding" if banding_failure else "quality_size_sample_only")
    assert result["recipe"]["av1_crf"] == 35.5
    candidates = [argv for name, argv in launched if name == "candidate.mkv"]
    count = 1 if banding_failure else 3
    assert len(candidates) == count == scout.await_count == full_scout.await_count
    assert sum(name == "source.mkv" for name, _ in launched) == count
    for argv in candidates:
        assert argv[argv.index("-preset") + 1] == "4"
        assert argv[argv.index("-svtav1-params") + 1] == "crf=35.5:lp=1:lookahead=8:hierarchical-levels=4:tune=1:qp-scale-compress-strength=3"
    assert all(not row["direct_source"] for row in result["findings"])
    assert "Native 720p BT.709 trial requires" in preview.format_av1_adaptive_preview(result)
    assert not list(workspace.iterdir())


@pytest.mark.parametrize(("recipe", "full", "quality_first", "expected"), [
    ({}, False, False, 90),
    ({}, True, False, 120),
    ({}, True, True, 120),
    ({"quality_first_native480": True}, True, True, 120),
    ({"quality_first_native720": True}, True, False, 120),
    ({"quality_first_native720": True}, False, True, 90),
    ({"quality_first_native720": False}, True, True, 120),
    ({"quality_first_native720": "true"}, True, True, 120),
    ({"quality_first_native720": True}, True, True, 210),
])
def test_preview_deadline_extension_is_opt_in_and_native720_scoped(recipe, full, quality_first, expected):
    assert preview._preview_budget_seconds(recipe, full=full, quality_first=quality_first) == expected


@pytest.mark.asyncio
async def test_native720_extended_deadline_keeps_media_admission(monkeypatch, tmp_path):
    from bot.utils import sample_utils

    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    profile = _native720_hevc8_integer30()
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    profile.update(tags)
    profile["video_streams"][0].update(tags)
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sample_utils, "get_media_tool_semaphore", lambda: semaphore)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_FULL_PREVIEW_TIMEOUT_SECONDS", .1)
    monkeypatch.setattr(preview, "_NATIVE720_QUALITY_FIRST_PREVIEW_TIMEOUT_SECONDS", .2)

    async def profile_probe(*_args, **_kwargs):
        assert semaphore.locked()
        return profile

    async def wait_for_media(*_args, **_kwargs):
        assert semaphore.locked()
        await asyncio.Event().wait()

    monkeypatch.setattr(preview, "_order_preview_offsets", wait_for_media)
    runner = AsyncMock()
    async with asyncio.timeout(2):
        report = await preview.run_av1_adaptive_preview(
            source, workspace, runner=runner, probe_profile=profile_probe, quality_first=True,
        )
    assert report["recipe"]["quality_first_native720"] is True
    assert report["budget_seconds"] == .2
    assert (report["status"], report["reason"]) == ("inconclusive", "preview_deadline")
    assert report["probe_wall_seconds"] >= .15
    assert "Preview deadline: 0.2s" in preview.format_av1_adaptive_preview(report)
    runner.assert_not_awaited()
    assert not semaphore.locked()
    assert not list(workspace.glob("av1-preview-*"))
    assert not report["findings"]


@pytest.mark.asyncio
async def test_native720_source_profile_uses_initial_deadline(monkeypatch, tmp_path):
    from bot.utils import sample_utils

    source = tmp_path / "input.mkv"
    source.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(sample_utils, "get_media_tool_semaphore", lambda: semaphore)
    monkeypatch.setattr(preview, "_FULL_PREVIEW_TIMEOUT_SECONDS", .1)
    cancelled = asyncio.Event()

    async def profile_probe(*_args, **_kwargs):
        assert semaphore.locked()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    runner = AsyncMock()
    async with asyncio.timeout(2):
        report = await preview.run_av1_adaptive_preview(
            source, workspace, runner=runner, probe_profile=profile_probe, quality_first=True,
        )
    assert report["budget_seconds"] == .1
    assert (report["status"], report["reason"]) == ("inconclusive", "preview_deadline")
    assert cancelled.is_set()
    assert not semaphore.locked()
    runner.assert_not_awaited()
    assert not workspace.exists()


@pytest.mark.parametrize("fault", [None, "unknown_tags", "partial_tags", "reference26", "rate", "raw_rate",
                                  "short", "recipe", "range", "chroma", "raw_codec", "attached", "multiple",
                                  "aspect", "origin", "late", "prefiltered", "cadence", "contradictory_tags"])
def test_quality_first_native720_h264_ref28_h2_tf0_proposal_is_source_and_reference_scoped(fault):
    source = _native720_hevc8_integer30()
    raw = source["video_streams"][0]
    source["vcodec"] = raw["codec_name"] = "h264"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    if fault != "unknown_tags":
        if fault == "partial_tags":
            tags.pop("color_primaries")
        source.update(tags)
        raw.update(tags)
    recipe = dict(preview.preview_recipe(source), reference_crf=28)
    duration, start = 60, 0
    if fault == "reference26":
        recipe = dict(recipe, reference_crf=26)
    elif fault == "recipe":
        recipe = dict(recipe, av1_crf=39)
    elif fault == "short":
        duration = 44
    elif fault == "late":
        start = 1
    elif fault == "origin":
        source["format"]["start_time"] = "1.0"
    elif fault == "rate":
        source["avg_frame_rate"] = "30000/1001"
    elif fault == "raw_rate":
        raw["avg_frame_rate"] = "30000/1001"
    elif fault == "range":
        raw["color_range"] = "pc"
    elif fault == "chroma":
        raw["chroma_location"] = "center"
    elif fault == "raw_codec":
        raw["codec_name"] = "hevc"
    elif fault == "attached":
        raw["disposition"]["attached_pic"] = 1
    elif fault == "multiple":
        source["video_streams"].append(dict(raw))
    elif fault == "aspect":
        raw["sample_aspect_ratio"] = "4:3"
    elif fault == "prefiltered":
        recipe = dict(recipe, prefiltered=True)
    elif fault == "cadence":
        recipe = dict(recipe, cadence_rate=(30000, 1001))
    elif fault == "contradictory_tags":
        source["color_primaries"] = "bt2020"
    got = preview._quality_first_native720_proposal(source, recipe, duration, start)
    if fault is None:
        assert (got["av1_preset"], got["av1_crf"], got["av1_tune"], got["av1_qpc"]) == (3, 37.5, 1, 3)
        assert got["quality_first_native720"] is True
        assert got["quality_first_native720_h264_ref28"] is True
        assert got["av1_hierarchy"] == 2 and got["av1_tf_strength"] == 0
        assert not preview._reference_28_source_qualified(source, recipe, start)
        cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), got, av1=True)
        params = cmd[cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=2" in params.split(":")
        assert "tf-strength=0" in params.split(":")
        assert preview._preview_budget_seconds(got, full=True, quality_first=True) == 330
        assert preview._preview_budget_seconds(got, full=True, quality_first=False) == 120
        default_cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), recipe, av1=True)
        default_params = default_cmd[default_cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=4" in default_params.split(":")
        assert "tf-strength=0" not in default_params.split(":")
        assert not preview._direct_preview_source(source, got, start, duration, full=True)
        assert recipe["av1_crf"] == 38
    elif fault == "reference26":
        assert not got.get("quality_first_native720_h264_ref28")
        assert got["quality_first_native720_h264_ref26"] is True
    else:
        assert got is recipe


@pytest.mark.asyncio
@pytest.mark.parametrize("banding_failure", [False, True])
async def test_quality_first_native720_h264_ref28_h2_tf0_preserves_stage_and_full_gate(monkeypatch, tmp_path, banding_failure):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launched = []

    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launched.append((path.name, argv))
        if path.name == "candidate.mkv":
            assert _kwargs["timeout"] == 60
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 3.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path
        return _mock_sample_profile(path, source), (0, 1, 2)

    async def full_gate(_source, _ref, _cand, _scratch, recipe, _runner, *, window_offset=None):
        assert window_offset is None
        assert recipe["quality_first_native720"] and not recipe["prefiltered"]
        if banding_failure:
            return {"status": "rejected", "weak_frames": 0,
                    "original_detail": {"status": "rejected", "five_metric_status": "full_sample_passed",
                                        "banding": {"status": "rejected"}}}
        return {"status": "full_sample_passed", "weak_frames": 0}

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_scout = AsyncMock(side_effect=full_gate)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    result = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        quality_first=True, reference_crf=28,
    )
    assert result["reason"] == ("local_original_banding" if banding_failure else "quality_size_sample_only")
    assert result["recipe"]["av1_crf"] == 37.5
    assert result["budget_seconds"] == 330
    candidates = [argv for name, argv in launched if name == "candidate.mkv"]
    count = 1 if banding_failure else 3
    assert len(candidates) == count == scout.await_count == full_scout.await_count
    assert sum(name == "source.mkv" for name, _ in launched) == count
    for argv in candidates:
        assert argv[argv.index("-preset") + 1] == "3"
        assert argv[argv.index("-svtav1-params") + 1] == "crf=37.5:lp=1:lookahead=8:hierarchical-levels=2:tune=1:qp-scale-compress-strength=3:tf-strength=0"
    assert all(not row["direct_source"] for row in result["findings"])
    assert "Native 720p BT.709 trial requires" in preview.format_av1_adaptive_preview(result)
    assert not list(workspace.iterdir())



@pytest.mark.asyncio
async def test_h264_ref28_h2_tf0_rejects_non_quality_first(monkeypatch, tmp_path):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    runner = AsyncMock()
    result = await preview.run_av1_adaptive_preview(
        source_path, tmp_path / "work", runner=runner,
        probe_profile=AsyncMock(return_value=source), full=True, reference_crf=28,
    )
    assert result["status"] == "inconclusive"
    assert result["reason"] == "reference_scope"
    assert result["recipe"] is None
    runner.assert_not_awaited()
    assert not (tmp_path / "work").exists()


@pytest.mark.parametrize("fault", [None, "unknown_tags", "partial_tags", "reference28", "rate", "raw_rate",
                                  "short", "recipe", "range", "chroma", "raw_codec", "attached", "multiple",
                                  "aspect", "origin", "late", "prefiltered", "cadence", "contradictory_tags"])
def test_quality_first_native720_h264_ref26_h2_tf0_p2_proposal_is_source_and_reference_scoped(fault):
    source = _native720_hevc8_integer30()
    raw = source["video_streams"][0]
    source["vcodec"] = raw["codec_name"] = "h264"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    if fault != "unknown_tags":
        if fault == "partial_tags":
            tags.pop("color_primaries")
        source.update(tags)
        raw.update(tags)
    recipe = dict(preview.preview_recipe(source), reference_crf=26)
    duration, start = 60, 0
    if fault == "reference28":
        recipe = dict(recipe, reference_crf=28)
    elif fault == "recipe":
        recipe = dict(recipe, av1_crf=39)
    elif fault == "short":
        duration = 44
    elif fault == "late":
        start = 1
    elif fault == "origin":
        source["format"]["start_time"] = "1.0"
    elif fault == "rate":
        source["avg_frame_rate"] = "30000/1001"
    elif fault == "raw_rate":
        raw["avg_frame_rate"] = "30000/1001"
    elif fault == "range":
        raw["color_range"] = "pc"
    elif fault == "chroma":
        raw["chroma_location"] = "center"
    elif fault == "raw_codec":
        raw["codec_name"] = "hevc"
    elif fault == "attached":
        raw["disposition"]["attached_pic"] = 1
    elif fault == "multiple":
        source["video_streams"].append(dict(raw))
    elif fault == "aspect":
        raw["sample_aspect_ratio"] = "4:3"
    elif fault == "prefiltered":
        recipe = dict(recipe, prefiltered=True)
    elif fault == "cadence":
        recipe = dict(recipe, cadence_rate=(30000, 1001))
    elif fault == "contradictory_tags":
        source["color_primaries"] = "bt2020"
    got = preview._quality_first_native720_proposal(source, recipe, duration, start)
    if fault is None:
        assert (got["av1_preset"], got["av1_crf"], got["av1_tune"], got["av1_qpc"]) == (2, 35, 1, 3)
        assert got["quality_first_native720"] is True
        assert got["quality_first_native720_h264_ref26"] is True
        assert got["av1_hierarchy"] == 2 and got["av1_tf_strength"] == 0
        assert not preview._reference_28_source_qualified(source, recipe, start)
        cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), got, av1=True)
        params = cmd[cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=2" in params.split(":")
        assert "tf-strength=0" in params.split(":")
        assert preview._preview_budget_seconds(got, full=True, quality_first=True) == 480
        assert preview._preview_budget_seconds(got, full=True, quality_first=False) == 120
        default_cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), recipe, av1=True)
        default_params = default_cmd[default_cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=4" in default_params.split(":")
        assert "tf-strength=0" not in default_params.split(":")
        assert not preview._direct_preview_source(source, got, start, duration, full=True)
        assert recipe["av1_crf"] == 38
    elif fault == "reference28":
        assert not got.get("quality_first_native720_h264_ref26")
        assert got["quality_first_native720_h264_ref28"] is True
    else:
        assert got is recipe



@pytest.mark.asyncio
@pytest.mark.parametrize("banding_failure", [False, True])
async def test_quality_first_native720_h264_ref26_h2_tf0_p2_preserves_stage_and_full_gate(monkeypatch, tmp_path, banding_failure):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launched = []

    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launched.append((path.name, argv))
        if path.name == "candidate.mkv":
            assert _kwargs["timeout"] == 120
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 3.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path
        return _mock_sample_profile(path, source), (0, 1, 2)

    async def full_gate(_source, _ref, _cand, _scratch, recipe, _runner, *, window_offset=None):
        assert window_offset is None
        assert recipe["quality_first_native720"] and not recipe["prefiltered"]
        if banding_failure:
            return {"status": "rejected", "weak_frames": 0,
                    "original_detail": {"status": "rejected", "five_metric_status": "full_sample_passed",
                                        "banding": {"status": "rejected"}}}
        return {"status": "full_sample_passed", "weak_frames": 0}

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_scout = AsyncMock(side_effect=full_gate)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    result = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        quality_first=True, reference_crf=26,
    )
    assert result["reason"] == ("local_original_banding" if banding_failure else "quality_size_sample_only")
    assert result["recipe"]["av1_crf"] == 35
    assert result["budget_seconds"] == 480
    candidates = [argv for name, argv in launched if name == "candidate.mkv"]
    count = 1 if banding_failure else 3
    assert len(candidates) == count == scout.await_count == full_scout.await_count
    assert sum(name == "source.mkv" for name, _ in launched) == count
    for argv in candidates:
        assert argv[argv.index("-preset") + 1] == "2"
        assert argv[argv.index("-svtav1-params") + 1] == "crf=35:lp=1:lookahead=8:hierarchical-levels=2:tune=1:qp-scale-compress-strength=3:tf-strength=0"
    assert all(not row["direct_source"] for row in result["findings"])
    assert "Native 720p BT.709 trial requires" in preview.format_av1_adaptive_preview(result)
    assert not list(workspace.iterdir())




@pytest.mark.asyncio
async def test_h264_ref26_p2_quality_first_does_not_change_default_preview(monkeypatch, tmp_path):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "preview_offsets", lambda _: [])
    proposal = Mock(side_effect=AssertionError("default preview cannot select a quality-first recipe"))
    monkeypatch.setattr(preview, "_quality_first_native720_proposal", proposal)
    runner = AsyncMock()
    report = await preview.run_av1_adaptive_preview(
        source_path, tmp_path / "work", runner=runner, probe_profile=AsyncMock(return_value=source),
        full=True, reference_crf=26,
    )
    assert report["reason"] == "insufficient_sample_span"
    assert report["recipe"]["av1_crf"] == 38
    assert report["recipe"].get("av1_preset", 9) == 9
    assert not report["recipe"].get("quality_first_native720_h264_ref26")
    assert report["budget_seconds"] == 120
    proposal.assert_not_called()
    runner.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ref_flag", ["quality_first_native720_h264_ref26", "quality_first_native720_h264_ref28",
                                      "quality_first_native720_h264_ref28_60", "quality_first_native720_h264_ref26_60"])
@pytest.mark.parametrize("fault,calls,status", [(None, 4, "full_sample_passed"), ("filtered", 2, "rejected"),
                                                 ("original", 4, "rejected"), ("missing", 2, None)])
async def test_h264_quality_first_dual_model_fail_closed(monkeypatch, tmp_path, ref_flag, fault, calls, status):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"neutral stage")
    seen = []
    fps = 60 if ref_flag.endswith("_60") else 30

    async def bounded(argv, _runner, **kwargs):
        graph = argv[argv.index("-filter_complex") + 1]
        stats_name = graph.split("log_path=", 1)[1].split(":", 1)[0]
        seen.append(stats_name)
        assert "version=vmaf_v0.6.1" in graph and "version=vmaf_v1.0.16_3d0h" in graph
        assert kwargs["floor"] == 576 and kwargs["timeout"] == 25 and kwargs["strict_stderr"]
        original = "-original-vmaf.json" in stats_name
        assert ("name=cambi" in graph) is original
        frames = []
        for i in range(4 * fps):
            metrics = {"vmaf": 95., "vmaf_v1": 95., "float_ssim": .99, "psnr_y": 40.,
                       "psnr_cb": 40., "psnr_cr": 40.}
            if original:
                metrics.update(cambi=1.2, cambi_source=1., cambi_full_reference=.2)
            if "candidate" in stats_name:
                if fault == "missing" and i == 0:
                    metrics.pop("vmaf_v1")
                elif i == 0 and ((fault == "original" and original) or (fault == "filtered" and not original)):
                    metrics["vmaf_v1"] = 92.9
            frames.append({"frameNum": i, "metrics": metrics})
        (Path(kwargs["cwd"]) / stats_name).write_text(json.dumps({"frames": frames}))
        return "", 1.0

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    recipe = {"prefiltered": False, "fps": fps, "quality_first_native720": True, ref_flag: True}
    if status is None:
        with pytest.raises(ValueError):
            await preview._full_quality_window(source, "reference", "candidate", tmp_path, recipe, AsyncMock())
    else:
        result = await preview._full_quality_window(source, "reference", "candidate", tmp_path, recipe, AsyncMock())
        assert result["status"] == status and result["weak_frames"] == 0
        if fault == "filtered":
            assert result["secondary_vmaf"]["weak_frames"] == 1 and "original_detail" not in result
        else:
            assert result["original_detail"]["secondary_vmaf"]["weak_frames"] == int(fault == "original")
    assert len(seen) == calls


def test_h264_secondary_vmaf_rejection_is_visible_in_report():
    keys = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr", "vmaf_v1")
    full = {"status": "rejected", "weak_frames": 0,
            "mean_delta": dict.fromkeys(keys, .1), "worst_second_delta": dict.fromkeys(keys, .1),
            "negative_second_windows": dict.fromkeys(keys, 0), "negative_window_indices": {"vmaf_v1": [0]},
            "secondary_vmaf": {"model": "vmaf_v1.0.16_3d0h", "weak_frames": 1,
                               "weak_frame_examples": [{"frame": 45, "delta": -2.1}]}}
    recipe = {"quality_first_native720": True, "quality_first_native720_h264_ref26": True,
              "av1_preset": 2, "av1_crf": 35, "av1_qpc": 3, "av1_tune": 1, "gop": 120, "reference_crf": 26}
    report = {"status": "rejected", "reason": "local_quality", "recipe": recipe,
              "full": True, "quality_first": True,
              "findings": [{"offset": 9, "reference_bytes": 1000, "candidate_bytes": 900,
                            "reference_encode_seconds": 2., "candidate_encode_seconds": 3., "full_quality": full}]}
    text = preview.format_av1_adaptive_preview(report)
    assert "both pinned VMAF models" in text
    assert "Filtered VMAF-v1: 1 weak" in text
    assert "#45 (-2.10 VMAF)" in text and "Report only" in text


@pytest.mark.parametrize("fault", [None, "unknown_tags", "partial_tags", "reference26", "rate", "raw_rate",
                                  "short", "recipe", "range", "chroma", "raw_codec", "attached", "multiple",
                                  "aspect", "origin", "late", "prefiltered", "cadence", "contradictory_tags"])
def test_quality_first_native720_h264_ref28_60_proposal_is_source_and_reference_scoped(fault):
    source = _native720_hevc8_integer30()
    raw = source["video_streams"][0]
    source["vcodec"] = raw["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    raw["r_frame_rate"] = raw["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    if fault != "unknown_tags":
        if fault == "partial_tags":
            tags.pop("color_primaries")
        source.update(tags)
        raw.update(tags)
    recipe = dict(preview.preview_recipe(source), reference_crf=28)
    duration, start = 60, 0
    if fault == "reference26":
        recipe = dict(recipe, reference_crf=26)
    elif fault == "recipe":
        recipe = dict(recipe, av1_crf=41)
    elif fault == "short":
        duration = 44
    elif fault == "late":
        start = 1
    elif fault == "origin":
        source["format"]["start_time"] = "1.0"
    elif fault == "rate":
        source["avg_frame_rate"] = "60000/1001"
    elif fault == "raw_rate":
        raw["avg_frame_rate"] = "60000/1001"
    elif fault == "range":
        raw["color_range"] = "pc"
    elif fault == "chroma":
        raw["chroma_location"] = "center"
    elif fault == "raw_codec":
        raw["codec_name"] = "hevc"
    elif fault == "attached":
        raw["disposition"]["attached_pic"] = 1
    elif fault == "multiple":
        source["video_streams"].append(dict(raw))
    elif fault == "aspect":
        raw["sample_aspect_ratio"] = "4:3"
    elif fault == "prefiltered":
        recipe = dict(recipe, prefiltered=True)
    elif fault == "cadence":
        recipe = dict(recipe, cadence_rate=(60000, 1001))
    elif fault == "contradictory_tags":
        source["color_primaries"] = "bt2020"
    got = preview._quality_first_native720_proposal(source, recipe, duration, start)
    if fault is None:
        assert (got["av1_preset"], got["av1_crf"], got["av1_tune"], got["av1_qpc"]) == (4, 41, 1, 3)
        assert got["quality_first_native720"] is True
        assert got["quality_first_native720_h264_ref28_60"] is True
        assert got["av1_hierarchy"] == 2 and got["av1_tf_strength"] == 0
        assert not preview._reference_28_source_qualified(source, recipe, start)
        cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), got, av1=True)
        params = cmd[cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=2" in params.split(":")
        assert "tf-strength=0" in params.split(":")
        assert preview._preview_budget_seconds(got, full=True, quality_first=True) == 420
        assert preview._preview_budget_seconds(got, full=True, quality_first=False) == 120
        default_cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), recipe, av1=True)
        default_params = default_cmd[default_cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=4" in default_params.split(":")
        assert "tf-strength=0" not in default_params.split(":")
        assert not preview._direct_preview_source(source, got, start, duration, full=True)
        assert recipe["av1_crf"] == 42
    elif fault == "reference26":
        assert got["quality_first_native720_h264_ref26_60"] is True
        assert not got.get("quality_first_native720_h264_ref28_60")
    else:
        assert got is recipe


@pytest.mark.asyncio
@pytest.mark.parametrize("banding_failure", [False, True])
async def test_quality_first_native720_h264_ref28_60_preserves_stage_and_full_gate(monkeypatch, tmp_path, banding_failure):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    source["video_streams"][0]["r_frame_rate"] = source["video_streams"][0]["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launched = []

    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launched.append((path.name, argv))
        if path.name == "candidate.mkv":
            assert _kwargs["timeout"] == 90
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 3.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path
        return _mock_sample_profile(path, source), (0, 1, 2)

    async def full_gate(_source, _ref, _cand, _scratch, recipe, _runner, *, window_offset=None):
        assert window_offset is None
        assert recipe["quality_first_native720"] and not recipe["prefiltered"]
        if banding_failure:
            return {"status": "rejected", "weak_frames": 0,
                    "original_detail": {"status": "rejected", "five_metric_status": "full_sample_passed",
                                        "banding": {"status": "rejected"}}}
        return {"status": "full_sample_passed", "weak_frames": 0}

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_scout = AsyncMock(side_effect=full_gate)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    result = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        quality_first=True, reference_crf=28,
    )
    assert result["reason"] == ("local_original_banding" if banding_failure else "quality_size_sample_only")
    assert result["recipe"]["av1_crf"] == 41
    assert result["recipe"]["quality_first_native720_h264_ref28_60"] is True
    assert not result["recipe"].get("quality_first_native720_h264_ref28")
    assert result["budget_seconds"] == 420
    candidates = [argv for name, argv in launched if name == "candidate.mkv"]
    count = 1 if banding_failure else 3
    assert len(candidates) == count == scout.await_count == full_scout.await_count
    assert sum(name == "source.mkv" for name, _ in launched) == count
    for argv in candidates:
        assert argv[argv.index("-preset") + 1] == "4"
        assert argv[argv.index("-svtav1-params") + 1] == "crf=41:lp=1:lookahead=8:hierarchical-levels=2:tune=1:qp-scale-compress-strength=3:tf-strength=0"
    assert all(not row["direct_source"] for row in result["findings"])
    assert "Native 720p BT.709 trial requires" in preview.format_av1_adaptive_preview(result)
    assert not list(workspace.iterdir())



@pytest.mark.asyncio
async def test_h264_ref28_60_quality_first_does_not_change_default_preview(monkeypatch, tmp_path):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    source["video_streams"][0]["r_frame_rate"] = source["video_streams"][0]["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "preview_offsets", lambda _: [])
    proposal = Mock(side_effect=AssertionError("default preview cannot select a quality-first recipe"))
    monkeypatch.setattr(preview, "_quality_first_native720_proposal", proposal)
    runner = AsyncMock()
    report = await preview.run_av1_adaptive_preview(
        source_path, tmp_path / "work", runner=runner, probe_profile=AsyncMock(return_value=source),
        full=True, reference_crf=28,
    )
    assert report["reason"] == "reference_scope"
    assert report["recipe"] is None
    assert report["budget_seconds"] == 120
    proposal.assert_not_called()
    runner.assert_not_awaited()



@pytest.mark.parametrize("fault", [None, "unknown_tags", "partial_tags", "reference28", "rate", "raw_rate",
                                  "short", "recipe", "range", "chroma", "raw_codec", "attached", "multiple",
                                  "aspect", "origin", "late", "prefiltered", "cadence", "contradictory_tags"])
def test_quality_first_native720_h264_ref26_60_proposal_is_source_and_reference_scoped(fault):
    source = _native720_hevc8_integer30()
    raw = source["video_streams"][0]
    source["vcodec"] = raw["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    raw["r_frame_rate"] = raw["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    if fault != "unknown_tags":
        if fault == "partial_tags":
            tags.pop("color_primaries")
        source.update(tags)
        raw.update(tags)
    recipe = dict(preview.preview_recipe(source), reference_crf=26)
    duration, start = 60, 0
    if fault == "reference28":
        recipe = dict(recipe, reference_crf=28)
    elif fault == "recipe":
        recipe = dict(recipe, av1_crf=41)
    elif fault == "short":
        duration = 44
    elif fault == "late":
        start = 1
    elif fault == "origin":
        source["format"]["start_time"] = "1.0"
    elif fault == "rate":
        source["avg_frame_rate"] = "60000/1001"
    elif fault == "raw_rate":
        raw["avg_frame_rate"] = "60000/1001"
    elif fault == "range":
        raw["color_range"] = "pc"
    elif fault == "chroma":
        raw["chroma_location"] = "center"
    elif fault == "raw_codec":
        raw["codec_name"] = "hevc"
    elif fault == "attached":
        raw["disposition"]["attached_pic"] = 1
    elif fault == "multiple":
        source["video_streams"].append(dict(raw))
    elif fault == "aspect":
        raw["sample_aspect_ratio"] = "4:3"
    elif fault == "prefiltered":
        recipe = dict(recipe, prefiltered=True)
    elif fault == "cadence":
        recipe = dict(recipe, cadence_rate=(60000, 1001))
    elif fault == "contradictory_tags":
        source["color_primaries"] = "bt2020"
    got = preview._quality_first_native720_proposal(source, recipe, duration, start)
    grain = preview._quality_first_native720_h264_ref26_60_grain_proposal(source, recipe, duration, start)
    if fault is None:
        assert preview._native720_h264_ref26_60_grain_trial(grain)
        assert preview._preview_budget_seconds(grain, full=True, quality_first=True) == 540
        grain_cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), grain, av1=True)
        assert grain_cmd[grain_cmd.index("-svtav1-params") + 1] == (
            "crf=39:lp=1:lookahead=8:hierarchical-levels=2:tune=0:"
            "qp-scale-compress-strength=3:tf-strength=0:film-grain=4:film-grain-denoise=0"
        )
        assert not preview._native720_h264_ref26_60_grain_trial(got)
    else:
        assert grain is None
    if fault is None:
        assert (got["av1_preset"], got["av1_crf"], got["av1_tune"], got["av1_qpc"]) == (3, 38.25, 1, 3)
        assert got["quality_first_native720"] is True
        assert got["quality_first_native720_h264_ref26_60"] is True
        assert got["av1_hierarchy"] == 2 and got["av1_tf_strength"] == 0
        assert not preview._reference_28_source_qualified(source, recipe, start)
        cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), got, av1=True)
        params = cmd[cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=2" in params.split(":")
        assert "tf-strength=0" in params.split(":")
        assert preview._preview_budget_seconds(got, full=True, quality_first=True) == 540
        assert preview._preview_budget_seconds(got, full=True, quality_first=False) == 120
        default_cmd = preview._encode_argv(Path("input.mkv"), Path("out.mkv"), recipe, av1=True)
        default_params = default_cmd[default_cmd.index("-svtav1-params") + 1]
        assert "hierarchical-levels=4" in default_params.split(":")
        assert "tf-strength=0" not in default_params.split(":")
        assert not preview._direct_preview_source(source, got, start, duration, full=True)
        assert recipe["av1_crf"] == 42
    elif fault == "reference28":
        assert got["quality_first_native720_h264_ref28_60"] is True
        assert not got.get("quality_first_native720_h264_ref26_60")
    else:
        assert got is recipe


@pytest.mark.asyncio
@pytest.mark.parametrize("banding_failure", [False, True])
@pytest.mark.parametrize("grain_trial", [False, True])
async def test_quality_first_native720_h264_ref26_60_preserves_stage_and_full_gate(monkeypatch, tmp_path, banding_failure, grain_trial):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    source["video_streams"][0]["r_frame_rate"] = source["video_streams"][0]["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    launched = []

    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        launched.append((path.name, argv))
        if path.name == "candidate.mkv":
            assert _kwargs["timeout"] == 120
        path.write_bytes(b"x" * (9 if path.name == "candidate.mkv" else 10))
        return "", 3.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path
        return _mock_sample_profile(path, source), (0, 1, 2)

    async def full_gate(_source, _ref, _cand, _scratch, recipe, _runner, *, window_offset=None):
        assert window_offset is None
        assert recipe["quality_first_native720"] and not recipe["prefiltered"]
        if banding_failure:
            return {"status": "rejected", "weak_frames": 0,
                    "original_detail": {"status": "rejected", "five_metric_status": "full_sample_passed",
                                        "banding": {"status": "rejected"}}}
        return {"status": "full_sample_passed", "weak_frames": 0}

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_scout = AsyncMock(side_effect=full_gate)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    result = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        quality_first=True, reference_crf=26, grain_trial=grain_trial,
    )
    assert result["reason"] == ("local_original_banding" if banding_failure else "quality_size_sample_only")
    assert result["recipe"]["av1_crf"] == (39 if grain_trial else 38.25)
    assert result["recipe"]["quality_first_native720_h264_ref26_60"] is True
    assert not result["recipe"].get("quality_first_native720_h264_ref26")
    assert result["budget_seconds"] == 540
    candidates = [argv for name, argv in launched if name == "candidate.mkv"]
    count = 1 if banding_failure else 3
    assert len(candidates) == count == scout.await_count == full_scout.await_count
    assert sum(name == "source.mkv" for name, _ in launched) == count
    for argv in candidates:
        assert argv[argv.index("-preset") + 1] == ("4" if grain_trial else "3")
        params = argv[argv.index("-svtav1-params") + 1]
        if grain_trial:
            assert params == ("crf=39:lp=1:lookahead=8:hierarchical-levels=2:tune=0:"
                              "qp-scale-compress-strength=3:tf-strength=0:film-grain=4:film-grain-denoise=0")
        else:
            assert params == "crf=38.25:lp=1:lookahead=8:hierarchical-levels=2:tune=1:qp-scale-compress-strength=3:tf-strength=0"
    assert all(not row["direct_source"] for row in result["findings"])
    report = preview.format_av1_adaptive_preview(result)
    assert "Native 720p BT.709 trial requires" in report
    assert ("film grain 4, denoise off" in report) is grain_trial
    assert not list(workspace.iterdir())



@pytest.mark.asyncio
async def test_h264_ref26_60_quality_first_does_not_change_default_preview(monkeypatch, tmp_path):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    source["video_streams"][0]["r_frame_rate"] = source["video_streams"][0]["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "preview_offsets", lambda _: [])
    proposal = Mock(side_effect=AssertionError("default preview cannot select a quality-first recipe"))
    monkeypatch.setattr(preview, "_quality_first_native720_proposal", proposal)
    runner = AsyncMock()
    report = await preview.run_av1_adaptive_preview(
        source_path, tmp_path / "work", runner=runner, probe_profile=AsyncMock(return_value=source),
        full=True, reference_crf=26,
    )
    assert report["reason"] == "insufficient_sample_span"
    assert report["recipe"]["av1_crf"] == 42
    assert report["recipe"].get("av1_preset", 9) == 9
    assert not report["recipe"].get("quality_first_native720_h264_ref26_60")
    assert report["budget_seconds"] == 120
    proposal.assert_not_called()
    runner.assert_not_awaited()



@pytest.mark.asyncio
@pytest.mark.parametrize("fault,expected", [
    (None, "quality_size_sample_only"), ("retry_size", "sample_size"),
    ("retry_quality", "local_full_quality"), ("original_quality", "local_original_detail"), ("original_banding", "local_original_banding"),
    ("later_size", "sample_size"),
    ("first_quality", "local_full_quality"), ("memory", "memory_headroom"),
])
async def test_quality_first_h264_ref28_60_size_retry_first_window_only(
    monkeypatch, tmp_path, fault, expected,
):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    source["video_streams"][0]["r_frame_rate"] = source["video_streams"][0]["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    alternate = 40.5
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    candidate_crfs = []
    ref_calls = []
    stages = []
    async def bounded(argv, *_args, **_kwargs):
        path = Path(argv[-1])
        size = 10
        if path.name == "source.mkv":
            stages.append(path)
        elif path.name == "reference.mkv":
            ref_calls.append(path)
        elif path.name == "candidate.mkv":
            params = argv[argv.index("-svtav1-params") + 1]
            q = float(params.split(":", 1)[0].split("=")[1])
            candidate_crfs.append(q)
            p = int(argv[argv.index("-preset") + 1])
            assert (p, _kwargs["timeout"]) == ((3, 150) if q == alternate else (4, 90))
            if fault == "memory" and q == alternate:
                raise preview.ProbeHeadroomError("controlled memory denial")
            if fault == "later_size":
                size = 9 if len(candidate_crfs) == 1 else 11
            elif fault == "first_quality":
                size = 9
            elif q == 41 or fault == "retry_size":
                size = 11
            else:
                size = 9
        path.write_bytes(b"x" * size)
        return "", 3.0 if path.name == "candidate.mkv" else 2.0
    async def witness(path, *_args, **_kwargs):
        assert Path(path) != source_path
        return _mock_sample_profile(path, source), (0, 1, 2)
    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "full_evidence_required"})
    full_result = {"status": "rejected" if fault in ("first_quality", "retry_quality", "original_quality", "original_banding")
                   else "full_sample_passed", "weak_frames": 0}
    if fault == "original_quality":
        full_result["original_detail"] = {"status": "rejected", "weak_frames": 1}
    if fault == "original_banding":
        full_result["original_detail"] = {"status": "rejected", "weak_frames": 0,
                                          "five_metric_status": "full_sample_passed",
                                          "banding": {"status": "rejected"}}
    full_scout = AsyncMock(return_value=full_result)
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)
    monkeypatch.setattr(preview, "_full_quality_window", full_scout)
    report = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        reference_crf=28, quality_first=True,
    )
    assert report["reason"] == expected
    if fault == "later_size":
        assert candidate_crfs == [41, 41] and len(stages) == len(ref_calls) == 2
        assert scout.await_count == full_scout.await_count == 1
        assert report["budget_seconds"] == 420
        assert all("size_retry" not in row for row in report["findings"])
    elif fault == "first_quality":
        assert candidate_crfs == [41] and len(stages) == len(ref_calls) == 1
        assert scout.await_count == full_scout.await_count == 1
        assert report["budget_seconds"] == 420
        assert "size_retry" not in report["findings"][0]
    elif fault is None:
        assert candidate_crfs == [41, alternate, alternate, alternate]
        assert len(stages) == len(ref_calls) == 3
        assert scout.await_count == full_scout.await_count == 3
        assert report["recipe"]["av1_crf"] == alternate and report["recipe"]["av1_preset"] == 3
        assert report["budget_seconds"] == 780
        assert "one P3 CRF40.5 retry" in preview.format_av1_adaptive_preview(report)
        assert report["findings"][0]["size_retry"] == {
            "crf": 41, "preset": 4, "replacement_crf": alternate, "replacement_preset": 3, "candidate_bytes": 11, "candidate_encode_seconds": 3.0,
        }
        assert all("size_retry" not in row for row in report["findings"][1:])
        assert report["observed_projected_net_saving_seconds"] < 0
    else:
        assert candidate_crfs == [41, alternate] and len(stages) == len(ref_calls) == 1
        assert scout.await_count == full_scout.await_count == int(fault in ("retry_quality", "original_quality", "original_banding"))
        if fault != "memory":
            assert report["findings"][0]["size_retry"]["replacement_crf"] == alternate
    assert not list(workspace.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,expected", [
    (None, "quality_size_sample_only"),
    ("negative_window", "quality_size_sample_only"),
    ("secondary_weak", "quality_size_sample_only"),
    ("retry_size", "sample_size"),
    ("retry_quality", "local_full_quality"),
    ("retry_original", "local_original_detail"),
    ("retry_banding", "local_original_banding"),
    ("first_original", "local_original_detail"),
    ("first_banding", "local_original_banding"),
    ("first_psnr", "local_psnr"),
    ("malformed", "local_full_quality"),
    ("later_quality", "local_full_quality"),
    ("size_then_quality", "local_full_quality"),
    ("memory", "memory_headroom"),
    ("retry_deadline", "preview_deadline"),
    ("stage_changed", "stage_verification"),
    ("reference_changed", "reference_changed"),
    ("candidate_changed", "candidate_changed"),
    ("source_changed", "source_changed"),
])
async def test_quality_first_h264_ref28_60_filtered_retry_is_single_bounded_recipe(
    monkeypatch, tmp_path, fault, expected,
):
    source_path = tmp_path / "input.mkv"
    source_path.write_bytes(b"neutral")
    workspace = tmp_path / "work"
    source = _native720_hevc8_integer30()
    source["vcodec"] = source["video_streams"][0]["codec_name"] = "h264"
    source["fps"] = 60
    source["r_frame_rate"] = source["avg_frame_rate"] = "60/1"
    source["video_streams"][0]["r_frame_rate"] = source["video_streams"][0]["avg_frame_rate"] = "60/1"
    tags = {key: "bt709" for key in ("color_space", "color_transfer", "color_primaries")}
    source.update(tags)
    source["video_streams"][0].update(tags)
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    monkeypatch.setattr(preview, "_order_preview_offsets", AsyncMock(return_value=[9, 30, 51]))
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe",
                        AsyncMock(side_effect=lambda cmd: (cmd, None)))
    candidate_crfs = []
    reference_paths = []
    stage_paths = []
    budgets = []
    base_budget = preview._preview_budget_seconds

    def tracked_budget(recipe, **kwargs):
        value = base_budget(recipe, **kwargs)
        budgets.append(value)
        return value

    monkeypatch.setattr(preview, "_preview_budget_seconds", tracked_budget)

    async def bounded(argv, *_args, **kwargs):
        path = Path(argv[-1])
        size = 10
        if path.name == "source.mkv":
            stage_paths.append(path)
        elif path.name == "reference.mkv":
            reference_paths.append(path)
        elif path.name == "candidate.mkv":
            params = argv[argv.index("-svtav1-params") + 1]
            q = float(params.split(":", 1)[0].split("=")[1])
            candidate_crfs.append(q)
            p = int(argv[argv.index("-preset") + 1])
            assert (p, kwargs["timeout"]) == {41: (4, 90), 34.75: (2, 90), 40.5: (3, 150)}[q]
            if fault == "memory" and q == 34.75:
                raise preview.ProbeHeadroomError("controlled memory denial")
            if fault == "retry_deadline" and q == 34.75:
                raise TimeoutError("controlled retry deadline")
            size = 11 if ((fault == "size_then_quality" and q == 41)
                          or (fault == "retry_size" and q == 34.75)) else 9
        path.write_bytes(b"x" * size)
        return "", 3.0 if path.name == "candidate.mkv" else 2.0

    async def witness(path, *_args, **_kwargs):
        return _mock_sample_profile(path, source), (0, 1, 2)

    monkeypatch.setattr(preview, "_run_bounded", bounded)
    monkeypatch.setattr(preview, "_sample_witness", witness)
    monkeypatch.setattr(preview, "_sample_video_packet_bytes", _mock_packet_witness)
    scout = AsyncMock(return_value={"status": "rejected" if fault == "first_psnr" else "full_evidence_required"})
    monkeypatch.setattr(preview, "run_shared_psnr_scout", scout)

    attempts = 0
    filtered_loss = {"status": "rejected", "weak_frames": 1, "negative_second_windows": {"vmaf": 1}}
    original_loss = {"status": "rejected", "original_detail": {"status": "rejected", "weak_frames": 1}}
    banding_loss = {"status": "rejected", "original_detail": {
        "status": "rejected", "five_metric_status": "full_sample_passed", "banding": {"status": "rejected"}}}

    async def fidelity(src, ref, cand, *_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if fault == "later_quality":
                return {"status": "full_sample_passed"}
            if fault == "first_original":
                return original_loss
            if fault == "first_banding":
                return banding_loss
            if fault == "malformed":
                return {"status": "rejected", "weak_frames": None, "negative_second_windows": "bad"}
            if fault == "negative_window":
                return {"status": "rejected", "weak_frames": 0, "negative_second_windows": {"vmaf_v1": 1}}
            if fault == "secondary_weak":
                return {"status": "rejected", "weak_frames": 0, "secondary_vmaf": {"weak_frames": 1}}
            if fault in ("stage_changed", "reference_changed", "candidate_changed", "source_changed"):
                changed = {"stage_changed": src, "reference_changed": ref,
                           "candidate_changed": cand, "source_changed": source_path}[fault]
                Path(changed).write_bytes(b"changed longer content")
            return filtered_loss
        if fault in ("later_quality", "retry_quality"):
            return filtered_loss
        if fault == "retry_original":
            return original_loss
        if fault == "retry_banding":
            return banding_loss
        return {"status": "full_sample_passed", "weak_frames": 0}

    monkeypatch.setattr(preview, "_full_quality_window", fidelity)
    report = await preview.run_av1_adaptive_preview(
        source_path, workspace, runner=AsyncMock(), probe_profile=AsyncMock(return_value=source),
        reference_crf=28, quality_first=True,
    )
    assert report["reason"] == expected
    assert not list(workspace.iterdir())
    did_retry = fault in (None, "negative_window", "secondary_weak", "retry_size",
                          "retry_quality", "retry_original", "retry_banding", "memory", "retry_deadline")
    if fault == "size_then_quality":
        assert candidate_crfs == [41, 40.5]
        assert 600 not in budgets and report["budget_seconds"] == 780
        assert "discarded_quality_retry" not in report
    elif did_retry:
        assert candidate_crfs[:2] == [41, 34.75]
        assert all(q == 34.75 for q in candidate_crfs[1:])
        assert report["recipe"]["quality_first_native720_h264_ref28_60_quality_retry"] is True
        assert not report["recipe"].get("quality_first_native720_h264_ref28_60_size_retry")
        assert report["budget_seconds"] == 600 and budgets.count(600) == 1
        retry = report["discarded_quality_retry"]
        assert (retry["offset"], retry["crf"], retry["replacement_crf"]) == (9, 41, 34.75)
        assert retry["filtered_quality"]["status"] == "rejected"
        assert all(row.get("size_retry") is None for row in report["findings"])
        if expected == "quality_size_sample_only":
            assert report["status"] == "quality_size_sample_evidence"
            assert len(stage_paths) == len(reference_paths) == len(report["findings"]) == 3
            assert candidate_crfs == [41, 34.75, 34.75, 34.75]
            assert attempts == 4 and scout.await_count == 4
            assert all(row["candidate_bytes"] == 9 for row in report["findings"])
            assert "one P2 CRF34.75 quality retry" in preview.format_av1_adaptive_preview(report)
        else:
            assert len(stage_paths) == len(reference_paths) == 1
    else:
        assert all(q == 41 for q in candidate_crfs)
        assert len(candidate_crfs) == (2 if fault == "later_quality" else 1)
        assert report["budget_seconds"] == 420 and 600 not in budgets
        assert "discarded_quality_retry" not in report


@pytest.mark.asyncio
@pytest.mark.parametrize(("quality_first", "reference_crf"), [(False, 26), (True, 28)])
async def test_grain_trial_wrong_reference_or_mode_never_probes(tmp_path, quality_first, reference_crf):
    runner = AsyncMock()
    probe = AsyncMock()
    report = await preview.run_av1_adaptive_preview(
        tmp_path / "unused", tmp_path / "work", runner=runner, probe_profile=probe,
        quality_first=quality_first, reference_crf=reference_crf, grain_trial=True,
    )
    assert report["status"] == "inconclusive" and report["reason"] == "grain_trial_scope"
    runner.assert_not_awaited()
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_grain_trial_wrong_source_never_encodes(monkeypatch, tmp_path):
    path = tmp_path / "input.mkv"
    path.write_bytes(b"neutral")
    source = _native720_hevc8_integer30()
    monkeypatch.setattr(media_timing, "visual_track_seek_window", lambda _: (0, 60))
    runner = AsyncMock()
    report = await preview.run_av1_adaptive_preview(
        path, tmp_path / "work", runner=runner, probe_profile=AsyncMock(return_value=source),
        quality_first=True, reference_crf=26, grain_trial=True,
    )
    assert report["status"] == "inconclusive" and report["reason"] == "grain_trial_scope"
    assert report["recipe"] is None and not report["findings"]
    runner.assert_not_awaited()
