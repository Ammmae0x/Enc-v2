"""Stage 1 Regression Suite: Live Hotfixes (A0-1, A0-2) + Complete Audit Fixes (T1-T14)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.errors import BadRequest, FloodWait

from bot.config import _bot, conf
from bot.startup import after as after_mod
from bot.utils import (
    db_utils,
    history_utils,
    journal_utils,
    media_profile,
    mongo_blob,
    msg_utils,
    preset_utils,
    queue_utils,
    sample_utils,
    target_size,
    ui_utils,
    watermark_utils,
)
from bot.utils import tg_gate as tg_gate_mod
from bot.utils.pyro_compat import types as telethon_tl_types
from bot.utils.time_utils import get_display_tz
from bot.workers.auto import schedule, transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.downloaders.download import Downloader
from bot.workers.encoders import encode as encode_mod
from bot.workers.handlers import manage, media_tools, settings
from bot.workers.uploaders import coordinator
from bot.workers.uploaders.upload import Uploader

# ======================================================================
# A0-1: /get KeyboardButtonCopy compatibility guard
# ======================================================================


def test_a0_1_copy_buttons_safe_when_telethon_lacks_keyboard_button_copy(monkeypatch):
    monkeypatch.delattr(telethon_tl_types, "KeyboardButtonCopy", raising=False)
    monkeypatch.delattr(telethon_tl_types, "InlineButtonTypeCopy", raising=False)
    assert ui_utils.ui_button("📋 Copy Command", copy_text="ffmpeg -i {} {}") is None
    assert ui_utils.build_copy_buttons("📋 Copy Command", "ffmpeg -i {} {}") is None

    # Also verify msg_utils.convert_buttons_to_telethon drops Pyrogram CopyTextButton cleanly
    class _FakeCopy:
        def __init__(self, text):
            self.text = text

    class _FakeBtn:
        def __init__(self, text, copy_text=None, callback_data=None):
            self.text = text
            self.copy_text = copy_text
            self.callback_data = callback_data
            self.url = None

    res = msg_utils.convert_buttons_to_telethon(
        [[_FakeBtn("Copy", copy_text=_FakeCopy("abc")), _FakeBtn("OK", callback_data="noop")]]
    )
    assert res is not None and len(res) == 1 and len(res[0]) == 1


# ======================================================================
# A0-2: Auto-strip Markdown backticks / code fences from FFmpeg templates
# ======================================================================


@pytest.mark.asyncio
async def test_a0_2_sanitize_ffmpeg_template_and_progress_injection(tmp_path):
    raw_fenced = "```bash\nffmpeg -i {} -c:v libx265 -crf 24 {}\n```"
    clean = encode_mod.sanitize_ffmpeg_template(raw_fenced)
    assert clean == "ffmpeg -i {} -c:v libx265 -crf 24 {}"
    assert encode_mod.sanitize_ffmpeg_template("```ffmpeg -i {} {}```") == "ffmpeg -i {} {}"
    assert encode_mod.sanitize_ffmpeg_template("`ffmpeg -i {} {}`") == "ffmpeg -i {} {}"

    # Verify -progress injection succeeds even if template had fences
    argv = transcode._build_ffmpeg_exec("```ffmpeg -i {} -c:v libx265 {}```", "in.mkv", "out.mkv")
    assert argv[0] == "ffmpeg"
    args_with_prog = encode_mod.prepare_ffmpeg_args(argv)
    assert "-progress" in args_with_prog

    # Verify preset_utils.save_preset strips fences on save
    pfile = str(tmp_path / ".presets.json")
    entry = preset_utils.save_preset("clean_test", "```sh\nffmpeg -i {} -c:v libx265 {}\n```", path=pfile)
    assert entry["command"] == "ffmpeg -i {} -c:v libx265 {}"


# ======================================================================
# T1 (A1): Isolated CACHE_DL staging + preemption safety
# ======================================================================


@pytest.mark.asyncio
async def test_t1_prefetch_isolated_staging_never_deletes_foreground_temp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    target_dl = "downloads/episode_01.mkv"
    fg_temp = tmp_path / f"{target_dl}.temp"

    started = asyncio.Event()
    gate = tg_gate_mod.TelegramMediaGate(download_concurrency=1, upload_concurrency=2)

    async def fake_prefetch_dl(*_a, file_name=None, **_kw):
        # Simulate Pyrogram writing to its assigned staging file (isolated .part)
        # and unlinking its own path on BaseException without try/except
        assert ".prefetch" in str(file_name) and str(file_name).endswith(".part")
        p = Path(file_name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"prefetch_chunk")
        started.set()
        try:
            await asyncio.sleep(30.0)
        except BaseException:
            os.remove(file_name)
            raise

    with (
        patch.object(tg_gate_mod, "tg_media_gate", gate),
        patch.object(dl_helpers.tg_gate, "media_download_slot", gate.download_slot),
        patch.object(dl_helpers.pyro, "download_media", side_effect=fake_prefetch_dl),
    ):
        task = await dl_helpers.download2(target_dl, "fid_1", target_qid=(-100, 10))
        assert task is not None
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # Foreground download acquires slot targeting the SAME dl path and creates dl.temp
        async with gate.download_slot(is_prefetch=False):
            fg_temp.write_bytes(b"foreground_data")
            await asyncio.sleep(0.05)
            assert fg_temp.exists() and fg_temp.read_bytes() == b"foreground_data"

        await asyncio.gather(task, return_exceptions=True)
        assert not list((tmp_path / "downloads" / ".prefetch").glob("*.part"))
        assert fg_temp.exists()


# ======================================================================
# T2 (A2, A9): Immutable Queue Manager tokens + stateless qpage_* pagination
# ======================================================================


@pytest.mark.asyncio
async def test_t2_queue_manager_shift_safe_tokens_and_stateless_pagination():
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_attempts = dict(transcode._job_attempts)
    try:
        _bot.queue.clear()
        _bot.queue_meta.clear()
        for mid in range(1, 15):
            _bot.queue[(1, mid)] = [
                f"Episode_{mid:02d}_" + ("x" * 90) + ".mkv",
                (123456789, None),
                ("v1", None, ("tg", "None"), None, (True, None)),
            ]
        transcode._job_attempts[(1, 5)] = 1

        html, btns = queue_utils.render_queue_manager_page(1)
        tok_5 = queue_utils.register_qm_key((1, 5))
        flat_cbs = [ui_utils.get_button_data_str(b) for row in btns for b in row]
        assert any(f"qm_sel_{tok_5}_1" == cb for cb in flat_cbs)

        # Pop index 0 (shifting all subsequent indices!)
        _bot.queue.pop((1, 1))

        q_del = SimpleNamespace(
            sender_id=123456789,
            chat_id=1,
            message_id=99,
            data=f"qm_del_{tok_5}_1".encode(),
            answer=AsyncMock(),
        )
        m_clean_batch = AsyncMock()
        with (
            patch.object(queue_utils, "user_is_allowed", return_value=True),
            patch("bot.utils.batch_utils.clean_batch", m_clean_batch),
            patch("bot.utils.db_utils.save2db", AsyncMock()),
            patch("bot.utils.msg_utils.edit_message", AsyncMock()),
            patch("bot.workers.downloaders.dl_helpers.cancel_prefetch"),
            patch.object(queue_utils, "safe_callback_answer", AsyncMock()),
        ):
            await queue_utils.handle_queue_manage_callback(None, q_del)

        assert (1, 5) not in _bot.queue
        assert (1, 6) in _bot.queue
        assert (1, 5) not in transcode._job_attempts
        m_clean_batch.assert_awaited_once_with(key=(1, 5))

        q_stale = SimpleNamespace(
            sender_id=123456789,
            chat_id=1,
            message_id=99,
            data=f"qm_del_{tok_5}_1".encode(),
        )
        with (
            patch.object(queue_utils, "user_is_allowed", return_value=True),
            patch("bot.utils.msg_utils.edit_message", AsyncMock()),
            patch.object(queue_utils, "safe_callback_answer", AsyncMock()) as m_ans_stale,
        ):
            await queue_utils.handle_queue_manage_callback(None, q_stale)
        assert "already started or removed" in str(m_ans_stale.await_args.args[1]).lower()

        with patch.object(queue_utils.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))):
            q_html, q_btns = await queue_utils.get_queue_msg(page=1)
        assert len(q_html) < 3900
        q_cbs = [ui_utils.get_button_data_str(b) for row in (q_btns or []) for b in row]
        assert any(cb.startswith("qpage_2") for cb in q_cbs)

        ev_page = SimpleNamespace(sender_id=123456789, chat_id=1, message_id=99, data=b"qpage_2")
        with (
            patch.object(queue_utils, "user_is_allowed", return_value=True),
            patch.object(queue_utils.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
            patch.object(queue_utils, "safe_callback_answer", AsyncMock()),
            patch("bot.utils.msg_utils.edit_message", AsyncMock()) as m_edit,
        ):
            await queue_utils.turn_page(ev_page)
        m_edit.assert_awaited_once()
        assert m_edit.await_args.kwargs.get("force") is True
        assert m_edit.await_args.kwargs.get("min_interval") == 0.0
    finally:
        queue_utils.PAGE_NO = 1
        queue_utils.STATUS_START = 1
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        transcode._job_attempts.clear()
        transcode._job_attempts.update(orig_attempts)


# ======================================================================
# T3 (A3): TelegramProgressPublisher CancelledError -> no UnboundLocalError
# ======================================================================


@pytest.mark.asyncio
async def test_t3_progress_publisher_cancelled_error_cleans_in_flight():
    gate = tg_gate_mod.TelegramGate(max_concurrent=2, min_interval=0.0, jitter=0.0, edit_min_interval=0.0)
    gate.safe_edit_message = AsyncMock(side_effect=asyncio.CancelledError())
    pub = tg_gate_mod.TelegramProgressPublisher(gate)
    msg = SimpleNamespace(chat=SimpleNamespace(id=-1001), id=42)

    with pytest.raises(asyncio.CancelledError):
        await pub.report_progress(msg, "Progress 50%", force=True)

    st = pub._states.get((-1001, 42))
    assert st is not None and st["in_flight"] is False


# ======================================================================
# T4 (A4): Watermark output-pos detection, escaping & -map 0 handling
# ======================================================================


def test_t4_watermark_output_pos_escaping_and_map0(tmp_path, monkeypatch):
    base_no_y = ["ffmpeg", "-y", "-i", "in.mkv", "-c:v", "libx265", "-crf", "26", "out.mkv"]
    cfg_txt = {
        **watermark_utils.default_watermark_config(),
        "enabled": True,
        "mode": "text",
        "text": "Anime, Vol [1]; 100%\nLine2",
    }
    out_cmd, _label = watermark_utils.apply_watermark_to_ffmpeg_cmd(base_no_y, cfg_txt)
    assert out_cmd[-1] == "out.mkv"
    crf_idx = out_cmd.index("-crf")
    assert out_cmd[crf_idx + 1] == "26"
    vf_val = out_cmd[out_cmd.index("-vf") + 1]
    assert "\\," in vf_val and "\\;" in vf_val and "\\[" in vf_val and "\\]" in vf_val and "\n" not in vf_val

    monkeypatch.chdir(tmp_path)
    logo = tmp_path / "fonts" / "logo.png"
    logo.parent.mkdir(exist_ok=True)
    logo.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    base_map0 = ["ffmpeg", "-i", "in.mkv", "-map", "0", "-c:v", "libx265", "out.mkv"]
    cfg_img = {
        **watermark_utils.default_watermark_config(),
        "enabled": True,
        "mode": "image",
        "image_path": str(logo),
    }
    img_cmd, _ = watermark_utils.apply_watermark_to_ffmpeg_cmd(base_map0, cfg_img)
    assert img_cmd[-1] == "out.mkv"
    neg_v = img_cmd.index("-0:v")
    vout_i = img_cmd.index("[vout]")
    assert neg_v < vout_i


# ======================================================================
# T5 (A5 + P28): Auto-split % escape, bounded recursion & multi-part forward
# ======================================================================


@pytest.mark.asyncio
async def test_t5_auto_split_percent_escape_recursion_cap_and_multipart_forward(tmp_path):
    src_mkv = tmp_path / "100%_Movie.mkv"
    src_mkv.write_bytes(b"X" * 5000)
    work_dir = str(tmp_path / "split_out")
    seen_argvs: list[list[str]] = []

    async def fake_exec(argv, timeout=None):
        seen_argvs.append(list(argv))
        pat = argv[-1]
        out1 = pat.replace("%%", "%").replace("%02d", "01")
        out2 = pat.replace("%%", "%").replace("%02d", "02")
        Path(out1).write_bytes(b"A" * 400)
        Path(out2).write_bytes(b"B" * 400)
        return 0, "", ""

    with (
        patch.object(sample_utils, "run_subprocess_exec", side_effect=fake_exec),
        patch.object(sample_utils, "TG_BOT_HARD_PART_LIMIT_BYTES", 1000),
    ):
        parts = await sample_utils.split_file_for_telegram_limit(
            str(src_mkv), work_dir, max_part_bytes=1000, duration=120.0
        )
    assert len(parts) == 2
    assert "100%%_Movie [Part %02d].mkv" in seen_argvs[0][-1]
    assert "-map" in seen_argvs[0] and "0:V" in seen_argvs[0] and "0:t?" in seen_argvs[0]

    src_mp4 = tmp_path / "clip.mp4"
    src_mp4.write_bytes(b"X" * 5000)
    seen_argvs.clear()
    with (
        patch.object(sample_utils, "run_subprocess_exec", side_effect=fake_exec),
        patch.object(sample_utils, "TG_BOT_HARD_PART_LIMIT_BYTES", 1000),
    ):
        await sample_utils.split_file_for_telegram_limit(
            str(src_mp4), str(tmp_path / "mp4_out"), max_part_bytes=1000, duration=120.0
        )
    assert "movflags=+faststart" in seen_argvs[0]
    assert "0:t?" not in seen_argvs[0]

    call_count = 0

    async def fake_unsplittable(argv, timeout=None):
        nonlocal call_count
        call_count += 1
        pat = argv[-1]
        out1 = pat.replace("%%", "%").replace("%02d", "01")
        Path(out1).write_bytes(b"Z" * 2000)
        return 0, "", ""

    with (
        patch.object(sample_utils, "run_subprocess_exec", side_effect=fake_unsplittable),
        patch.object(sample_utils, "probe_media_details", AsyncMock(return_value={"duration": 60.0})),
        patch.object(sample_utils, "TG_BOT_HARD_PART_LIMIT_BYTES", 1000),
    ):
        res_parts = await sample_utils.split_file_for_telegram_limit(
            str(src_mkv), str(tmp_path / "unsplittable"), max_part_bytes=1000, duration=60.0
        )
    assert len(res_parts) == 1
    assert call_count <= 3

    p1 = MagicMock(id=101, copy=AsyncMock())
    p2 = MagicMock(id=102, copy=AsyncMock())

    async def _fake_gate_exec(fn, *a, **kw):
        kw.pop("priority", None)
        kw.pop("max_retries", None)
        return await fn(*a, **kw)

    with (
        patch.object(conf, "FCHANNEL", -100999),
        patch.object(conf, "FBANNER", False),
        patch.object(conf, "FSTICKER", ""),
        patch.object(transcode, "f_post", AsyncMock(return_value=(None, ""))),
        patch.object(transcode.tg_gate, "execute", side_effect=_fake_gate_exec),
    ):
        await transcode.forward_("movie.mkv", "encode/movie.mkv", [p1, p2], "mi", None, False, None, "ffmpeg.txt")
    p1.copy.assert_awaited_once_with(chat_id=-100999)
    p2.copy.assert_awaited_once_with(chat_id=-100999)


# ======================================================================
# T6 (A6 + P20): Fast <8s on_termination budget, DB flush & loop stop
# ======================================================================


@pytest.mark.asyncio
async def test_t6_on_termination_fast_budget_flushes_db_and_stops_loop():
    orig_term = after_mod._terminating
    orig_sd = getattr(_bot, "shutting_down", False)
    after_mod._terminating = False
    _bot.shutting_down = False

    async def slow_send(*_a, **_kw):
        await asyncio.sleep(6.0)

    async def slow_kill(grace_timeout=2.5):
        await asyncio.sleep(0.05)

    m_save2db = AsyncMock()
    m_save_settings = MagicMock()
    m_loop_stop = MagicMock()
    loop = asyncio.get_running_loop()
    orig_call_soon = loop.call_soon

    def spy_call_soon(fn, *args, **kwargs):
        if fn == loop.stop:
            m_loop_stop()
            return None
        return orig_call_soon(fn, *args, **kwargs)

    t0 = time.monotonic()
    try:
        with (
            patch.object(after_mod, "kill_all_active_encoders", side_effect=slow_kill),
            patch.object(after_mod, "cancel_prefetch"),
            patch.object(after_mod, "cancel_background_tasks", AsyncMock(return_value=0)),
            patch.object(after_mod.tele, "send_message", side_effect=slow_send),
            patch.object(after_mod.pyro, "stop", AsyncMock()),
            patch.object(after_mod.tele, "disconnect", AsyncMock()),
            patch("bot.utils.db_utils.save2db_queue_and_batches", m_save2db),
            patch("bot.utils.db_utils.save2db2", AsyncMock(return_value=True)),
            patch("bot.workers.handlers.settings.save_settings_store", m_save_settings),
            patch.object(loop, "call_soon", side_effect=spy_call_soon),
        ):
            await after_mod.on_termination(exit_process=True)
        elapsed = time.monotonic() - t0
        assert elapsed < 4.5, f"on_termination took too long: {elapsed:.2f}s"
        assert _bot.shutting_down is True
        assert m_save2db.await_count == 1
        m_save_settings.assert_called_once()
        m_loop_stop.assert_called_once()
    finally:
        after_mod._terminating = orig_term
        _bot.shutting_down = orig_sd


# ======================================================================
# T7 (A7): CancelledError in Downloader.start() & thing()
# ======================================================================


@pytest.mark.asyncio
async def test_t7_downloader_and_thing_cancelled_error_cleanup(tmp_path):
    dl_obj = Downloader(sender=123, _id="1:1")
    dl_obj.clean_download = AsyncMock()
    dl_obj.un_register = MagicMock()
    entered = asyncio.Event()

    async def blocking_dl(*_a, **_kw):
        entered.set()
        await asyncio.sleep(30.0)

    msg = SimpleNamespace(
        id=1,
        chat=SimpleNamespace(id=-1001),
        media=SimpleNamespace(value="video"),
        video=SimpleNamespace(file_id="fid_1", file_size=1024, file_name="a.mkv"),
        document=None,
        audio=None,
        empty=False,
    )

    with (
        patch("bot.workers.downloaders.download.pyro.download_media", side_effect=blocking_dl),
        patch("bot.workers.downloaders.download.code"),
        patch("bot.workers.downloaders.download.decode"),
        patch("bot.workers.downloaders.download.edit_message", AsyncMock()),
        patch("bot.workers.downloaders.download.tg_gate.media_download_slot", tg_gate_mod.tg_gate.media_download_slot),
    ):
        task = asyncio.create_task(dl_obj.start("a.mkv", 0, msg, MagicMock()))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    dl_obj.clean_download.assert_awaited()
    dl_obj.un_register.assert_called()

    dl_file = tmp_path / "in.mkv"
    dl_file.write_bytes(b"raw")
    partial_out = tmp_path / "partial_out.mkv"
    partial_out.write_bytes(b"half")
    jfile = str(tmp_path / ".job_journal.json")
    qid = (-1007, 77)
    journal_utils.record_checkpoint(qid, "DOWNLOADED", pass_index=0, dl_path=str(dl_file), path=jfile)

    orig_q = dict(_bot.queue)
    try:
        _bot.queue.clear()
        _bot.queue[qid] = ["in.mkv", (123456789, MagicMock(media=True, empty=False)), ("v1", None, ("tg", "None"), None, (False, None))]

        with (
            patch.object(transcode, "get_var", return_value=False),
            patch.object(transcode.asyncio, "sleep", AsyncMock()),
            patch.object(transcode, "get_next_processable_job", return_value=(qid, _bot.queue[qid])),
            patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
            patch.object(transcode, "_is_quiet_mode", return_value=True),
            patch.object(transcode, "_update_quiet_dashboard", AsyncMock()),
            patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(id=1, first_name="O"))),
            patch.object(transcode, "safe_join_under", side_effect=lambda d, n: str(dl_file if d == "downloads" else partial_out)),
            patch.object(transcode, "parse", AsyncMock(return_value=("partial_out.mkv", "meta"))),
            patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Show", "1", None, "GRP"))),
            patch.object(transcode, "pos_in_stm", AsyncMock(return_value=(None, None))),
            patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "get_file_duration", AsyncMock(return_value=60.0)),
            patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
            patch.object(transcode, "execute_encode_with_fallback", AsyncMock(side_effect=asyncio.CancelledError())),
            patch.object(transcode.ejob, "pending", return_value="ffmpeg.txt"),
            patch.object(transcode.ejob, "get_template", return_value="ffmpeg -i {} {}"),
            patch.object(journal_utils, "JOURNAL_FILE", jfile),
        ):
            with pytest.raises(asyncio.CancelledError):
                await transcode.thing()

        assert dl_file.exists(), "DOWNLOADED input must survive cancel"
        assert not partial_out.exists(), "Partial encoded output must be deleted on DOWNLOADED cancel"
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        transcode.ejob.reset(force=True)
        transcode.einfo.reset()


# ======================================================================
# T8 (A8): save2db sequence coalescing collapses 50 concurrent writes
# ======================================================================


@pytest.mark.asyncio
async def test_t8_save2db_coalesces_50_concurrent_writes():
    orig_q = dict(_bot.queue)
    orig_db = db_utils.database
    orig_seq = dict(db_utils._db_write_seq)
    orig_written = dict(db_utils._db_written_seq)
    db_utils._db_write_seq.clear()
    db_utils._db_written_seq.clear()

    saved_payloads = []

    def slow_update_one(_flt, doc, upsert=True):
        time.sleep(0.02)
        saved_payloads.append(mongo_blob.decode_mongo_field(fake_qdb, "queue", doc["$set"]["queue"]))

    fake_qdb = MagicMock()
    fake_qdb.find_one.return_value = None
    fake_qdb.update_one = MagicMock(side_effect=slow_update_one)
    try:
        db_utils.database = True
        with patch.object(db_utils, "queuedb", fake_qdb):
            tasks = []
            for i in range(1, 51):
                _bot.queue.clear()
                _bot.queue[(1, i)] = [f"job_{i}.mkv", (1, None), ("v1", None, ("tg", "None"), None, (False, None))]
                tasks.append(asyncio.create_task(db_utils.save2db("queue")))
            await asyncio.gather(*tasks)

        assert fake_qdb.update_one.call_count <= 2
        assert (1, 50) in saved_payloads[-1]
    finally:
        db_utils.database = orig_db
        db_utils._db_write_seq.clear()
        db_utils._db_write_seq.update(orig_seq)
        db_utils._db_written_seq.clear()
        db_utils._db_written_seq.update(orig_written)
        _bot.queue.clear()
        _bot.queue.update(orig_q)


# ======================================================================
# T9 (A11 + P20): Multi-pass index & per-target journal resume
# ======================================================================


@pytest.mark.asyncio
async def test_t9_multipass_idx_and_per_target_journal_resume(tmp_path):
    job = transcode.ejob
    job.reset(force=True)
    job.ins.f1 = True
    job.ins.f2 = True
    assert transcode._compute_pass_index(job) == 0
    job.done()
    assert transcode._compute_pass_index(job) == 1
    job.reset(force=True)

    jfile = str(tmp_path / ".job_journal.json")
    dl = tmp_path / "dl.mkv"
    out = tmp_path / "out.mkv"
    dl.write_bytes(b"raw")
    out.write_bytes(b"enc")
    qid = (-1009, 99)
    journal_utils.record_checkpoint(
        qid, "UPLOADED_TG", pass_index=0, dl_path=str(dl), out_path=str(out),
        template_hash="abc", uploaded_target="telegram", path=jfile
    )
    ckpt = journal_utils.load_valid_checkpoint(qid, pass_index=0, template_hash="abc", path=jfile)
    assert ckpt is not None and "telegram" in ckpt["uploaded_targets"]

    with (
        patch.object(conf, "UPLOAD_TARGETS", ["telegram", "turbo"]),
        patch.object(coordinator, "_upload_telegram", AsyncMock()) as m_tg,
        patch.object(coordinator, "_upload_turbo", AsyncMock(return_value=coordinator.UploadResult(destination="turbo", success=True, state="SUCCESS", video_id="v1"))) as m_tb,
    ):
        stage = await coordinator.upload_to_all(
            str(out), 1, None, None, "cap", None, 1, "1:1",
            skip_targets=set(ckpt["uploaded_targets"]),
        )
    assert m_tg.await_count == 0
    assert m_tb.await_count == 1
    assert stage.overall_status == "SUCCESS"


# ======================================================================
# T10 (A12 + A25): MediaGate shrink drains permits & GetCdnFile/cooldown release
# ======================================================================


@pytest.mark.asyncio
async def test_t10_media_gate_shrink_and_getfile_cdn_and_cooldown():
    gate = tg_gate_mod.TelegramMediaGate(download_concurrency=3, upload_concurrency=2, getfile_concurrency=2)
    gate.configure(download_concurrency=1)
    assert gate.get_status()["active_downloads"] == 0

    active_now = 0
    max_active = 0

    async def worker():
        nonlocal active_now, max_active
        async with gate.download_slot(is_prefetch=False):
            active_now += 1
            max_active = max(max_active, active_now)
            await asyncio.sleep(0.03)
            active_now -= 1

    await asyncio.gather(worker(), worker(), worker())
    assert max_active == 1
    assert gate.get_status()["active_downloads"] == 0

    class GetCdnFile:
        pass

    assert tg_gate_mod._is_getfile_query(GetCdnFile()) is True

    gate._getfile_cooldown_until = time.monotonic() + 0.05
    in_flight_during_sleep = []
    orig_sleep = asyncio.sleep

    async def spy_sleep(sec):
        in_flight_during_sleep.append(gate._getfile_in_flight)
        await orig_sleep(min(sec, 0.01))

    with patch.object(tg_gate_mod.asyncio, "sleep", side_effect=spy_sleep):
        async with gate.getfile_slot():
            assert gate._getfile_in_flight == 1
    assert gate._getfile_in_flight == 0
    assert in_flight_during_sleep and in_flight_during_sleep[0] == 0


# ======================================================================
# T11 (A10 + A24): Uploader caption clamp, spoiler promotion, reply fallback & hoisted probe
# ======================================================================


@pytest.mark.asyncio
async def test_t11_uploader_caption_spoiler_reply_fallback_and_hoisted_probe():
    up = Uploader(sender=123, _id="1:11")
    up.max_retries = 2
    msg = MagicMock()
    msg.reply_video = AsyncMock(
        side_effect=[FloodWait(value=0), BadRequest("MESSAGE_ID_INVALID")]
    )
    reply = MagicMock(id=99, chat=SimpleNamespace(id=123))

    m_meta = AsyncMock(return_value=(120, 1920, 1080))
    m_thumb = AsyncMock(return_value=None)
    m_send_video = AsyncMock(return_value=MagicMock(id=555))

    with (
        patch.object(conf, "UAV", False),
        patch("bot.workers.uploaders.upload.get_video_metadata", m_meta),
        patch("bot.workers.uploaders.upload.prepare_thumbnail", m_thumb),
        patch("bot.workers.uploaders.upload.pyro.send_video", m_send_video),
        patch("bot.workers.uploaders.upload.code"),
        patch("bot.workers.uploaders.upload.decode"),
        patch("bot.workers.uploaders.upload.s_remove"),
        patch("bot.workers.uploaders.upload.edit_message", AsyncMock()),
        patch("bot.workers.uploaders.upload.tg_gate.record_flood_wait", AsyncMock()),
        patch("asyncio.sleep", AsyncMock()),
    ):
        res = await up.start(
            from_user_id=123,
            filepath="video.mkv",
            reply=reply,
            thum=None,
            caption="A" * 1500,
            message=msg,
            has_spoiler=True,
        )

    assert res is not None and res.id == 555
    assert msg.reply_video.await_count == 2
    m_send_video.assert_awaited_once()
    sent_cap = m_send_video.await_args.kwargs["caption"]
    assert len(sent_cap.encode("utf-16-le")) // 2 <= 1024
    assert m_send_video.await_args.kwargs["has_spoiler"] is True
    assert m_meta.await_count == 1
    assert m_thumb.await_count == 1


# ======================================================================
# T12 (A15): Multi-track audio accounting, ceil/1-dec CRF & short clip clamp
# ======================================================================


@pytest.mark.asyncio
async def test_t12_target_size_multitrack_audio_crf_rounding_and_short_clip(tmp_path):
    meta_3audio = {
        "duration": 1000.0,
        "has_audio": True,
        "audio_streams": [
            {"codec_name": "aac", "bit_rate": "128000"},
            {"codec_name": "aac", "bit_rate": "128000"},
            {"codec_name": "aac", "bit_rate": "128000"},
        ],
    }
    b_3 = target_size._estimate_audio_bytes("ffmpeg -i {} -map 0:v -map 0:a -c:a aac -b:a 128k {}", 1000.0, meta_3audio)
    b_1 = target_size._estimate_audio_bytes("ffmpeg -i {} -map 0:v -map 0:a:0 -c:a aac -b:a 128k {}", 1000.0, meta_3audio)
    assert b_3 > b_1 * 2.5

    tpl_x265 = "ffmpeg -i {} -c:v libx265 -b:v 2000k -crf 24 {}"
    out_x265 = sample_utils.build_crf_updated_template(tpl_x265, 25.8)
    assert "25.8" in out_x265 and "-b:v" not in out_x265

    tpl_av1 = "ffmpeg -i {} -c:v libsvtav1 -crf 24 {}"
    out_av1 = sample_utils.build_crf_updated_template(tpl_av1, 25.8)
    assert "-crf 26" in out_av1

    with pytest.raises(ValueError, match="copy"):
        await target_size.estimate_crf_for_target_size("in.mkv", "ffmpeg -i {} -c:v copy {}", 50_000_000, 60.0, str(tmp_path))

    clip = tmp_path / "short.mkv"
    clip.write_bytes(b"0" * 100)

    async def fake_probe_exec(argv, timeout=None):
        t_idx = argv.index("-t")
        assert float(argv[t_idx + 1]) <= 1.5
        Path(argv[-1]).write_bytes(b"X" * 5000)
        return 0, "", ""

    with (
        patch.object(media_profile, "probe_media_profile", AsyncMock(return_value={"duration": 1.5, "has_audio": False, "audio_streams": []})),
        patch.object(target_size, "run_subprocess_exec", side_effect=fake_probe_exec),
    ):
        chosen_crf, est_b, _note = await target_size.estimate_crf_for_target_size(
            str(clip), "ffmpeg -i {} -c:v libx265 -crf 24 {}", 100_000, 1.5, str(tmp_path)
        )
    assert est_b >= 5000


# ======================================================================
# T13 (A17, A23): Validator wrappers/tokens, reply --check, history 0 B & 1-row chart
# ======================================================================


@pytest.mark.asyncio
async def test_t13_validator_and_history_analytics_edge_cases(tmp_path):
    seen = []

    async def fake_run(argv, timeout=None):
        seen.append(list(argv))
        for tok in reversed(argv):
            if str(tok).endswith(".mkv"):
                Path(tok).write_bytes(b"OK_VIDEO")
                break
        return 0, "", ""

    with patch.object(sample_utils, "run_subprocess_exec", side_effect=fake_run):
        ok_wrap, _e_wrap, d_wrap = await preset_utils.validate_ffmpeg_template(
            'nice -n 10 ffmpeg -i {} -c:v libx265 -disposition:a auto -metadata title="This Episode" {}'
        )
        assert ok_wrap is False and "first token" in d_wrap.lower()
        ok, _elapsed, _detail = await preset_utils.validate_ffmpeg_template(
            'ffmpeg -i {} -c:v libx265 -disposition:a auto -metadata title="This Episode" {}'
        )
    assert ok is True
    assert len(seen) == 2
    assert seen[1][0] == "ffmpeg" and "auto" not in seen[1]

    pfile = str(tmp_path / ".presets.json")
    ev = MagicMock(sender_id=123456789)
    reply_src = SimpleNamespace(raw_text="ffmpeg -i {} -c:v libx265 {}")
    ev.get_reply_message = AsyncMock(return_value=reply_src)
    with (
        patch.object(manage, "user_is_owner", return_value=True),
        patch.object(preset_utils, "PRESETS_FILE", pfile),
        patch.object(preset_utils, "validate_ffmpeg_template", AsyncMock(return_value=(True, "ok", 0.1))) as m_val,
        patch.object(manage, "reply_message", AsyncMock()),
    ):
        await manage.preset_cmd(ev, "save mypre --check", None)
    m_val.assert_awaited_once()
    assert preset_utils.get_preset("mypre", path=pfile)["command"] == "ffmpeg -i {} -c:v libx265 {}"

    orig_hist = getattr(_bot, "encode_history", None)
    try:
        now = time.time()
        _bot.encode_history = {
            "total_jobs": 2,
            "total_input_bytes": 1000,
            "total_output_bytes": 1000,
            "total_elapsed_s": 10.0,
            "records": [
                {"name": "old_zero.mkv", "input_bytes": 500, "output_bytes": 500, "encode_seconds": 5.0, "timestamp": 0},
                {"name": "fresh.mkv", "input_bytes": 1000, "output_bytes": 1000, "encode_seconds": 5.0, "timestamp": now - 60},
            ],
        }
        st7 = history_utils.compute_history_analytics("7d", now_ts=now)
        assert st7["count"] == 1
        html, _ = history_utils.format_history_stats_report("7d", now_ts=now)
        assert "0 B" in html
        chart_path = str(tmp_path / "chart.png")
        history_utils.render_history_chart(chart_path, "7d", now_ts=now)
        assert os.path.isfile(chart_path) and os.path.getsize(chart_path) > 0
    finally:
        _bot.encode_history = orig_hist


# ======================================================================
# T14 (A14, A18): Window+Disk overlap & CLI toggle + watermark persistence
# ======================================================================


@pytest.mark.asyncio
async def test_t14_window_disk_overlap_and_cli_settings_watermark_persistence(tmp_path, monkeypatch):
    tz = get_display_tz()
    orig_win = _bot.encode_window
    orig_paused = list(_bot.paused)
    win_file = str(tmp_path / ".window.txt")

    enc_disk = MagicMock(_is_paused=True, _paused_by_disk=True, _paused_by_window=False)
    enc_disk.pause = MagicMock(side_effect=lambda: setattr(enc_disk, "_is_paused", True) or True)
    enc_disk.resume = MagicMock(side_effect=lambda: setattr(enc_disk, "_is_paused", False) or True)
    enc_disk.refresh_progress_card = AsyncMock()

    encode_mod.register_encoder("t14_disk", enc_disk)
    try:
        with patch.object(schedule.window_scheduler, "start"):
            closed_now = datetime(2026, 11, 17, 15, 0, tzinfo=tz)
            schedule.configure_encode_window("23:00-07:00", now=closed_now, path=win_file)
            assert enc_disk._paused_by_window is True

            enc_disk.resume()
            assert enc_disk._is_paused is False
            schedule.reconcile_encode_window(now=closed_now)
            assert enc_disk._is_paused is True
    finally:
        encode_mod.unregister_encoder("t14_disk")
        _bot.encode_window = orig_win
        _bot.paused.clear()
        _bot.paused.extend(orig_paused)

    sfile = str(tmp_path / ".settings.json")
    ev = MagicMock(sender_id=123456789)
    orig_qm = getattr(_bot, "quiet_mode", False)
    orig_as = getattr(_bot, "auto_sample", False)
    orig_ash = getattr(_bot, "auto_sheet", False)
    orig_sr = getattr(_bot, "smart_remux", False)
    try:
        with (
            patch.object(settings, "SETTINGS_FILE", sfile),
            patch("bot.utils.db_utils.save2db2", AsyncMock()),
            patch.object(media_tools, "user_is_owner", return_value=True),
            patch.object(media_tools, "user_is_allowed", return_value=True),
            patch.object(media_tools, "reply_message", AsyncMock()),
            patch.object(manage, "user_is_owner", return_value=True),
            patch.object(manage, "reply_message", AsyncMock()),
            patch.object(manage, "msg_sleep_delete", AsyncMock()),
        ):
            await media_tools.quiet_cmd(ev, "on", None)
            await media_tools.sample_cmd(ev, "-auto on", None)
            await media_tools.sheet_cmd(ev, "-auto on", None)
            await manage.discap(ev, "smart_remux on", None)

            _bot.quiet_mode = False
            _bot.auto_sample = False
            _bot.auto_sheet = False
            _bot.smart_remux = False
            settings.init_settings_on_startup(path=sfile)

            assert _bot.quiet_mode is True
            assert _bot.auto_sample is True
            assert _bot.auto_sheet is True
            assert _bot.smart_remux is True
    finally:
        _bot.quiet_mode = orig_qm
        _bot.auto_sample = orig_as
        _bot.auto_sheet = orig_ash
        _bot.smart_remux = orig_sr

    wm_file = str(tmp_path / ".watermark.json")
    monkeypatch.chdir(tmp_path)
    logo_path = tmp_path / "fonts" / "wm_logo.png"
    logo_path.parent.mkdir(exist_ok=True)
    logo_bytes = b"\x89PNG\r\n\x1a\n" + b"LOGO_DATA" * 16
    logo_path.write_bytes(logo_bytes)
    with patch("bot.utils.db_utils.save2db2", AsyncMock()):
        watermark_utils.save_watermark_config(
            {"enabled": True, "mode": "image", "image_path": str(logo_path)}, path=wm_file
        )
    logo_path.unlink()
    assert not logo_path.exists()
    restored = watermark_utils.restore_watermark_image_if_needed(path=wm_file)
    assert restored is True and logo_path.read_bytes() == logo_bytes


# ======================================================================
# A16: MediaProfile attached_pic skip & rotation width/height swap
# ======================================================================


@pytest.mark.asyncio
async def test_a16_media_profile_skips_attached_pic_and_swaps_rotated_dims(tmp_path):
    vid = tmp_path / "rot.mkv"
    vid.write_bytes(b"video_bytes")
    payload = json.dumps({
        "format": {"duration": "30.0", "bit_rate": "1000000", "size": "11"},
        "streams": [
            {"codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 600, "disposition": {"attached_pic": 1}},
            {"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080, "tags": {"rotate": "90"}, "disposition": {"attached_pic": 0}},
        ],
    })
    media_profile.clear_media_profile_cache()
    with patch("bot.utils.os_utils.enshell", AsyncMock(return_value=(None, payload, ""))):
        prof = await media_profile.probe_media_profile(str(vid), use_cache=False)
    assert prof["vcodec"] == "hevc"
    assert (prof["width"], prof["height"]) == (1080, 1920)
