"""Regression suite for Batch 1 Stability & Hardening (Audit Findings #1-#12)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import (
    bot_utils,
    history_utils,
    msg_utils,
    os_utils,
    sample_utils,
    track_utils,
)
from bot.utils.ui_utils import get_button_url

# ---------------------------------------------------------------------------
# Finding #1: Shutdown task self-cancellation & disconnect resilience
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_background_tasks_excludes_current_task_and_disconnects():
    cancelled_sibling = False

    async def sibling():
        nonlocal cancelled_sibling
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_sibling = True
            raise

    sib_task = bot_utils.track_background_task(sibling(), name="sib")

    async def caller():
        return await bot_utils.cancel_background_tasks(timeout=1.0)

    caller_task = bot_utils.track_background_task(caller(), name="caller")
    count = await caller_task
    assert count == 1
    assert cancelled_sibling is True
    assert sib_task.cancelled() or sib_task.done()

    # on_termination stops the sole runtime client even if cancel_background_tasks raises CancelledError
    from bot.startup import after

    fake_pyro = MagicMock()
    fake_pyro.stop = AsyncMock()
    fake_tele = MagicMock()
    fake_tele.stop = AsyncMock()
    with patch.object(after, "pyro", fake_pyro), \
         patch.object(after, "tele", fake_tele), \
         patch.object(after, "kill_all_active_encoders", AsyncMock()), \
         patch.object(after, "cancel_prefetch", MagicMock()), \
         patch.object(after, "cancel_background_tasks", AsyncMock(side_effect=asyncio.CancelledError())), \
         patch.object(after, "scheduler", SimpleNamespace(running=False)):
        await after.on_termination(exit_process=False)
    fake_pyro.stop.assert_awaited_once()
    fake_tele.stop.assert_not_awaited()


# ---------------------------------------------------------------------------
# Finding #2 & #3: HW->SW libsvtav1/pix_fmt, /crftest filters, sample odd dims
# ---------------------------------------------------------------------------


def test_rewrite_hw_to_sw_libsvtav1_presets_and_hw_pix_fmt():
    from bot.workers.encoders.encode import (
        map_preset_for_sw_codec,
        rewrite_hw_to_sw_command,
    )

    assert map_preset_for_sw_codec("libsvtav1", "veryfast") == "10"
    assert map_preset_for_sw_codec("libsvtav1", "fast") == "8"
    assert map_preset_for_sw_codec("libsvtav1", "medium") == "6"
    assert map_preset_for_sw_codec("libsvtav1", "slow") == "4"
    assert map_preset_for_sw_codec("libsvtav1", "bogus_preset") == "8"

    hw_cmd = [
        "ffmpeg", "-hwaccel", "vaapi", "-vaapi_device", "/dev/dri/renderD128",
        "-i", "in.mkv", "-vf", "scale_vaapi=w=1280:h=720,hwupload",
        "-pix_fmt", "vaapi", "-c:v", "av1_vaapi", "-preset", "p3",
        "-global_quality", "30", "out.mkv", "-y",
    ]
    sw_cmd, pair = rewrite_hw_to_sw_command(hw_cmd)
    assert pair == ("av1_vaapi", "libsvtav1")
    assert sw_cmd[sw_cmd.index("-c:v") + 1] == "libsvtav1"
    assert sw_cmd[sw_cmd.index("-preset") + 1] == "8"
    assert sw_cmd[sw_cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert sw_cmd[sw_cmd.index("-crf") + 1] == "30"
    assert sw_cmd[sw_cmd.index("-vf") + 1] == "scale=1280:720"

    # cuda / qsv / d3d11 / dxva2_vld also rewrite, while yuv420p10le is preserved
    for fmt in ("cuda", "qsv", "dxva2_vld", "d3d11"):
        res, _ = rewrite_hw_to_sw_command(["ffmpeg", "-i", "in.mkv", "-pix_fmt", fmt, "-c:v", "hevc_nvenc", "o.mkv"])
        assert res[res.index("-pix_fmt") + 1] == "yuv420p"
    res10, _ = rewrite_hw_to_sw_command(["ffmpeg", "-i", "in.mkv", "-pix_fmt", "yuv420p10le", "-c:v", "hevc_nvenc", "o.mkv"])
    assert res10[res10.index("-pix_fmt") + 1] == "yuv420p10le"


def test_extract_base_settings_and_crf_template_global_quality():
    s1 = sample_utils.extract_base_encoder_settings(
        'ffmpeg -i "{}" -vf scale=-2:720 -c:v libsvtav1 -preset medium -crf 32 "{}"'
    )
    assert s1["vcodec"] == "libsvtav1"
    assert s1["preset"] == "6"
    assert s1["vf"] == "scale=-2:720"

    s2 = sample_utils.extract_base_encoder_settings('ffmpeg -i "{}" -c:v libsvtav1 -crf 30 "{}"')
    assert s2["preset"] == "8"

    upd = sample_utils.build_crf_updated_template(
        'ffmpeg -i "{}" -c:v hevc_qsv -global_quality 24 "{}"', 28
    )
    assert "-global_quality 28" in upd

    ins = sample_utils.build_crf_updated_template('ffmpeg -i "{}" -c:v hevc_qsv "{}"', 27)
    assert "-global_quality 27" in ins


@pytest.mark.asyncio
async def test_crftest_hw_fallback_and_mkv_intermediate_slices(tmp_path):
    src = tmp_path / "ep.mkv"
    src.write_bytes(b"SRC")
    work = tmp_path / "crftest"

    captured = []

    async def fake_exec(argv, timeout=300.0):
        captured.append(argv)
        out_p = argv[-1]
        Path(out_p).parent.mkdir(parents=True, exist_ok=True)
        Path(out_p).write_bytes(b"x" * 100_000)
        return 0, "", ""

    meta = {"duration": 300.0, "width": 1920, "height": 1080, "size_bytes": 100_000_000, "has_audio": False, "audio_streams": [], "chapters": []}
    with patch("bot.utils.sample_utils.probe_media_details", AsyncMock(return_value=meta)), \
         patch("bot.utils.sample_utils.run_subprocess_exec", side_effect=fake_exec):
        await sample_utils.run_crftest(
            str(src),
            str(work),
            [26],
            'ffmpeg -vaapi_device /dev/dri/renderD128 -i "{}" -vf "scale_vaapi=w=1280:h=720,hwupload" -c:v hevc_vaapi -global_quality 24 "{}"',
        )

    slice_cmds = [c for c in captured if "slice_" in c[-1]]
    assert slice_cmds and all(c[-1].endswith(".mkv") for c in slice_cmds)
    enc_cmds = [c for c in captured if "crf_26.mp4" in c[-1]]
    assert len(enc_cmds) == 1
    assert enc_cmds[0][enc_cmds[0].index("-c:v") + 1] == "libx265"
    assert enc_cmds[0][enc_cmds[0].index("-vf") + 1] == "scale=1280:720"


@pytest.mark.asyncio
async def test_sample_even_scaling_fps_mode_and_fast_mkv_fallback(tmp_path):
    opts_full = sample_utils.SampleOptions(resolution=0, crf=24, stamp=False)
    argv0 = sample_utils.build_sample_segment_args(
        "in.mkv", 10.0, 5.0, str(tmp_path / "seg_000.mp4"), opts_full, has_audio=True
    )
    assert "scale=trunc(iw/2)*2:trunc(ih/2)*2" in argv0[argv0.index("-vf") + 1]
    assert "-vsync" not in argv0
    assert argv0[argv0.index("-fps_mode") + 1] == "cfr"
    assert argv0[argv0.index("-fpsmax") + 1] == "60"

    # Fast mode writes .mkv slices and falls back cleanly to .mkv when MP4 mux rejects codec
    src = tmp_path / "ep.mkv"
    src.write_bytes(b"MKV")
    work = tmp_path / "fast_work"
    calls = []

    async def fake_exec(argv, timeout=300.0):
        calls.append(argv)
        out_p = argv[-1]
        Path(out_p).parent.mkdir(parents=True, exist_ok=True)
        if out_p.endswith(".mp4"):
            return 1, "", "Could not find tag for codec flac in stream #1"
        Path(out_p).write_bytes(b"MKVDATA")
        return 0, "", ""

    meta = {"duration": 200.0, "width": 1279, "height": 719, "size_bytes": 50_000_000, "has_audio": True, "audio_streams": [], "chapters": []}
    with patch("bot.utils.sample_utils.probe_media_details", AsyncMock(return_value=meta)), \
         patch("bot.utils.sample_utils.run_subprocess_exec", side_effect=fake_exec):
        out_p, _, _ = await sample_utils.generate_sample_montage(
            str(src), str(work), sample_utils.SampleOptions(segments=2, clip_duration=4.0, fast=True)
        )
    assert out_p.endswith("_sample.mkv")
    assert Path(out_p).is_file()
    assert any(c[-1].endswith("seg_000.mkv") for c in calls)


# ---------------------------------------------------------------------------
# Finding #4: /tracks Telethon Event, queue rejection, apply_map_override, TTL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tracks_telethon_remux_queue_reject_quoted_override_and_multipass(tmp_path):
    from bot.workers.handlers import media_tools

    # 1. apply_map_override with spaces & parentheses in quoted paths
    cmd_str = 'ffmpeg -i "in (1).mkv" -c:v libx265 -map 0:v "out folder/Ep (01) [720p].mkv" -y'
    res_str = track_utils.apply_map_override(cmd_str, ["-map", "0:0", "-map", "0:2"])
    out_idx = res_str.find("out folder/Ep (01) [720p].mkv")
    map_idx = res_str.find("-map 0:2")
    assert 0 < map_idx < out_idx

    # 2. HTTP URL button label omits "Queue Encode Now"
    tok_url = track_utils.create_track_session(
        owner_id=123456789,
        src="https://example.com/ep.mkv",
        display_name="ep.mkv",
        work_dir=str(tmp_path / "url_work"),
        streams=[{"index": 0, "type": "video", "rel_index": 0, "codec": "HEVC", "lang": "UND", "extra": "1080p", "selected": True}],
        has_telegram_media=False,
    )
    kb_url = track_utils.build_tracks_keyboard(tok_url, track_utils.get_track_session(tok_url))
    btn_texts = [b.text for row in kb_url for b in row]
    assert "💾 Save Map for Next /l" in btn_texts
    assert "➕ Queue Encode Now" not in btn_texts
    track_utils.pop_track_session(tok_url, cleanup_dir=True)

    # 3. peek_effective_job_map preserves override until clear_job_map_override
    _bot.job_map_overrides[(-100, 12)] = ["-map", "0:0", "-map", "0:1"]
    assert track_utils.peek_effective_job_map((-100, 12)) == ["-map", "0:0", "-map", "0:1"]
    assert track_utils.peek_effective_job_map((-100, 12)) == ["-map", "0:0", "-map", "0:1"]
    track_utils.clear_job_map_override((-100, 12))
    assert track_utils.peek_effective_job_map((-100, 12)) is None

    # 4. action == "q" pops override and keeps session if pencode rejects (returns False)
    dl_mock = MagicMock()
    dl_mock.clean_download = AsyncMock()
    work_dir = tmp_path / "trk_q"
    work_dir.mkdir()
    tok_q = track_utils.create_track_session(
        owner_id=123456789,
        src=str(work_dir / "ep.mkv"),
        display_name="ep.mkv",
        work_dir=str(work_dir),
        streams=[{"index": 0, "type": "video", "rel_index": 0, "codec": "HEVC", "lang": "UND", "extra": "1080p", "selected": True}],
        reply_msg_info=(-100, 99),
        has_telegram_media=True,
        download_obj=dl_mock,
    )
    q_ev = MagicMock()
    q_ev.from_user = SimpleNamespace(id=123456789)
    q_ev.sender_id = 123456789
    q_ev.chat_id = -100
    q_ev.message = None
    q_ev.message_id = 500
    q_ev.id = "9999999999999"
    q_ev.data = f"trk_q_{tok_q}"
    q_ev.answer = AsyncMock()

    fake_pyro = MagicMock()
    fake_pyro.get_messages = AsyncMock(return_value=SimpleNamespace(id=99, chat=SimpleNamespace(id=-100)))
    with patch("bot.workers.handlers.queue.pencode", AsyncMock(return_value=False)):
        await media_tools.tracks_callback(fake_pyro, q_ev)
    assert (-100, 99) not in _bot.job_map_overrides
    assert track_utils.get_track_session(tok_q) is not None  # preserved for retry

    # 5. action == "m" with Telethon CallbackQuery (message=None) never passes Event as reply_target
    q_ev.data = f"trk_m_{tok_q}"
    captured_reply_targets = []

    class FakeUp:
        is_cancelled = False
        upload_error = None

        def __init__(self, *a, **kw):
            pass

        async def start(self, cid, path, up_msg, thum, cap, reply_target, **kw):
            captured_reply_targets.append((up_msg, reply_target))
            return SimpleNamespace(id=777)

    async def fake_remux_exec(argv, timeout=600.0):
        Path(argv[-1]).write_bytes(b"REMUXED")
        return 0, "", ""

    fake_pyro.get_messages = AsyncMock(return_value=None)  # simulate non-Pyrogram message unavailability
    with patch("bot.workers.handlers.media_tools.run_subprocess_exec", side_effect=fake_remux_exec), \
         patch("bot.workers.handlers.media_tools.uploader", FakeUp), \
         patch("bot.workers.handlers.media_tools.edit_message", AsyncMock()):
        await media_tools.tracks_callback(None, q_ev)

    assert len(captured_reply_targets) == 1
    assert captured_reply_targets[0][1] is None  # never passed CallbackQuery event as reply_target
    dl_mock.clean_download.assert_awaited_once()
    assert not work_dir.exists()


# ---------------------------------------------------------------------------
# Finding #5 & #6: Upload cancel coordination & terminal edit force/buttons=[]
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_coordinator_aborts_turbo_on_telegram_cancel_and_terminal_edits(tmp_path):
    from bot.workers.handlers import e_callbacks
    from bot.workers.uploaders import coordinator

    # 1. upload_button_callback records _id in u_cancelled()
    up_obj = SimpleNamespace(sender=123456789, is_cancelled=False, canceller=None)
    cb_q = MagicMock()
    cb_q.from_user = SimpleNamespace(id=123456789)
    cb_q.message = SimpleNamespace(chat=SimpleNamespace(id=-100), id=55)
    cb_q.data = "cancel_upload"
    cb_q.answer = AsyncMock()
    _bot.u_cancel.clear()
    try:
        with patch("bot.workers.handlers.e_callbacks.decode", return_value=[up_obj]):
            await e_callbacks.upload_button_callback(None, cb_q)
        assert up_obj.is_cancelled is True
        assert "-100:55" in bot_utils.u_cancelled()
    finally:
        _bot.u_cancel.clear()

    # 2. coordinator launches TG + Turbo concurrently and cancels Turbo on Telegram cancellation
    f_out = tmp_path / "out.mkv"
    f_out.write_bytes(b"DATA")
    turbo_cancelled = False

    async def _slow_turbo(*_a, **_kw):
        nonlocal turbo_cancelled
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            turbo_cancelled = True
            raise

    tg_cancel = coordinator.UploadResult(
        destination="telegram", success=False, state="CANCELLED", error="Upload was cancelled", retryable=False
    )
    with patch.object(conf, "UPLOAD_TARGETS", "telegram,turbo"), \
         patch("bot.workers.uploaders.coordinator._upload_telegram", AsyncMock(return_value=tg_cancel)), \
         patch("bot.workers.uploaders.coordinator._upload_turbo", side_effect=_slow_turbo):
        stage = await coordinator.upload_to_all(
            filepath=str(f_out), chat_id=-100, reply_msg=None, thumb=None,
            caption="cap", message=None, sender_id=123456789, _id="-100:55",
        )
    assert stage.telegram.state == "CANCELLED"
    assert stage.turbo.state == "CANCELLED"
    assert turbo_cancelled is True

    # 3. Terminal report_failed_download forces immediate edit and clears buttons
    dl_err = SimpleNamespace(is_cancelled=False, canceller=None, download_error="disk full")
    fake_msg = MagicMock()
    fake_msg.chat = SimpleNamespace(id=-100)
    fake_msg.id = 88
    with patch("bot.utils.msg_utils.edit_message", AsyncMock()) as m_edit:
        await msg_utils.report_failed_download(dl_err, fake_msg, "ep.mkv")
        kw = m_edit.call_args.kwargs
        assert kw.get("force") is True
        assert kw.get("min_interval") == 0.0
        assert kw.get("buttons") == []


# ---------------------------------------------------------------------------
# Finding #7 & #12: DB write serialization & history None sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_db_write_serialization_and_history_none_sanitization(tmp_path, monkeypatch):
    from bot.utils import db_utils, local_db_utils

    monkeypatch.chdir(tmp_path)
    q_file = str(tmp_path / "queue.db")
    monkeypatch.setattr(local_db_utils, "local_qdb", q_file)
    monkeypatch.setattr(local_db_utils, "local_hdb", str(tmp_path / "hist.db"))
    monkeypatch.setattr(db_utils, "database", None)

    orig_queue = dict(_bot.queue)
    try:
        _bot.queue.clear()
        _bot.queue[(1, 1)] = ["old.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, None))]
        t1 = asyncio.create_task(db_utils.save2db("queue"))
        await asyncio.sleep(0)
        _bot.queue.clear()
        _bot.queue[(1, 2)] = ["new.mkv", (1, None), ("v", "f", ("tg", "None"), None, (True, None))]
        t2 = asyncio.create_task(db_utils.save2db("queue"))
        await asyncio.gather(t1, t2)

        import pickle
        with open(q_file, "rb") as fh:
            saved = pickle.load(fh)
        assert (1, 2) in saved and (1, 1) not in saved
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_queue)

    # Corrupted None values in encode_history sanitize cleanly
    _bot.encode_history = {
        "total_jobs": None,
        "total_input_bytes": "bad",
        "total_output_bytes": None,
        "total_elapsed_s": None,
        "records": [None, {"name": "clip.mkv", "input_bytes": 1000, "output_bytes": 500, "saved_pct": None}],
    }
    await history_utils.record_encode_history(
        name="ep2.mkv", input_bytes=2000, output_bytes=1000, elapsed_s=5.0
    )
    rep = history_utils.format_history_report()
    assert "<b>Completed Jobs:</b> <code>1</code>" in rep


# ---------------------------------------------------------------------------
# Finding #8, #9, #10, #11, #12: I/O offload, get_filename, cache/prefetch, UI guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crc32_tail_read_and_get_filename_and_cache_separation(tmp_path):
    # crc32 & read_last_n_lines
    sample_f = tmp_path / "sample.bin"
    sample_f.write_bytes(b"line1\nline2\n\xff\xfeline3\n")
    cs = await bot_utils.crc32(str(sample_f))
    assert isinstance(cs, str) and len(cs) >= 1
    tail = os_utils.read_last_n_lines(str(sample_f), 2)
    assert "line2" in tail and "line3" in tail

    # get_filename null safety & sanitization
    msg_anim = SimpleNamespace(
        media="MessageMediaType.ANIMATION",
        video=None, document=None,
        animation=SimpleNamespace(file_name=None),
        audio=None, video_note=None,
        caption="My Show / Part 1: Intro",
    )
    fn = bot_utils.get_filename(msg_anim)
    assert "/" not in fn and ":" not in fn and fn.endswith(".mkv")

    msg_empty = SimpleNamespace(
        media="MessageMediaType.DOCUMENT",
        video=None, document=None, animation=None, audio=None, video_note=None, caption=None,
    )
    assert bot_utils.get_filename(msg_empty).endswith(".mp4")

    # Self-cache vs next-job prefetch isolation
    from bot.workers.downloaders import dl_helpers

    dl_helpers.cancel_prefetch(force=True)
    await dl_helpers.cache_dl(cached=True, active_queue_id=(1, 10))
    assert dl_helpers._self_cached_qid == (1, 10)
    dl_helpers._cache_target_qid = (1, 11)
    assert dl_helpers.cancel_prefetch(target_qid=(1, 10)) is False
    assert dl_helpers._cache_target_qid == (1, 11)
    dl_helpers.clear_self_cache((1, 10))
    assert _bot.cached is True  # did not clear (1, 11) prefetch state
    dl_helpers.cancel_prefetch(force=True)


@pytest.mark.asyncio
async def test_uploader_none_message_and_cross_client_handlers(tmp_path):
    from bot.utils import ani_utils, rss_utils
    from bot.workers.handlers import manage, rebut, stuff
    from bot.workers.handlers import queue as q_handler
    from bot.workers.uploaders.upload import Uploader

    # 1. Uploader handles message=None via pyro.send_video fallback
    v_file = tmp_path / "vid.mp4"
    v_file.write_bytes(b"MP4")
    up = Uploader(sender=123456789, _id="1:2")
    with patch("bot.workers.uploaders.upload.get_video_metadata", AsyncMock(return_value=(10, 1280, 720))), \
         patch("bot.workers.uploaders.upload.prepare_thumbnail", AsyncMock(return_value=None)), \
         patch("bot.workers.uploaders.upload.pyro") as m_pyro:
        m_pyro.send_video = AsyncMock(return_value=SimpleNamespace(id=555))
        res = await up.start(-100, str(v_file), None, None, "cap", None, force_video=True)
        assert res.id == 555
        m_pyro.send_video.assert_awaited_once()

    # 2. vfilter handles short filter.txt without ValueError
    flt_p = tmp_path / "filter.txt"
    flt_p.write_text("only_one_line\n", encoding="utf-8")
    orig_cwd = Path.cwd()
    try:
        import os
        os.chdir(tmp_path)
        ev_flt = MagicMock(sender_id=int(conf.OWNER.split()[0]), reply=AsyncMock())
        with patch.object(manage, "filter_file", str(flt_p)):
            await manage.vfilter(ev_flt, None, None)
        assert "<b>• Remove:</b> <code>only_one_line</code>" in ev_flt.reply.call_args.args[0]
    finally:
        os.chdir(orig_cwd)

    # 3. stuff.start handles missing event.sender & get_entity error
    ev_start = MagicMock(sender=None, sender_id=999999999, is_private=False, reply=AsyncMock())
    ev_start.client = MagicMock(get_entity=AsyncMock(side_effect=RuntimeError("no peer")))
    with patch("bot.workers.handlers.stuff.user_is_owner", return_value=False), \
         patch("bot.workers.handlers.stuff.temp_is_allowed", return_value=False), \
         patch("bot.workers.handlers.stuff.user_is_allowed", return_value=False):
        await stuff.start(ev_start, "", None)
    assert "Hi there" in ev_start.reply.call_args.args[0]

    # 4. listqueue returns early when reply_message returns None
    ev_lq = MagicMock(sender_id=int(conf.OWNER.split()[0]), reply=AsyncMock())
    with patch.dict(_bot.queue, {(1, 1): ["ep.mkv", (1, None), ()]}), \
         patch("bot.workers.handlers.queue.reply_message", AsyncMock(return_value=None)), \
         patch("bot.workers.handlers.queue.queue_status", AsyncMock()) as m_qs:
        await q_handler.listqueue(ev_lq, "", None)
        m_qs.assert_not_awaited()

    # 5. rebut.en_anime replies without file= when img is None
    ev_ani = MagicMock(sender_id=int(conf.OWNER.split()[0]), reply=AsyncMock(), delete=AsyncMock())
    with patch("bot.workers.handlers.rebut.anime_arch", AsyncMock(return_value=(None, "Anime text"))), \
         patch("bot.workers.handlers.rebut.avoid_flood", AsyncMock()) as m_af:
        await rebut.en_anime(ev_ani, "Frieren", None)
        assert m_af.await_args.kwargs == {}

    # 6. ani_utils conconvert handles None/"None" cleanly & send_rss empty chat returns None
    assert ani_utils.conconvert(None) == ""
    assert ani_utils.conconvert("None") == ""
    assert await msg_utils.send_rss("hello", []) is None

    # 6b. convert_buttons_to_telethon preserves switch_inline & user_id buttons
    try:
        from wzgram.types import InlineKeyboardButton, InlineKeyboardMarkup
    except ImportError:
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    kb_pyro = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Switch", switch_inline_query="q"),
            InlineKeyboardButton("Same", switch_inline_query_current_chat="loc"),
            InlineKeyboardButton("User", user_id=42),
            InlineKeyboardButton("Cb", callback_data="ok"),
        ]
    ])
    kb_tele = msg_utils.convert_buttons_to_telethon(kb_pyro)
    assert kb_tele and len(kb_tele[0]) == 4
    assert get_button_url(kb_tele[0][2]) == "tg://user?id=42"

    # 7. rss_monitor never mutates allow_rss_spam on failed/skipped feed
    orig_rss = dict(_bot.rss_dict)
    try:
        _bot.rss_dict.clear()
        _bot.rss_dict["Feed"] = {
            "link": "https://example.com/rss",
            "last_feed": "same",
            "last_title": "same",
            "chat": [None],
            "command": "/l",
            "direct": False,
            "inf": [],
            "exf": [],
            "paused": False,
        }
        _bot.rss_ran_once = False
        fake_feed = SimpleNamespace(entries=[{"title": "same", "link": "same"}])
        with patch.object(conf, "RSS_CHAT", "-100123"), \
             patch("bot.utils.rss_utils.get_html", AsyncMock(return_value="<rss/>")), \
             patch("bot.utils.rss_utils.feedparse", return_value=fake_feed), \
             patch("bot.utils.rss_utils.release_pause_lease", AsyncMock()):
            await rss_utils.rss_monitor()
        assert _bot.rss_dict["Feed"].get("allow_rss_spam") is None
    finally:
        _bot.rss_dict.clear()
        _bot.rss_dict.update(orig_rss)


def test_enquotes_bounded_and_requirements_pins():
    from bot.fun import quotes

    with patch("bot.fun.quotes.RandomWords", side_effect=RuntimeError("offline")), \
         patch("bot.fun.quotes.time.sleep"):
        txt = quotes.enquotes()
    assert "unavailable" in txt.lower()

    req_txt = Path("requirements.txt").read_text(encoding="utf-8")
    assert "apscheduler>=3.10.4,<4.0" in req_txt
    assert "telethon" not in req_txt.lower()
