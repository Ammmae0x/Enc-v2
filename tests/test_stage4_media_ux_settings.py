"""Stage 4 test suite: Smart Encoding Intelligence (P7, P8, P11), /diff (P27), /settings v2 (P29), and /digest (P30)."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf


def _make_owner_event(msg_id: int = 1):
    owner = int(str(conf.OWNER).split()[0])
    ev = MagicMock()
    ev.sender_id = owner
    ev.chat_id = owner
    ev.id = msg_id
    ev.is_reply = False
    ev.reply = AsyncMock(return_value=MagicMock(id=msg_id + 100, chat_id=owner))
    ev.delete = AsyncMock()
    return ev


def _btn_data(btn) -> str:
    raw = getattr(btn, "callback_data", None)
    if raw is None:
        raw = getattr(btn, "data", b"")
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw or "")


# ======================================================================
# P7: Auto HDR10 / HLG -> SDR Tonemapping Guard
# ======================================================================


def test_hdr_tonemap_auto_modes_and_filter_complex():
    from bot.utils.video_filters import maybe_apply_hdr_tonemap

    hdr10_prof = {
        "vcodec": "hevc",
        "width": 3840,
        "height": 2160,
        "bit_depth": 10,
        "color_transfer": "smpte2084",
        "color_primaries": "bt2020",
    }
    hlg_prof = {"vcodec": "hevc", "color_transfer": "arib-std-b67", "color_primaries": "bt2020"}
    sdr_prof = {"vcodec": "h264", "color_transfer": "bt709", "color_primaries": "bt709"}

    # 1. HDR10 + libx264 (8-bit) + auto -> injects hable tonemap before scale
    cmd_x264 = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx264", "-vf", "scale=1280:-2", "out.mp4"]
    out_cmd, note = maybe_apply_hdr_tonemap(cmd_x264, hdr10_prof, hdr_mode="auto")
    assert note is not None and "hable" in note
    vf_val = out_cmd[out_cmd.index("-vf") + 1]
    assert "tonemap=hable:desat=0" in vf_val
    assert vf_val.index("tonemap=hable") < vf_val.index("scale=1280:-2")

    # 2. HDR10 + 10-bit libx265 + auto -> preserves 10-bit HDR (no tonemap!)
    cmd_10bit = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "out.mkv"]
    out_10, note_10 = maybe_apply_hdr_tonemap(cmd_10bit, hdr10_prof, hdr_mode="auto")
    assert out_10 == cmd_10bit and note_10 is None

    # 3. HLG + explicit mobius -> applies mobius tonemap
    cmd_hlg = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-pix_fmt", "yuv420p", "out.mkv"]
    out_mob, note_mob = maybe_apply_hdr_tonemap(cmd_hlg, hlg_prof, hdr_mode="mobius")
    assert note_mob is not None and "mobius" in note_mob
    assert "tonemap=mobius:desat=0" in out_mob[out_mob.index("-vf") + 1]

    # 4. preserve / off / SDR -> untouched
    assert maybe_apply_hdr_tonemap(cmd_x264, hdr10_prof, hdr_mode="preserve")[1] is None
    assert maybe_apply_hdr_tonemap(cmd_x264, hdr10_prof, hdr_mode="off")[1] is None
    assert maybe_apply_hdr_tonemap(cmd_x264, sdr_prof, hdr_mode="auto")[1] is None

    # 5. filter_complex (e.g. PNG watermark) -> safely prepends on [0:v] chain
    cmd_fc = [
        "ffmpeg", "-i", "in.mkv", "-i", "logo.png",
        "-filter_complex", "[0:v][1:v]overlay=10:10[vout]",
        "-map", "[vout]", "-c:v", "libx264", "out.mp4",
    ]
    out_fc, note_fc = maybe_apply_hdr_tonemap(cmd_fc, hdr10_prof, hdr_mode="auto")
    assert note_fc is not None
    fc_val = out_fc[out_fc.index("-filter_complex") + 1]
    assert fc_val.startswith("[0:v]zscale=t=linear:npl=100")
    assert "[vpre1];[vpre1][1:v]overlay=10:10[vout]" in fc_val


# ======================================================================
# P8: Multi-Point Consensus -autocrop & Per-Job Flags
# ======================================================================


def test_consensus_crop_validation_and_before_scale_injection():
    from bot.utils.video_filters import compute_consensus_crop, inject_vf_filter, parse_cropdetect_stderr

    stderr = (
        "[Parsed_cropdetect_0 @ 0x1] x1:0 x2:1919 y1:140 y2:939 w:1920 h:800 x:0 y:140 crop=1920:800:0:140\n"
        "[Parsed_cropdetect_0 @ 0x1] x1:0 x2:1919 y1:140 y2:939 w:1920 h:800 x:0 y:140 crop=1920:800:0:140\n"
    )
    assert parse_cropdetect_stderr(stderr) == (1920, 800, 0, 140)

    # 3 agreeing points within <=4px jitter -> valid crop (~25.9% area reduction)
    crop = compute_consensus_crop(
        [(1920, 800, 0, 140), (1920, 802, 0, 139), (1920, 800, 0, 140)],
        src_width=1920,
        src_height=1080,
    )
    assert crop == "crop=1920:800:0:140"

    # Variable-AR IMAX (>4px disagreement across points) -> skipped (None)
    assert compute_consensus_crop(
        [(1920, 800, 0, 140), (1920, 1080, 0, 0), (1920, 800, 0, 140)],
        src_width=1920,
        src_height=1080,
    ) is None

    # Negligible (<4%) or over-aggressive (>45%) -> skipped (None)
    assert compute_consensus_crop(
        [(1920, 1070, 0, 4), (1920, 1070, 0, 4), (1920, 1070, 0, 4)],
        src_width=1920,
        src_height=1080,
    ) is None
    assert compute_consensus_crop(
        [(800, 400, 560, 340), (800, 400, 560, 340), (800, 400, 560, 340)],
        src_width=1920,
        src_height=1080,
    ) is None

    # Inject strictly BEFORE scale=
    cmd = ["ffmpeg", "-i", "in.mkv", "-vf", "scale=1280:-2", "-c:v", "libx265", "out.mkv"]
    injected = inject_vf_filter(cmd, crop, before_scale=True)
    assert injected[injected.index("-vf") + 1] == "crop=1920:800:0:140,scale=1280:-2"


@pytest.mark.asyncio
async def test_pencode_stores_tonemap_and_autocrop_queue_meta():
    from bot.workers.handlers.queue import _active_queue_uids, pencode

    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    owner = int(str(conf.OWNER).split()[0])
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        _active_queue_uids.clear()

        msg = MagicMock()
        msg.id = 701
        msg.chat = SimpleNamespace(id=owner)
        msg.chat_id = owner
        msg.from_user = SimpleNamespace(id=owner, first_name="Owner")
        msg.caption = None
        msg.empty = False
        msg.document = None
        msg.video = SimpleNamespace(
            file_name="HDR_Movie.mkv", file_unique_id="UID_HDR_1", file_size=2_000_000_000, duration=5400, height=2160
        )
        msg.reply = AsyncMock()

        with patch("bot.workers.handlers.queue.save2db", new=AsyncMock()), \
             patch("bot.workers.handlers.queue.tg_gate.send_status_message", new=AsyncMock(return_value=None)):
            ok = await pencode(msg, args="-tonemap mobius -autocrop")
            assert ok is True
            meta = _bot.queue_meta[(owner, 701)]
            assert meta["tonemap"] == "mobius"
            assert meta["autocrop"] is True
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _active_queue_uids.clear()


# ======================================================================
# P11: Declarative /tracks rule Auto-Selector
# ======================================================================


@pytest.mark.asyncio
async def test_declarative_tracks_rule_policy_and_command(tmp_path):
    from bot.utils.track_utils import build_map_from_track_policy, get_track_policy
    from bot.workers.handlers import settings as settings_mod
    from bot.workers.handlers.media_tools import tracks_cmd

    orig_pol = dict(getattr(_bot, "track_policy", {}) or {})
    tmp_settings = str(tmp_path / ".settings.json")
    try:
        profile = {
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "hevc", "height": 1080, "tags": {}, "disposition": {}},
                {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "eng", "title": "Director Commentary"}, "disposition": {"comment": 1}},
                {"index": 2, "codec_type": "audio", "codec_name": "flac", "channels": 2, "tags": {"language": "jpn"}, "disposition": {}},
                {"index": 3, "codec_type": "audio", "codec_name": "aac", "channels": 6, "tags": {"language": "eng"}, "disposition": {}},
                {"index": 4, "codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "spa"}, "disposition": {}},
                {"index": 5, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "eng"}, "disposition": {}},
                {"index": 6, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle", "tags": {"language": "eng"}, "disposition": {}},
                {"index": 7, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "fre"}, "disposition": {}},
            ]
        }
        policy = {
            "enabled": True,
            "audio_langs": ["jpn", "eng"],
            "drop_commentary": True,
            "max_audio_tracks": 2,
            "sub_langs": ["eng"],
            "drop_pgs_on_mp4": True,
            "default_audio_lang": "jpn",
            "default_sub_lang": "eng",
        }
        args_mp4, note_mp4 = build_map_from_track_policy(profile, policy, out_ext=".mp4")
        # Video 0 (absolute 0:0) + Audio 2 (jpn) + Audio 3 (eng, commentary #1 dropped, spa #4 excluded);
        # Sub 5 (ass) and PGS #6 are both dropped on .mp4 unless mov_text/tx3g is configured.
        assert "-map" in args_mp4
        mapped = [args_mp4[i + 1] for i in range(len(args_mp4) - 1) if args_mp4[i] == "-map"]
        assert mapped == ["0:0", "0:2", "0:3"]
        assert "-disposition:a:0" in args_mp4
        assert "2A(jpn,eng)" in note_mp4

        # When mov_text is configured for .mp4, compatible text sub #5 (ass) is kept
        args_mp4_mov, _ = build_map_from_track_policy(
            profile, policy, out_ext=".mp4", sub_codec="mov_text"
        )
        mapped_mov = [args_mp4_mov[i + 1] for i in range(len(args_mp4_mov) - 1) if args_mp4_mov[i] == "-map"]
        assert mapped_mov == ["0:0", "0:2", "0:3", "0:5"]

        # Safe fallback on `und`-only file: never silently drops all audio!
        und_profile = {
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264", "height": 720, "tags": {}, "disposition": {}},
                {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {}, "disposition": {}},
            ]
        }
        args_und, _ = build_map_from_track_policy(und_profile, policy, out_ext=".mkv")
        mapped_und = [args_und[i + 1] for i in range(len(args_und) - 1) if args_und[i] == "-map"]
        assert mapped_und == ["0:0", "0:1"]

        # CLI `/tracks rule ...` parses & persists cleanly
        ev = _make_owner_event()
        with patch.object(settings_mod, "SETTINGS_FILE", tmp_settings), \
             patch("bot.utils.db_utils.schedule_mongo_mirror"), \
             patch("bot.workers.handlers.media_tools.reply_message", new=AsyncMock()) as rep_mock:
            await tracks_cmd(ev, "rule on audio=ja,en sub=en max_audio=2 drop_commentary=on default_audio=ja", MagicMock())
            rep_mock.assert_awaited_once()
            pol = get_track_policy()
            assert pol["enabled"] is True
            assert pol["audio_langs"] == ["jpn", "eng"]
            assert pol["sub_langs"] == ["eng"]
            assert pol["max_audio_tracks"] == 2
            assert pol["drop_commentary"] is True
            assert pol["default_audio_lang"] == "jpn"
    finally:
        _bot.track_policy = orig_pol


# ======================================================================
# P27: Compact Before -> After /diff Card
# ======================================================================


@pytest.mark.asyncio
async def test_format_encode_diff_and_diff_cmd():
    from bot.utils.ui_utils import format_encode_diff
    from bot.workers.handlers.media_tools import diff_cmd

    in_p = {
        "vcodec": "h264", "width": 1920, "height": 1080, "bit_depth": 10,
        "color_transfer": "smpte2084", "vbitrate_bps": 8_000_000, "duration": 1440.0,
        "audio_tracks": [{"language": "jpn"}, {"language": "eng"}],
        "subtitle_tracks": [{"language": "eng"}, {"language": "ara"}],
    }
    out_p = {
        "vcodec": "hevc", "width": 1280, "height": 720, "bit_depth": 8,
        "color_transfer": "bt709", "vbitrate_bps": 1_800_000, "duration": 1440.0,
        "audio_tracks": [{"language": "jpn"}],
        "subtitle_tracks": [{"language": "eng"}],
    }
    card = format_encode_diff(
        in_p, out_p, input_bytes=1_500_000_000, output_bytes=375_000_000,
        elapsed_s=720.0, filename="Episode_01.mkv", mode_note="HDR→SDR (hable)", as_card=True,
    )
    assert "Encode Diff" in card
    assert "1920x1080" in card and "1280x720" in card
    assert "HDR10" in card and "SDR" in card
    assert "-75.0%" in card and "4.00x smaller" in card
    assert "2.00x realtime" in card

    orig_last = getattr(_bot, "last_encode_diff", None)
    orig_rec = list(getattr(_bot, "recent_encode_diffs", []) or [])
    try:
        _bot.last_encode_diff = card
        _bot.recent_encode_diffs = [card]
        ev = _make_owner_event()
        with patch("bot.workers.handlers.media_tools.reply_message", new=AsyncMock()) as rep_mock:
            await diff_cmd(ev, "")
            rep_mock.assert_awaited_once()
            assert "Episode_01.mkv" in rep_mock.await_args.args[1]
    finally:
        _bot.last_encode_diff = orig_last
        _bot.recent_encode_diffs = orig_rec


# ======================================================================
# P29: Unified /settings v2 (Perf Tab + Export/Import + Live Gate Sync)
# ======================================================================


@pytest.mark.asyncio
async def test_settings_v2_perf_tab_and_export_import(tmp_path):
    from bot.utils.tg_gate import tg_media_gate
    from bot.workers.handlers import settings as settings_mod

    tmp_file = str(tmp_path / ".settings.json")
    orig_snap = settings_mod.snapshot_runtime_settings()
    try:
        # 1. Render Perf tab
        html, btns = settings_mod.render_settings_panel("perf")
        assert "Performance &amp; Video Intelligence" in html
        cb_all = [_btn_data(b) for row in btns for b in row]
        assert "cfg_tab_perf" in cb_all
        assert "cfg_tog_cachedl_perf" in cb_all
        assert "cfg_stp_gfconc_perf" in cb_all
        assert "cfg_tog_aimd_perf" in cb_all
        assert "cfg_stp_hdr_perf" in cb_all
        assert "cfg_tog_autocrop_perf" in cb_all

        # 2. Step GetFile concurrency & toggle AIMD -> live tg_media_gate updates immediately!
        settings_mod.update_runtime_setting("getfile_concurrency", 2, persist=False)
        toast_gf, _, _ = settings_mod.handle_settings_callback_action("cfg_stp_gfconc_perf", settings_path=tmp_file)
        assert "3" in toast_gf
        assert tg_media_gate._getfile_concurrency == 3

        settings_mod.update_runtime_setting("getfile_adaptive", True, persist=False)
        toast_aimd, _, _ = settings_mod.handle_settings_callback_action("cfg_tog_aimd_perf", settings_path=tmp_file)
        assert "OFF" in toast_aimd
        assert tg_media_gate._getfile_adaptive is False

        # Step HDR mode: auto -> hable
        settings_mod.update_runtime_setting("hdr_mode", "auto", persist=False)
        toast_hdr, _, _ = settings_mod.handle_settings_callback_action("cfg_stp_hdr_perf", settings_path=tmp_file)
        assert "hable" in toast_hdr
        assert _bot.hdr_mode == "hable"

        # 3. Export & Import via settings_cmd
        ev = _make_owner_event()
        with patch.object(settings_mod, "SETTINGS_FILE", tmp_file), \
             patch("bot.utils.db_utils.schedule_mongo_mirror"), \
             patch("bot.workers.handlers.settings.reply_message", new=AsyncMock()) as rep_mock:
            await settings_mod.settings_cmd(ev, "export")
            exp_html = rep_mock.await_args.args[1]
            assert "Runtime Settings Export" in exp_html
            assert '"hdr_mode": "hable"' in exp_html

            import_payload = json.dumps({
                "ffmpeg_nice": 15,
                "inter_job_cooldown_sec": 30,
                "auto_crop": True,
                "hdr_mode": "mobius",
                "unknown_bad_key": 999,
            })
            await settings_mod.settings_cmd(ev, f"import {import_payload}")
            imp_html = rep_mock.await_args.args[1]
            assert "Imported <code>4</code> setting(s)" in imp_html
            assert "unknown_bad_key" in imp_html
            assert _bot.ffmpeg_nice == 15
            assert _bot.inter_job_cooldown_sec == 30.0
            assert _bot.auto_crop is True
            assert _bot.hdr_mode == "mobius"
    finally:
        settings_mod.apply_settings_dict(orig_snap)


# ======================================================================
# P30: Scheduled Cairo Daily Digest & 25-Job Quiet Milestone Digest
# ======================================================================


@pytest.mark.asyncio
async def test_daily_digest_and_25_job_quiet_milestone(tmp_path):
    from bot.workers.auto import schedule as sched_mod
    from bot.workers.auto import transcode
    from bot.workers.handlers import settings as settings_mod
    from bot.workers.handlers.media_tools import digest_cmd

    orig_digest = getattr(_bot, "digest_time", "")
    orig_quiet = _bot.quiet_mode
    orig_qstats = dict(getattr(_bot, "quiet_stats", {}) or {})
    orig_q = dict(_bot.queue)
    tmp_file = str(tmp_path / ".settings.json")
    try:
        ev = _make_owner_event()
        with patch.object(sched_mod.window_scheduler, "start"), \
             patch.object(settings_mod, "SETTINGS_FILE", tmp_file), \
             patch("bot.utils.db_utils.schedule_mongo_mirror"), \
             patch("bot.workers.handlers.media_tools.reply_message", new=AsyncMock()) as rep_mock:
            await digest_cmd(ev, "09:30")
            assert _bot.digest_time == "09:30"
            assert sched_mod.window_scheduler.get_job(sched_mod._DIGEST_JOB_ID) is not None

            await digest_cmd(ev, "now")
            digest_html = rep_mock.await_args.args[1]
            assert "Daily Cairo Encode Digest" in digest_html
            assert "Last 24 Hours" in digest_html

            await digest_cmd(ev, "off")
            assert _bot.digest_time == ""
            assert sched_mod.window_scheduler.get_job(sched_mod._DIGEST_JOB_ID) is None

        # 25-job Quiet Mode milestone digest
        _bot.quiet_mode = True
        _bot.queue.clear()
        _bot.queue[(1, 99)] = ["Remaining.mkv", (1, None), ("", "", ("tg", "None"), None, (True, None))]
        _bot.quiet_stats = {
            "ok": 24,
            "failed": 0,
            "saved_bytes": 5 * 1024**3,
            "started_at": time.time() - 3600,
            "dashboard_msg": None,
            "last_dash_edit": 0.0,
            "last_milestone_total": 0,
        }
        send_mock = AsyncMock()
        with patch.object(transcode.tg_gate, "execute", new=send_mock):
            # At 24 jobs -> does NOT fire yet
            assert await transcode._maybe_send_quiet_milestone_digest(12345) is False
            assert send_mock.await_count == 0

            # 25th job completes -> fires milestone!
            _bot.quiet_stats["ok"] = 25
            assert await transcode._maybe_send_quiet_milestone_digest(12345) is True
            assert send_mock.await_count == 1
            assert "25" in send_mock.await_args.args[2]

            # Calling again at 25 does NOT duplicate!
            assert await transcode._maybe_send_quiet_milestone_digest(12345) is False
            assert send_mock.await_count == 1

            # 50th job completes -> fires next milestone!
            _bot.quiet_stats["ok"] = 48
            _bot.quiet_stats["failed"] = 2
            assert await transcode._maybe_send_quiet_milestone_digest(12345) is True
            assert send_mock.await_count == 2
            assert "50" in send_mock.await_args.args[2]
    finally:
        sched_mod.disable_daily_digest(persist=False)
        _bot.digest_time = orig_digest
        _bot.quiet_mode = orig_quiet
        _bot.quiet_stats = orig_qstats
        _bot.queue.clear()
        _bot.queue.update(orig_q)
