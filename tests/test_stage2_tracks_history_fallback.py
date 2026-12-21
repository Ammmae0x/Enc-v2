"""Stage 2 tests for /tracks stream picker, /history ledger, HW-to-SW fallback, and smart remux."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot import local_hdb
from bot.config import _bot, conf
from bot.utils import history_utils, local_db_utils, track_utils, ui_utils
from bot.workers.auto.transcode import execute_encode_with_fallback
from bot.workers.encoders.encode import (
    FFmpegProgressState,
    detect_hw_encoder_failure,
    maybe_prepare_smart_remux,
    rewrite_hw_to_sw_command,
)
from bot.workers.handlers import e_callbacks, manage, media_tools


@pytest.fixture(autouse=True)
def _reset_stage2_state():
    track_utils._TRACK_SESSIONS.clear()
    _bot.pending_next_map = None
    _bot.job_map_overrides.clear()
    yield
    track_utils._TRACK_SESSIONS.clear()
    _bot.pending_next_map = None
    _bot.job_map_overrides.clear()


def test_tracks_picker_map_override_and_callback_sizes():
    meta = {
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "hevc", "height": 1080, "tags": {"language": "und"}},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "jpn"}},
            {"index": 2, "codec_type": "audio", "codec_name": "ac3", "channels": 6, "tags": {"language": "eng"}},
            {"index": 3, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "eng"}},
            {"index": 4, "codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
        ]
    }
    picked = track_utils.extract_picker_streams(meta)
    assert len(picked) == 4  # skips attached cover art
    assert [p["index"] for p in picked] == [0, 1, 2, 3]

    # Deselect audio index 2 -> map should skip 0:2
    picked[2]["selected"] = False
    map_args = track_utils.build_map_args_from_selection(picked)
    assert map_args == ["-map", "0:0", "-map", "0:1", "-map", "0:3"]

    tok = track_utils.create_track_session(
        owner_id=123456789,
        src="in.mkv",
        display_name="Episode.mkv",
        work_dir="temp/trk_test",
        streams=picked,
        has_telegram_media=True,
    )
    kb = track_utils.build_tracks_keyboard(tok, track_utils.get_track_session(tok))
    for row in kb:
        for btn in row:
            d = ui_utils.get_button_data_str(btn)
            assert len(d.encode("utf-8")) <= 48

    # Apply map override cleanly onto list argv & string shell cmd
    base_argv = ["ffmpeg", "-i", "dl.mkv", "-preset", "ultrafast", "-c:v", "libx265", "-map", "0:v", "-map", "0:a", "out.mkv", "-y"]
    overridden = track_utils.apply_map_override(base_argv, map_args)
    assert overridden == [
        "ffmpeg", "-i", "dl.mkv", "-preset", "ultrafast", "-c:v", "libx265",
        "-map", "0:0", "-map", "0:1", "-map", "0:3", "out.mkv", "-y",
    ]


@pytest.mark.asyncio
async def test_tracks_callbacks_toggle_save_queue_remux_and_cleanup(tmp_path):
    owner_id = int(conf.OWNER.split()[0])
    work_dir = tmp_path / "trk_work"
    work_dir.mkdir()
    src = work_dir / "ep.mkv"
    src.write_bytes(b"MKVDATA")

    streams = [
        {"index": 0, "type": "video", "rel_index": 0, "codec": "HEVC", "lang": "UND", "extra": "1080p", "selected": True},
        {"index": 1, "type": "audio", "rel_index": 0, "codec": "AAC", "lang": "JPN", "extra": "2ch", "selected": True},
        {"index": 2, "type": "subtitle", "rel_index": 0, "codec": "ASS", "lang": "ENG", "extra": "", "selected": True},
    ]
    tok = track_utils.create_track_session(
        owner_id=owner_id,
        src=str(src),
        display_name="ep.mkv",
        work_dir=str(work_dir),
        streams=streams,
        reply_msg_info=(-100999, 77),
        has_telegram_media=True,
    )

    def _q(data):
        q = MagicMock()
        q.from_user = SimpleNamespace(id=owner_id)
        q.message = SimpleNamespace(
            chat=SimpleNamespace(id=-100999),
            id=88,
            edit=AsyncMock(),
            edit_text=AsyncMock(),
            delete=AsyncMock(),
        )
        q.data = data
        q.id = f"cb_{data}"
        q.answer = AsyncMock()
        return q

    # 1. Toggle track #1 off
    q_tog = _q(f"trk_t_{tok}_1")
    with patch("bot.workers.handlers.media_tools.edit_message", AsyncMock()) as m_edit:
        await e_callbacks.tracks_picker_callback(None, q_tog)
        assert streams[1]["selected"] is False
        m_edit.assert_awaited_once()

    # 2. Save map for next encode cleans session & sets pending_next_map
    q_save = _q(f"trk_s_{tok}")
    with patch("bot.workers.handlers.media_tools.edit_message", AsyncMock()):
        await e_callbacks.tracks_picker_callback(None, q_save)
    assert track_utils.pop_effective_job_map() == ["-map", "0:0", "-map", "0:2"]
    assert track_utils.get_track_session(tok) is None
    assert not work_dir.exists()

    # 3. Queue encode with map override populates job_map_overrides & cleans temp work_dir
    work_dir2 = tmp_path / "trk_work2"
    work_dir2.mkdir()
    tok2 = track_utils.create_track_session(
        owner_id=owner_id,
        src=str(src),
        display_name="ep.mkv",
        work_dir=str(work_dir2),
        streams=streams,
        reply_msg_info=(-100999, 55),
        has_telegram_media=True,
    )
    fake_pyro = MagicMock()
    fake_pyro.get_messages = AsyncMock(return_value=SimpleNamespace(id=55, chat=SimpleNamespace(id=-100999), video=True))
    q_queue = _q(f"trk_q_{tok2}")
    with patch("bot.workers.handlers.queue.pencode", AsyncMock()) as m_pencode, \
         patch("bot.workers.handlers.media_tools.edit_message", AsyncMock()):
        await e_callbacks.tracks_picker_callback(fake_pyro, q_queue)
        m_pencode.assert_awaited_once()
    assert track_utils.pop_effective_job_map((-100999, 55)) == ["-map", "0:0", "-map", "0:2"]
    assert not work_dir2.exists()


@pytest.mark.asyncio
async def test_encode_history_persistence_and_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    await history_utils.clear_encode_history()

    with patch("bot.utils.db_utils.database", None):
        await history_utils.record_encode_history(
            name="Episode_01_[HEVC].mkv",
            input_bytes=1_000_000_000,
            output_bytes=350_000_000,
            elapsed_s=125.0,
            remuxed=False,
            fallback=True,
        )
        await history_utils.record_encode_history(
            name="Episode_02_[HEVC].mkv",
            input_bytes=1_000_000_000,
            output_bytes=450_000_000,
            elapsed_s=75.0,
            remuxed=True,
            fallback=False,
        )

    assert os.path.isfile(local_hdb)
    # Reload into clean _bot.encode_history dict from pickle
    _bot.encode_history.clear()
    local_db_utils.load_local_db()
    assert _bot.encode_history["total_jobs"] == 2
    assert _bot.encode_history["total_input_bytes"] == 2_000_000_000
    assert _bot.encode_history["total_output_bytes"] == 800_000_000
    assert len(_bot.encode_history["records"]) == 2

    rep = history_utils.format_history_report(limit=10)
    assert "<b>Completed Jobs:</b> <code>2</code>" in rep
    assert "60.0%" in rep
    assert "⚡Remux" in rep
    assert "🔄SW" in rep

    ev = MagicMock()
    ev.sender_id = int(conf.OWNER.split()[0])
    ev.chat_id = -1001
    ev.id = 10
    ev.reply = AsyncMock()
    with patch("bot.utils.db_utils.database", None):
        await media_tools.history_cmd(ev, "", None)
        assert "Completed Jobs:" in ev.reply.await_args.args[0]
        await media_tools.history_cmd(ev, "clear", None)
        assert _bot.encode_history["total_jobs"] == 0


def test_hw_sw_fallback_detection_and_command_rewriting():
    st_zero = FFmpegProgressState()
    hw_cmd = [
        "ffmpeg", "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
        "-i", "in.mkv", "-vf", "scale_vaapi=w=1280:h=720:format=nv12,hwupload",
        "-c:v", "hevc_nvenc", "-preset", "p4", "-cq", "26", "-rc", "vbr_hq", "out.mkv", "-y",
    ]
    assert detect_hw_encoder_failure(
        "[hevc_nvenc @ 0x1] Cannot load libcuda.so.1\nError initializing output stream",
        st_zero,
        hw_cmd,
    ) is True

    # >0 frames encoded MUST NOT trigger startup HW fallback
    st_mid = FFmpegProgressState()
    st_mid.frame = 240
    assert detect_hw_encoder_failure("Cannot load libcuda.so.1", st_mid, hw_cmd) is False

    # CPU command MUST NOT trigger HW fallback
    sw_orig = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-crf", "27", "out.mkv", "-y"]
    assert detect_hw_encoder_failure("No such file or directory", st_zero, sw_orig) is False

    sw_cmd, pair = rewrite_hw_to_sw_command(hw_cmd)
    assert pair == ("hevc_nvenc", "libx265")
    assert "-hwaccel" not in sw_cmd
    assert "-hwaccel_output_format" not in sw_cmd
    assert "-rc" not in sw_cmd
    assert "libx265" in sw_cmd
    assert "-crf" in sw_cmd and sw_cmd[sw_cmd.index("-crf") + 1] == "26"
    assert sw_cmd[sw_cmd.index("-preset") + 1] == "medium"
    assert sw_cmd[sw_cmd.index("-vf") + 1] == "scale=1280:720"


@pytest.mark.asyncio
async def test_execute_encode_with_fallback_retries_once_and_notifies(tmp_path):
    orig_fb = _bot.hw_sw_fallback
    _bot.hw_sw_fallback = True
    started_cmds = []
    out_file = tmp_path / "out.mkv"
    out_file.write_bytes(b"PARTIAL")

    def _make_enc(*args, **kwargs):
        call_no = len(started_cmds) + 1
        enc = MagicMock()
        enc.is_cancelled = False
        enc._progress_state = FFmpegProgressState()
        if call_no == 1:
            enc.process = SimpleNamespace(returncode=1)
            enc.get_stderr_text = lambda: "No NVENC capable devices found"
        else:
            enc.process = SimpleNamespace(returncode=0)
            enc.get_stderr_text = lambda: ""
        enc.start = AsyncMock(side_effect=lambda c: started_cmds.append(c))
        enc.callback = AsyncMock()
        enc.await_completion = AsyncMock(return_value=(b"", b"No NVENC capable devices found"))
        return enc

    msg_t = MagicMock()
    op = MagicMock()
    try:
        with patch("bot.workers.auto.transcode.encoder", side_effect=_make_enc), \
             patch("bot.workers.auto.transcode.tg_gate.safe_edit_message", AsyncMock()) as m_edit:
            enc_final, _, _, final_cmd, fb_used = await execute_encode_with_fallback(
                cmd=["ffmpeg", "-i", "in.mkv", "-c:v", "hevc_nvenc", "-cq", "26", str(out_file), "-y"],
                dl="in.mkv",
                out=str(out_file),
                enc_id="-1001:5",
                sender=SimpleNamespace(id=1, first_name="A"),
                sender_id=1,
                msg_t=msg_t,
                op=op,
                input_duration=60.0,
                stime=100.0,
            )

        assert fb_used is True
        assert enc_final.process.returncode == 0
        assert len(started_cmds) == 2
        assert "libx265" in final_cmd
        assert m_edit.await_count == 2  # Notified both msg_t and op
        assert "hevc_nvenc" in m_edit.await_args_list[0].args[1]
        assert not out_file.exists()  # Partial output wiped before retry
    finally:
        _bot.hw_sw_fallback = orig_fb


@pytest.mark.asyncio
async def test_smart_remux_and_parse_toggles():
    assert conf.SMART_REMUX_IF_MATCH is False
    assert conf.HW_SW_FALLBACK is True

    cmd = ["ffmpeg", "-i", "in.mkv", "-preset", "ultrafast", "-c:v", "libx265", "-crf", "27", "-c:a", "aac", "out.mkv", "-y"]
    # Matches hevc without filters and within bitrate budget -> swaps to -c:v copy and drops -crf/-preset
    remuxed_cmd, did, note = maybe_prepare_smart_remux(cmd, {"vcodec": "hevc", "vbitrate_bps": 1_500_000})
    assert did is True
    assert remuxed_cmd[remuxed_cmd.index("-c:v") + 1] == "copy"
    assert "-crf" not in remuxed_cmd
    assert "-preset" not in remuxed_cmd
    assert "hevc" in note and "-> copy" in note

    # Missing bitrate fails closed when max_kbps > 0
    _, did_nobps, _ = maybe_prepare_smart_remux(cmd, {"vcodec": "hevc"})
    assert did_nobps is False

    # Codec mismatch (h264 -> libx265) does NOT remux
    _, did_mis, _ = maybe_prepare_smart_remux(cmd, {"vcodec": "h264", "vbitrate_bps": 1_500_000})
    assert did_mis is False

    # Video filter present (-vf) refuses remux
    cmd_vf = ["ffmpeg", "-i", "in.mkv", "-vf", "scale=-2:720", "-c:v", "libx265", "out.mkv", "-y"]
    _, did_vf, _ = maybe_prepare_smart_remux(cmd_vf, {"vcodec": "hevc", "vbitrate_bps": 1_500_000})
    assert did_vf is False

    # Test /parse smart_remux toggle
    orig_sr = _bot.smart_remux
    ev = MagicMock()
    ev.sender_id = int(conf.OWNER.split()[0])
    ev.chat_id = -1001
    ev.id = 99
    ev.reply = AsyncMock()
    ev.delete = AsyncMock()
    try:
        with patch("bot.workers.handlers.manage.msg_sleep_delete", AsyncMock()) as m_sleep:
            await manage.discap(ev, "smart_remux on", None)
            assert _bot.smart_remux is True
            assert "enabled Smart Remux" in m_sleep.await_args.args[1]
    finally:
        _bot.smart_remux = orig_sr
