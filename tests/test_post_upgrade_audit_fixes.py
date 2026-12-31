"""Regression tests for post-upgrade audit fixes (B1-B19) and test-suite hardening."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import (
    history_utils,
    os_utils,
    queue_query,
    queue_utils,
    telemetry,
    track_utils,
    video_filters,
    watermark_utils,
)
from bot.utils.tg_gate import TelegramMediaGate
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.encoders import encode as encode_mod
from bot.workers.handlers import manage, rebut, settings


@pytest.mark.asyncio
async def test_b1_i5_s_remove_falsy_and_thumb2_not_shadowed(tmp_path, monkeypatch):
    """s_remove skips None/empty paths, thumb2='thumb2.jpg' isn't shadowed, and post-skip cleanup never resurrects."""
    os_utils.s_remove(None, "")
    os_utils.s_remove(None, folders=True)

    transcode.ejob.reset(force=True)
    with monkeypatch.context() as mp:
        mp.setattr(transcode.ejob, "pending", lambda: None)
        ok_st = await transcode._prepare_retry_state((-1001, 1), None, False, None, False, False)
        assert ok_st == (False, False)

    in_f = tmp_path / "in.mkv"
    out_f = tmp_path / "out.mkv"
    in_f.write_bytes(b"0" * 2048)
    out_f.write_bytes(b"1" * 1024)
    owner_id = int(conf.OWNER.split()[0])
    _bot.queue[(-1001, 77)] = [
        "ep.mkv",
        (owner_id, MagicMock(id=77, media=True, empty=False)),
        ("v1", "norm", ("tg", "None"), None, (False, None)),
    ]
    dl_obj = MagicMock(
        path=str(in_f),
        is_cancelled=False,
        download_error=None,
        dl_info=False,
        start=AsyncMock(return_value=str(in_f)),
        un_register=MagicMock(),
        clean_download=AsyncMock(),
    )
    from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

    up_stage = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, state="SUCCESS", message=None),
        turbo=None,
    )
    m_up = AsyncMock(return_value=up_stage)
    with ExitStack() as stack:
        for p in (
            patch.object(transcode.asyncio, "sleep", AsyncMock()),
            patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
            patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
            patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
            patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
            patch.object(transcode, "downloader", return_value=dl_obj),
            patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
            patch.object(transcode, "parse", AsyncMock(return_value=("out.mkv", "Show"))),
            patch.object(transcode, "safe_join_under", side_effect=[str(in_f), str(out_f)]),
            patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Show", "01", "1", "Sub"))),
            patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
            patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "get_file_duration", AsyncMock(return_value=100.0)),
            patch.object(
                transcode,
                "execute_encode_with_fallback",
                AsyncMock(return_value=(MagicMock(process=MagicMock(returncode=0), is_cancelled=False), b"", b"", ["ffmpeg"], False)),
            ),
            patch.object(transcode, "report_encode_status", AsyncMock()),
            patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "enpause", AsyncMock()),
            patch.object(transcode, "file_exists", side_effect=lambda path: path != transcode.mux_file),
            patch.object(transcode, "custcap", AsyncMock(return_value="cap")),
            patch.object(transcode, "upload_to_all", m_up),
            patch.object(transcode, "info", AsyncMock(return_value=None)),
            patch.object(transcode, "record_encode_history", AsyncMock()),
            patch.object(transcode, "forward_", AsyncMock()),
            patch.object(transcode, "save2db", AsyncMock()),
        ):
            stack.enter_context(p)
        await transcode.thing()

    assert m_up.await_args.kwargs["thumb"] == "thumb2.jpg"
    assert (-1001, 77) not in _bot.queue
    assert (-1001, 77) not in transcode._job_attempts
    assert not out_f.exists()


@pytest.mark.asyncio
async def test_b2_i8_force_dup_resolve_source_msg_id(monkeypatch, tmp_path):
    """resolve_source_msg_id parses int and composite `12345_abcd` tokens cleanly for cache_dl."""
    assert queue_utils.resolve_source_msg_id(12345) == 12345
    assert queue_utils.resolve_source_msg_id("12345_a1b2") == 12345
    assert queue_utils.resolve_source_msg_id("bad") is None
    assert queue_utils.resolve_source_msg_id(True) is None

    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    _bot.queue[(-1001, 10)] = ["active.mkv", (1, None), ("v1", "", ("tg", "None"), None, (False, None))]
    _bot.queue[(-1001, "12345_beef")] = ["dup.mkv", (1, None), ("v1", "", ("tg", "None"), None, (False, None))]
    get_msg_mock = AsyncMock(return_value=SimpleNamespace(empty=False, text=None, video=SimpleNamespace(file_id="FID1", file_size=1024), document=None))

    async def _fake_exec(fn, *a, **kw):
        return await get_msg_mock(*a)

    with (
        patch.object(dl_helpers.prefetch_manager, "has_disk_budget", return_value=True),
        patch.object(dl_helpers.tg_gate, "execute", side_effect=_fake_exec),
        patch.object(dl_helpers, "download2", AsyncMock()) as m_dl2,
    ):
        await dl_helpers.cache_dl(active_queue_id=(-1001, 10))
    get_msg_mock.assert_awaited_once_with(-1001, 12345)
    assert m_dl2.await_args.kwargs["target_qid"] == (-1001, "12345_beef")


def test_b3_prefetch_cleanup_orphaned_staging_files(tmp_path):
    """Boot cleanup sweeps orphaned `.prefetch/` staging files while keeping tracked items."""
    pref = tmp_path / ".prefetch"
    pref.mkdir()
    kept = pref / "kept.ready"
    orphan1 = pref / "stale.ready"
    orphan2 = pref / "stale.part"
    kept.write_bytes(b"k" * 100)
    orphan1.write_bytes(b"a" * 300)
    orphan2.write_bytes(b"b" * 200)

    pm = dl_helpers.PrefetchManager()
    pm.ready[(-1001, 1)] = {"ready_path": str(kept), "dl_path": str(tmp_path / "k.mkv"), "size_bytes": 100}
    removed, reclaimed = pm.cleanup_orphaned_staging_files(base_dir=str(tmp_path))
    assert removed == 2
    assert reclaimed == 500
    assert kept.exists()
    assert not orphan1.exists() and not orphan2.exists()


def test_b4_b7_combined_filters_watermark_tracks_no_collision(tmp_path, monkeypatch):
    """Combined /tracks rule + autocrop + HDR + image watermark produces valid single-video filtergraph."""
    from bot.utils.media_profile import parse_ffprobe_payload

    monkeypatch.chdir(tmp_path)
    logo = tmp_path / "fonts" / "wm.png"
    logo.parent.mkdir(exist_ok=True)
    logo.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    profile = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "hevc", "height": 1080, "pix_fmt": "yuv420p10le", "color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc", "tags": {}, "disposition": {}},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "tags": {"language": "jpn"}, "disposition": {}},
        ]
    }
    parsed_prof = parse_ffprobe_payload(profile, "in.mkv")
    pol = {"enabled": True, "audio_langs": ["jpn"], "drop_commentary": False, "max_audio_tracks": 1, "sub_langs": [], "drop_pgs_on_mp4": False, "default_audio_lang": "", "default_sub_lang": ""}
    cmd = ["ffmpeg", "-i", "in.mkv", "-vf", "scale=-2:720", "-c:v", "libx265", "-pix_fmt", "yuv420p", "out.mkv", "-y"]
    map_args, _ = track_utils.build_map_from_track_policy(profile, pol)
    cmd = track_utils.apply_map_override(cmd, map_args)
    cmd = video_filters.inject_vf_filter(cmd, "crop=1920:800:0:140", before_scale=True)
    cmd, hdr_note = video_filters.maybe_apply_hdr_tonemap(cmd, parsed_prof, hdr_mode="auto")
    cmd, wm_note = watermark_utils.apply_watermark_to_ffmpeg_cmd(cmd, {"enabled": True, "mode": "image", "image_path": str(logo), "position": "bottom_right", "opacity": 0.7, "scale_pct": 14})
    assert hdr_note and wm_note
    assert "-vf" not in cmd
    assert "0:0" not in cmd and "0:v:0" not in cmd
    assert "[vout]" in cmd

    # Also test double _insert_into_filter_complex and -lavfi
    fc_cmd = ["ffmpeg", "-i", "in.mkv", "-lavfi", "[0:v]scale=1280:-2[vout]", "-map", "[vout]", "out.mkv"]
    fc1 = video_filters.inject_vf_filter(fc_cmd, "crop=1280:600:0:60")
    assert "-vf" not in fc1
    fc2 = video_filters.inject_vf_filter(fc1, "format=yuv420p")
    graph = fc2[fc2.index("-lavfi") + 1]
    assert "[vpre1]" in graph and "[vpre2]" in graph
    assert graph.count("[vpre1]") == 2 and graph.count("[vpre2]") == 2


@pytest.mark.asyncio
async def test_b5_b6_i7_telemetry_real_prefetch_encoder_and_per_dc_aimd(tmp_path):
    """Health snapshot reads real PrefetchManager, FFmpegProgressState speed, and per-DC AIMD."""
    ready_f = tmp_path / "r.ready"
    ready_f.write_bytes(b"X" * 1024)
    fake_task = MagicMock()
    fake_task.done.return_value = False
    dl_helpers.prefetch_manager.ready[(-1001, 10)] = {"ready_path": str(ready_f), "dl_path": "d.mkv", "size_bytes": 1024}
    dl_helpers.prefetch_manager.in_flight[(-1001, 11)] = fake_task

    enc = encode_mod.Encoder("1:1", SimpleNamespace(id=1), duration=60.0)
    enc._output_file = "Show_01.mkv"
    enc._progress_state.fps = 45.0
    enc._progress_state.speed_factor = 1.75
    enc._progress_state.speed_str = "1.75x"
    encode_mod.register_encoder("1:1", enc)

    gate = TelegramMediaGate()
    gate.configure(getfile_concurrency=3, getfile_min_interval=0.05)
    gate.record_getfile_success(dc_id=2)
    gate.record_getfile_floodwait(10.0, dc_id=4)

    try:
        with patch("bot.utils.tg_gate.tg_media_gate", gate):
            snap = telemetry.collect_health_snapshot()
            html, _ = telemetry.render_health_card()
    finally:
        dl_helpers.prefetch_manager.ready.clear()
        dl_helpers.prefetch_manager.in_flight.clear()
        encode_mod.unregister_encoder("1:1")

    assert snap["prefetch"] == {"ready": 1, "inflight": 1}
    assert snap["media"]["effective_getfile_concurrency"] == 2
    assert snap["media"]["dynamic_getfile_interval"] > 0.05
    assert "1 ready / 1 dl" in html
    assert "1.75x" in html and "xx" not in html
    assert "Active DCs" in html


@pytest.mark.asyncio
async def test_b8_default_template_ewma_roundtrip(monkeypatch):
    """Default-template jobs populate `default:{bucket}` EWMA for queue_utils ETA."""
    _bot.encode_history.clear()
    _bot.queue[(-1001, 1)] = ["ep1.mkv", (1, None), ("v1", "", ("tg", "None"), None, (False, None))]
    _bot.queue_meta[(-1001, 1)] = {"media_seconds": 100.0, "height": 1080}
    with patch("bot.utils.db_utils.save2db2", AsyncMock()):
        await history_utils.record_encode_history(
            name="ep0_sd.mkv",
            input_bytes=1_000_000,
            output_bytes=500_000,
            elapsed_s=20.0,
            media_seconds=100.0,
            dl_seconds=5.0,
            up_seconds=5.0,
            codec="libx265",
            height=480,
        )
        await history_utils.record_encode_history(
            name="ep0_hd.mkv",
            input_bytes=1_000_000,
            output_bytes=500_000,
            elapsed_s=80.0,
            media_seconds=100.0,
            dl_seconds=5.0,
            up_seconds=5.0,
            codec="libx265",
            height=1080,
        )
    assert "default:1080p" in _bot.encode_history["speed_ewma"]
    qt = queue_utils.estimate_queue_totals(_bot.queue)
    # Must use default:1080p (0.8 * 100 + 10 = 90s) rather than flat avg (0.5 * 100 + 10 = 60s)
    assert qt["approx"] is False and qt["total_eta_s"] == 90


@pytest.mark.asyncio
async def test_b11_i6_i9_settings_import_digest_perf_controls_and_qundo_clean(tmp_path):
    """/settings import syncs live digest cron, Perf exposes cgroup/prefetch_max, clean_queue clears qundo."""
    with (
        patch("bot.workers.auto.schedule.configure_daily_digest") as m_cfg,
        patch("bot.workers.auto.schedule.disable_daily_digest") as m_dis,
    ):
        applied, ignored = settings.apply_settings_dict(
            {"digest_time": "22:15", "auto_cgroup_tune": False, "cache_dl_max_items": 4}
        )
        assert "digest_time" in applied and not ignored
        m_cfg.assert_called_once_with("22:15", persist=False)
        assert _bot.auto_cgroup_tune is False
        assert _bot.cache_dl_max_items == 4

        settings.apply_settings_dict({"digest_time": "off"})
        m_dis.assert_called_once_with(persist=False)

    sfile = str(tmp_path / ".settings.json")
    with patch("bot.utils.db_utils.schedule_mongo_mirror"):
        _, html, btns = settings.handle_settings_callback_action("cfg_tog_cgtune_perf", settings_path=sfile)
        assert "Auto Cgroup Tune: ON" in _
        _, html, btns = settings.handle_settings_callback_action("cfg_stp_pfmax_perf", settings_path=sfile)
        assert "Prefetch Max Items: 5" in _ and html and btns

    queue_query.save_queue_undo_snapshot({(-1001, 1): ["x.mkv"]}, {}, "test")
    assert queue_query.peek_queue_undo_snapshot() is not None
    with (
        patch("bot.workers.handlers.manage.save2db", AsyncMock()),
        patch("bot.workers.downloaders.dl_helpers.cancel_prefetch"),
    ):
        await manage._execute_clean_queue()
    assert queue_query.peek_queue_undo_snapshot() is None


@pytest.mark.asyncio
async def test_b12_b19_cropdetect_cancel_kill_escaped_commas_and_logs_err():
    """cropdetect kills ffmpeg on CancelledError; escaped commas split safely; /logs -err & --err match."""
    mock_proc = MagicMock()
    mock_proc.returncode = None
    mock_proc.kill = MagicMock()
    mock_proc.wait = AsyncMock(return_value=-9)
    mock_proc.stderr.read = AsyncMock(side_effect=asyncio.CancelledError())

    with patch("bot.utils.video_filters.asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)):
        with pytest.raises(asyncio.CancelledError):
            await video_filters._probe_crop_at_timestamp("in.mkv", 10.0)
    mock_proc.kill.assert_called_once()
    mock_proc.wait.assert_awaited_once()

    parts = video_filters._split_top_level_commas(r"drawtext=text=a\,b:x=10,scale=-2:720")
    assert parts == [r"drawtext=text=a\,b:x=10", "scale=-2:720"]

    assert rebut._parse_logs_command("-err 15") == ("err_ring", 15, "")
    assert rebut._parse_logs_command("--err 15") == ("err_ring", 15, "")
    assert rebut._parse_logs_command("-e 20") == ("errors", 20, "")
    assert rebut._parse_logs_command("--errors 20") == ("errors", 20, "")
