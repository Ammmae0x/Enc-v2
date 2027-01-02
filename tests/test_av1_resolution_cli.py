"""Explicit retention command parsing, admission, reporting and dispatch."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import os
import sys
import uuid

import pytest

from bot.utils import av1_resolution_cli as cli, av1_resolution_preview as preview
from bot.utils.probe_memory import ProbeHeadroomError


@pytest.mark.parametrize(("args", "offset", "pos", "profile", "workers"), [
    ("--offset 16", 16, [], "q43.75", 2),
    ('--offset 24 "downloads/a b.mkv"', 24, ["downloads/a b.mkv"], "q43.75", 2),
    ("--offset 0 -- file.mkv", 0, ["file.mkv"], "q43.75", 2),
    ("--offset 604800", 604800, [], "q43.75", 2),
    ("--offset 16 --candidate q40 --metric-workers 1 local.mkv", 16, ["local.mkv"], "q40", 1),
    ("--offset 16 --metric-workers 1 --candidate q40", 16, [], "q40", 1),
])
def test_explicit_offset_parser(args, offset, pos, profile, workers):
    assert cli.parse_retention_options(args) == (offset, pos, profile, workers, 30, "q28-la12", "h264-8bit", "mkv")


@pytest.mark.parametrize("args", ["", "16", "--offset", "--offset -1", "--offset 604801",
                                  "--offset 1.5", "--offset １２", "--offset 16 --quality-first",
                                  "--offset 16 a b", '--offset 16 "unclosed',
                                  "--offset 16 --candidate", "--offset 16 --candidate q39",
                                  "--offset 16 --candidate q40 --candidate q43.75",
                                  "--offset 16 --metric-workers 3", "--offset 16 --metric-workers 1 --metric-workers 2"])
def test_invalid_retention_args(args):
    with pytest.raises(ValueError):
        cli.parse_retention_options(args)


@pytest.mark.parametrize(("available", "complete", "allowed"), [
    (767 * 1024**2, True, False), (768 * 1024**2, True, True),
    (None, True, False), (900 * 1024**2, False, False),
])
def test_preflight_uses_fresh_raw_small_cgroup_headroom(monkeypatch, available, complete, allowed):
    requests = []
    def read(**kw):
        requests.append(kw)
        return dict(source="cgroup_v2", explicit_limit=True, effective_limit_bytes=1024**3,
                    available_bytes=available, stat_complete=complete)
    monkeypatch.setitem(sys.modules, "bot.utils.telemetry",
                        SimpleNamespace(read_container_memory=read, require_encode_probe_headroom=lambda *_: None))
    if allowed:
        asyncio.run(cli.require_retention_preview_headroom())
    else:
        with pytest.raises(ProbeHeadroomError):
            asyncio.run(cli.require_retention_preview_headroom())
    assert requests == [{"require_explicit_limit": True, "cache_ttl_s": 0.0}]


def _report(status="full_sample_passed", profile="q43.75", workers=2, fps=30, reference="q28-la12", source_profile="h264-8bit"):
    crf, lookahead, filters = preview.retention_reference_settings(reference)
    metrics = ("vmaf", "float_ssim", "psnr_y", "psnr_cb", "psnr_cr", "vmaf_v1")
    rejected = status == "rejected"
    return dict(report_only=True, status=status, candidate_profile=profile, source_profile=source_profile,
                candidate_crf=profile[1:], metric_workers=workers, fps=fps, sample_seconds=4, sample_frames=4 * fps,
                reference_profile=reference, reference_crf=crf, reference_lookahead=lookahead,
                reference_filter_threads=filters,
                reference_bytes=485559, candidate_bytes=366577,
                sample_offset=16,
                mean_delta={**dict.fromkeys(metrics, 0.0), "vmaf": 5.59374725, "vmaf_v1": 4.15478629},
                worst_second_delta=dict.fromkeys(metrics, 0.0),
                weak_frames=1 if rejected else 0,
                secondary_vmaf={"model": "vmaf_v1.0.16_3d0h", "weak_frames": 0},
                negative_second_windows={k: 0 for k in metrics},
                negative_window_indices={k: [] for k in metrics},
                five_metric_status=status, quality_status=status, size_status="passed",
                banding={"status": "passed", "positive_window_indices": [], "mean_delta": 0.0,
                         "worst_second_delta": 0.0},
                relative_banding={"status": "passed", "positive_window_indices": [], "mean_delta": 0.0,
                                  "worst_second_delta": 0.0, "peak_delta": 0.0, "peak_increased": False},
                reference_encode_seconds=9.17, candidate_encode_seconds=27.48)


def _facade():
    downloader = SimpleNamespace(clean_download=AsyncMock())
    return SimpleNamespace(
        os=os, uuid=uuid, reply_message=AsyncMock(return_value=SimpleNamespace(id=2)),
        edit_message=AsyncMock(), async_rmtree=AsyncMock(),
        _acquire_media_source=AsyncMock(return_value=("input.mkv", "neutral", downloader, None)),
        ui_button=lambda text, data, style: (text, data),
    ), downloader


def test_report_labels_sample_scope_and_all_core_metrics():
    text = cli.format_retention_report(_report())
    assert "-24.50%" in text and "+5.59 / +4.15" in text
    assert "16–20s" in text and "120 frames" in text
    assert "Q43.75" in text and "VMAF workers: 2" in text
    assert "Q40" in cli.format_retention_report(_report(profile="q40", workers=1))
    assert "Active encoder and preset unchanged" in text and "full-video qualification" in text
    assert "REJECT:" in cli.format_retention_report(_report("rejected"))
    bad = _report()
    bad["report_only"] = False
    with pytest.raises(ValueError):
        cli.format_retention_report(bad)


def test_command_runs_only_the_explicit_report_with_cleanup(monkeypatch):
    fac, dl = _facade()
    preflight = AsyncMock()
    runner = AsyncMock(return_value=_report())
    monkeypatch.setattr(cli, "require_retention_preview_headroom", preflight)
    monkeypatch.setattr(preview, "run_av1_resolution_window", runner)
    event = object()
    asyncio.run(cli.run_retention_command(event, "--offset 16 local.mkv", None, fac))
    preflight.assert_awaited_once()
    fac._acquire_media_source.assert_awaited_once()
    assert fac._acquire_media_source.await_args.args[1] == ["local.mkv"]
    runner.assert_awaited_once()
    assert runner.await_args.args[0] == "input.mkv" and runner.await_args.args[2] == 16
    assert runner.await_args.kwargs == {"candidate_profile": "q43.75", "metric_workers": 2, "fps": 30, "reference_profile": "q28-la12", "source_profile": "h264-8bit"}
    assert "PASS:" in fac.edit_message.await_args.args[1]
    assert fac.edit_message.await_args.kwargs["buttons"] == [[("❌ Close", "crfd")]]
    dl.clean_download.assert_awaited_once()
    fac.async_rmtree.assert_awaited_once()


def test_low_headroom_skips_source_acquisition_entirely(monkeypatch):
    fac, dl = _facade()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", AsyncMock(side_effect=ProbeHeadroomError("private")))
    runner = AsyncMock()
    monkeypatch.setattr(preview, "run_av1_resolution_window", runner)
    asyncio.run(cli.run_retention_command(object(), "--offset 16", None, fac))
    fac._acquire_media_source.assert_not_awaited()
    runner.assert_not_awaited()
    dl.clean_download.assert_not_awaited()
    assert "deferred" in fac.edit_message.await_args.args[1]
    assert "private" not in fac.edit_message.await_args.args[1]
    fac.async_rmtree.assert_awaited_once()


@pytest.mark.parametrize("error", [TimeoutError("private path"), ValueError("private data")])
def test_incomplete_measurements_never_pass_and_cleanup(monkeypatch, error):
    fac, dl = _facade()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", AsyncMock())
    monkeypatch.setattr(preview, "run_av1_resolution_window", AsyncMock(side_effect=error))
    asyncio.run(cli.run_retention_command(object(), "--offset 16", None, fac))
    text = fac.edit_message.await_args.args[1]
    assert "PASS:" not in text and "private" not in text and "encoder unchanged" in text
    dl.clean_download.assert_awaited_once()
    fac.async_rmtree.assert_awaited_once()


def test_invalid_command_never_acquires_source(monkeypatch):
    fac, _ = _facade()
    preflight = AsyncMock()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", preflight)
    asyncio.run(cli.run_retention_command(object(), "--offset 1.5", None, fac))
    preflight.assert_not_awaited()
    fac._acquire_media_source.assert_not_awaited()
    fac.reply_message.assert_awaited_once()


@pytest.mark.parametrize("allowed", [True, False])
def test_actual_crftest_dispatch_only_routes_opt_in_after_auth(monkeypatch, allowed):
    import importlib.util
    import bot
    from bot.workers import handlers

    facade = SimpleNamespace(_get_sender_id=lambda _: 1, user_is_allowed=lambda _: allowed,
                             try_delete=AsyncMock())
    monkeypatch.setattr(handlers, "media_tools", facade, raising=False)
    monkeypatch.setattr(bot, "config_lock", object(), raising=False)
    monkeypatch.setitem(sys.modules, "bot.utils.preset_utils", SimpleNamespace(persist_override=None))
    monkeypatch.setitem(sys.modules, "bot.utils.sample_utils", SimpleNamespace(
        MAX_MANUAL_SPLIT_PARTS=20, SplitPartLimitError=ValueError, TrimNoVideoFramesError=ValueError,
        crftest_profile_template=None, crftest_quality_options=None, parse_crftest_profile_args=None))
    invoke = AsyncMock(return_value="report")
    monkeypatch.setattr(cli, "run_retention_command", invoke)
    path = Path(__file__).resolve().parents[1] / "bot/workers/handlers/media_trim.py"
    spec = importlib.util.spec_from_file_location("bot.workers.handlers._retention_dispatch_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    event = object()
    asyncio.run(module.crftest_cmd(event, "retention --offset 16", None))
    if allowed:
        invoke.assert_awaited_once_with(event, "--offset 16", None, facade)
        facade.try_delete.assert_not_awaited()
    else:
        invoke.assert_not_awaited()
        facade.try_delete.assert_awaited_once_with(event)


@pytest.mark.parametrize("matching", [True, False])
def test_explicit_quality_and_low_memory_report_only(monkeypatch, matching):
    fac, dl = _facade()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", AsyncMock())
    report = _report(profile="q40" if matching else "q43.75", workers=1)
    runner = AsyncMock(return_value=report)
    monkeypatch.setattr(preview, "run_av1_resolution_window", runner)
    asyncio.run(cli.run_retention_command(object(), "--offset 16 --candidate q40 --metric-workers 1", None, fac))
    assert runner.await_args.kwargs == {"candidate_profile": "q40", "metric_workers": 1, "fps": 30, "reference_profile": "q28-la12", "source_profile": "h264-8bit"}
    text = fac.edit_message.await_args.args[1]
    if matching:
        assert "Q40" in text and "VMAF workers: 1" in text and "PASS:" in text
    else:
        assert "unavailable" in text and "PASS:" not in text
    dl.clean_download.assert_awaited_once()
    fac.async_rmtree.assert_awaited_once()


def test_explicit_25fps_reference_parser_and_report():
    assert cli.parse_retention_options("--offset 4 --fps 25 --reference q26-la14 --candidate q40") == (
        4, [], "q40", 2, 25, "q26-la14", "h264-8bit", "mkv")
    text = cli.format_retention_report(_report(fps=25, reference="q26-la14"))
    assert "100 frames" in text and "25fps" in text and "Q26/LA14" in text


@pytest.mark.parametrize("args", ["--offset 4 --fps 24", "--offset 4 --fps 25.0",
    "--offset 4 --fps 25 --fps 30", "--offset 4 --reference current",
    "--offset 4 --reference q26-la14 --reference q28-la12", "--offset 4 --fps"])
def test_invalid_explicit_cadence_or_reference(args):
    with pytest.raises(ValueError):
        cli.parse_retention_options(args)


@pytest.mark.parametrize("field,value", [("fps", 30), ("reference_profile", "q28-la12"),
    ("sample_frames", 120), ("reference_crf", "28"), ("reference_lookahead", 12),
    ("reference_filter_threads", 1), ("sample_offset", 4)])
def test_explicit_25fps_report_rejects_wrong_identity(monkeypatch, field, value):
    fac, dl = _facade()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", AsyncMock())
    report = _report(fps=25, reference="q26-la14")
    report[field] = value
    runner = AsyncMock(return_value=report)
    monkeypatch.setattr(preview, "run_av1_resolution_window", runner)
    asyncio.run(cli.run_retention_command(object(), "--offset 16 --fps 25 --reference q26-la14", None, fac))
    assert runner.await_args.kwargs["fps"] == 25 and runner.await_args.kwargs["reference_profile"] == "q26-la14"
    assert "PASS:" not in fac.edit_message.await_args.args[1]
    dl.clean_download.assert_awaited_once()


def test_explicit_hevc10_report_profile_and_cadence():
    assert cli.parse_retention_options("--offset 4 --fps 24 --source-profile hevc10 --reference q26-la14") == (
        4, [], "q43.75", 2, 24, "q26-la14", "hevc10", "mkv")
    text = cli.format_retention_report(_report(fps=24, reference="q26-la14", source_profile="hevc10"))
    assert "96 frames" in text and "Native source: HEVC / yuv420p10le" in text


@pytest.mark.parametrize("args", [
    "--offset 4 --source-profile hevc10", "--offset 4 --source-profile h264-8bit --fps 24",
    "--offset 4 --fps 25 --source-profile hevc10", "--offset 4 --fps 24 --source-profile auto",
    "--offset 4 --fps 24 --source-profile hevc10 --source-profile hevc10",
])
def test_mismatched_or_unknown_native_source_options(args):
    with pytest.raises(ValueError):
        cli.parse_retention_options(args)


@pytest.mark.parametrize("matching", [True, False])
def test_hevc10_command_rejects_wrong_source_profile(monkeypatch, matching):
    fac, dl = _facade()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", AsyncMock())
    report = _report(fps=24, reference="q26-la14", source_profile="hevc10" if matching else "h264-8bit")
    runner = AsyncMock(return_value=report)
    monkeypatch.setattr(preview, "run_av1_resolution_window", runner)
    asyncio.run(cli.run_retention_command(object(), "--offset 16 --fps 24 --source-profile hevc10 --reference q26-la14", None, fac))
    assert runner.await_args.kwargs["source_profile"] == "hevc10"
    assert ("PASS:" in fac.edit_message.await_args.args[1]) is matching
    dl.clean_download.assert_awaited_once()
    fac.async_rmtree.assert_awaited_once()


@pytest.mark.parametrize("field,value", [
    ("weak_frames", 1), ("weak_frames", True), ("weak_frames", -1), ("weak_frames", 121),
    ("secondary_vmaf", {"model": "vmaf_v1.0.16_3d0h", "weak_frames": 1}),
    ("secondary_vmaf", {"model": "unverified", "weak_frames": 0}),
    ("secondary_vmaf", {"model": "vmaf_v1.0.16_3d0h", "weak_frames": False}),
    ("negative_second_windows", {"vmaf": 0}),
    ("negative_window_indices", {"vmaf": []}),
    ("banding", {"status": "passed", "positive_window_indices": [0], "mean_delta": -0.1,
                 "worst_second_delta": 0.01}),
    ("banding", {"status": "passed", "positive_window_indices": [], "mean_delta": 0.01,
                 "worst_second_delta": 0.01}),
    ("size_status", "rejected"), ("quality_status", "rejected"),
    ("five_metric_status", "rejected"), ("candidate_bytes", 485560),
])
def test_formatter_rejects_contradictory_or_incomplete_pass(field, value):
    r = _report()
    r[field] = value
    with pytest.raises(ValueError):
        cli.format_retention_report(r)


@pytest.mark.parametrize("count,indices", [(1, []), (0, [0]), (2, [0, 0]), (1, [4]), (1, [True]), (True, [0])])
def test_formatter_rejects_inconsistent_window_evidence(count, indices):
    r = _report()
    r["negative_second_windows"]["vmaf"] = count
    r["negative_window_indices"]["vmaf"] = indices
    with pytest.raises(ValueError):
        cli.format_retention_report(r)


def test_formatter_explains_true_multi_gate_rejection_without_claiming_pass():
    r = _report(status="rejected")
    r["secondary_vmaf"]["weak_frames"] = 2
    r["negative_second_windows"].update(vmaf=1, float_ssim=1, vmaf_v1=1)
    r["negative_window_indices"].update(vmaf=[0], float_ssim=[0], vmaf_v1=[0])
    r["banding"] = {"status": "rejected", "positive_window_indices": [0],
                    "mean_delta": -0.006, "worst_second_delta": 0.029}
    r["candidate_bytes"] = r["reference_bytes"] + 1
    r["size_status"] = "rejected"
    text = cli.format_retention_report(r)
    assert "REJECT:" in text and "PASS:" not in text
    assert "Weak frames (v0/v1): 1/2" in text and "Negative metric-window cells: 3" in text
    assert "Rejected gates: weak frames, VMAF v0, SSIM, VMAF v1, FR CAMBI, size" in text


@pytest.mark.parametrize("reason", ["size", "FR CAMBI"])
def test_formatter_explains_single_non_fidelity_gate_rejection(reason):
    r = _report()
    r["status"] = "rejected"
    if reason == "size":
        r["candidate_bytes"] = r["reference_bytes"] + 1
        r["size_status"] = "rejected"
    else:
        r["banding"] = {"status": "rejected", "positive_window_indices": [2],
                        "mean_delta": -0.1, "worst_second_delta": 0.01}
        r["quality_status"] = "rejected"
    text = cli.format_retention_report(r)
    assert "REJECT:" in text and "PASS:" not in text
    assert f"Rejected gates: {reason}" in text


def test_formatter_reject_status_must_also_match_evidence():
    r = _report()
    r["status"] = "rejected"
    with pytest.raises(ValueError):
        cli.format_retention_report(r)


def test_formatter_clean_pass_has_no_rejected_gate_line():
    text = cli.format_retention_report(_report())
    assert "PASS:" in text and "Rejected gates:" not in text


@pytest.mark.parametrize("field,metric,value", [
    ("mean_delta", "float_ssim", -0.001), ("worst_second_delta", "vmaf", -0.001),
    ("mean_delta", "psnr_y", float("nan")), ("worst_second_delta", "psnr_cb", float("inf")),
])
def test_formatter_rejects_invalid_or_contradictory_metric_signs(field, metric, value):
    r = _report()
    r[field][metric] = value
    with pytest.raises(ValueError):
        cli.format_retention_report(r)


def test_formatter_allows_negative_window_delta_rounded_to_signed_zero():
    r = _report(status="rejected")
    r["negative_second_windows"]["vmaf"] = 1
    r["negative_window_indices"]["vmaf"] = [0]
    r["worst_second_delta"]["vmaf"] = -0.0
    assert "REJECT:" in cli.format_retention_report(r)


@pytest.mark.parametrize("reason,detail", [
    ("aspect_missing", "does not explicitly declare its sample aspect ratio"),
    ("aspect_not_square", "does not declare square pixels"),
    ("color_unqualified", "lacks complete, consistent color"),
    ("mp4_clock_unqualified", "does not provide an exact supported MP4 clock"),
    ("<private>https://example.com", "Original source profile was not qualified"),
])
def test_retention_original_aspect_explanation_is_fixed_and_cleans_up(monkeypatch, reason, detail):
    from bot.utils.av1_resolution_stage import RetentionSourceProfileError

    fac, dl = _facade()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", AsyncMock())
    monkeypatch.setattr(preview, "run_av1_resolution_window",
                        AsyncMock(side_effect=RetentionSourceProfileError(reason)))
    asyncio.run(cli.run_retention_command(object(), "--offset 16", None, fac))
    text = fac.edit_message.await_args.args[1]
    assert detail in text and "Active encoder unchanged" in text
    assert "PASS:" not in text and "private" not in text and "example.com" not in text
    dl.clean_download.assert_awaited_once()
    fac.async_rmtree.assert_awaited_once()


def test_mp4_container_explicit_only_for_measured_profile():
    assert cli.parse_retention_options("--offset 16 --container mp4 --metric-workers 1") == (
        16, [], "q43.75", 1, 30, "q28-la12", "h264-8bit", "mp4")


@pytest.mark.parametrize("args", [
    "--offset 0 --container auto", "--offset 0 --container", "--offset 0 --container mp4 --container mkv",
    "--offset 0 --container mp4 --fps 25 --source-profile hevc10", "--offset 0 --container mp4 --fps 24",
])
def test_invalid_mp4_container_args(args):
    with pytest.raises(ValueError):
        cli.parse_retention_options(args)


def test_mp4_report_must_witness_packet_size_and_label_container():
    report = _report()
    report.update(container="mp4", reference_packet_bytes=450000, candidate_packet_bytes=350000,
                  packet_size_status="passed")
    text = cli.format_retention_report(report)
    assert "Sample container: MP4 · exact rational clock" in text
    assert "Video packet bytes: 450000 → 350000" in text and "PASS:" in text
    # A candidate may have a smaller file but larger video-packet payload.
    report.update(reference_packet_bytes=340000, packet_size_status="rejected",
                  status="rejected", size_status="rejected")
    text = cli.format_retention_report(report)
    assert "REJECT:" in text and "video packet size" in text
    report["packet_size_status"] = "passed"
    with pytest.raises(ValueError):
        cli.format_retention_report(report)
    report.pop("candidate_packet_bytes")
    with pytest.raises(ValueError):
        cli.format_retention_report(report)


@pytest.mark.parametrize("matching", [True, False])
def test_mp4_command_passes_explicit_route_and_rejects_mismatched_container(monkeypatch, matching):
    fac, dl = _facade()
    monkeypatch.setattr(cli, "require_retention_preview_headroom", AsyncMock())
    report = _report()
    if matching:
        report.update(container="mp4", reference_packet_bytes=450000, candidate_packet_bytes=350000,
                      packet_size_status="passed")
    runner = AsyncMock(return_value=report)
    monkeypatch.setattr(preview, "run_av1_resolution_window", runner)
    asyncio.run(cli.run_retention_command(object(), "--offset 16 --container mp4", None, fac))
    assert runner.await_args.kwargs["container"] == "mp4"
    assert ("PASS:" in fac.edit_message.await_args.args[1]) is matching
    dl.clean_download.assert_awaited_once()
    fac.async_rmtree.assert_awaited_once()


def test_explicit_mp4_hevc10_24fps_report():
    assert cli.parse_retention_options("--offset 16 --container mp4 --fps 24 --source-profile hevc10") == (
        16, [], "q43.75", 2, 24, "q28-la12", "hevc10", "mp4")
    report = _report(fps=24, source_profile="hevc10")
    report.update(container="mp4", reference_packet_bytes=450000, candidate_packet_bytes=350000,
                  packet_size_status="passed")
    text = cli.format_retention_report(report)
    assert "96 frames" in text and "Native source: HEVC / yuv420p10le" in text and "PASS:" in text


def test_explicit_mp4_25fps_h264_reference_and_packet_witness():
    assert cli.parse_retention_options("--offset 16 --container mp4 --fps 25 --reference q26-la14 --candidate q40") == (
        16, [], "q40", 2, 25, "q26-la14", "h264-8bit", "mp4")
    report = _report(fps=25, reference="q26-la14")
    report.update(container="mp4", reference_packet_bytes=450000, candidate_packet_bytes=350000,
                  packet_size_status="passed")
    text = cli.format_retention_report(report)
    assert "100 frames" in text and "25fps" in text and "MP4 · exact rational clock" in text

def test_q385_scope_is_explicit_and_report_identity_checked():
    assert cli.parse_retention_options(
        "--offset 16 --candidate q38.5 --container mp4 --fps 25 --reference q26-la14") == (
        16, [], "q38.5", 2, 25, "q26-la14", "h264-8bit", "mp4")
    report = _report(profile="q38.5", fps=25, reference="q26-la14")
    report.update(container="mp4", reference_packet_bytes=450000, candidate_packet_bytes=350000,
                  packet_size_status="passed")
    text = cli.format_retention_report(report)
    assert "Q38.5" in text and "100 frames" in text and "Active encoder and preset unchanged" in text
    for field, wrong in [("container", "mkv"), ("fps", 30), ("reference_profile", "q28-la12")]:
        altered = dict(report, **{field: wrong})
        with pytest.raises(ValueError, match="Q38.5 retention requires"):
            cli.format_retention_report(altered)
    with pytest.raises(ValueError, match="Mismatched retention candidate identity"):
        cli.format_retention_report(dict(report, candidate_crf="40"))


@pytest.mark.parametrize("args", [
    "--offset 16 --candidate q38.5",
    "--offset 16 --candidate q38.5 --container mp4 --fps 25",
    "--offset 16 --candidate q38.5 --fps 25 --reference q26-la14",
    "--offset 16 --candidate q38.5 --container mp4 --fps 30 --reference q26-la14",
    "--offset 16 --candidate q38.5 --container mp4 --fps 24 --source-profile hevc10 --reference q26-la14",
])
def test_q385_rejects_unmeasured_reference_container_or_cadence(args):
    with pytest.raises(ValueError, match="Q38.5 retention requires"):
        cli.parse_retention_options(args)


def test_q385_native25_one_metric_worker_is_explicit_in_report():
    assert cli.parse_retention_options(
        "--offset 16 --candidate q38.5 --container mp4 --fps 25 --reference q26-la14 --metric-workers 1") == (
        16, [], "q38.5", 1, 25, "q26-la14", "h264-8bit", "mp4")
    report = _report(profile="q38.5", workers=1, fps=25, reference="q26-la14")
    report.update(container="mp4", reference_packet_bytes=450000, candidate_packet_bytes=350000,
                  packet_size_status="passed")
    assert "VMAF workers: 1" in cli.format_retention_report(report)


@pytest.mark.parametrize("fault", ["missing", "positive_peak", "positive_window", "wrong_type"])
def test_formatter_never_hides_relative_banding_regression(fault):
    r = _report()
    if fault == "missing":
        r.pop("relative_banding")
    elif fault == "positive_peak":
        r["relative_banding"]["peak_delta"] = .01
    elif fault == "positive_window":
        r["relative_banding"]["positive_window_indices"] = [2]
    else:
        r["relative_banding"]["peak_increased"] = 1
    with pytest.raises(ValueError):
        cli.format_retention_report(r)


def test_formatter_explains_relative_banding_peak_rejection():
    r = _report()
    r["relative_banding"].update(status="rejected", peak_delta=.98, peak_increased=True)
    r["status"] = r["quality_status"] = "rejected"
    text = cli.format_retention_report(r)
    assert "Full-reference banding: pass" in text
    assert "Banding vs x265: reject" in text
    assert "Rejected gates: CAMBI vs x265" in text
    assert "REJECT:" in text and "PASS:" not in text
