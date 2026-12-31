"""Regression tests for Track 1, Track 2, Track 3 & carry-over P2 fixes."""

from __future__ import annotations

import asyncio
import json
import signal
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from bot.config import _bot, conf


def _mocked_status_pacing():
    """Keep a real scheduling point while tracking the mocked UI delay."""
    real_sleep = asyncio.sleep

    async def yield_status(delay, *args, **kwargs):
        return await real_sleep(0 if delay == 3 else delay, *args, **kwargs)

    sleep = AsyncMock(side_effect=yield_status)
    return SimpleNamespace(**{**vars(asyncio), "sleep": sleep}), sleep


# ---------------------------------------------------------------------------
# Track 1 — Crash Recovery, Shutdown & Atomic Persistence (R1-01..R1-06)
# ---------------------------------------------------------------------------


def test_r1_01_journal_batch_select_and_source_name_isolation(tmp_path):
    from bot.utils import journal_utils as ju

    jpath = str(tmp_path / "journal.json")
    dl0 = tmp_path / "ep01.mkv"
    out0 = tmp_path / "ep01_enc.mkv"
    dl0.write_bytes(b"ep1_src")
    out0.write_bytes(b"ep1_out")

    qid = (-1001234, 55)
    ju.record_checkpoint(
        qid,
        "ENCODED",
        pass_index=0,
        dl_path=str(dl0),
        out_path=str(out0),
        batch_select=0,
        source_name="Ep01.mkv",
        path=jpath,
    )

    hit = ju.load_valid_checkpoint(qid, pass_index=0, batch_select=0, source_name="Ep01.mkv", path=jpath)
    assert hit is not None and hit["stage"] == "ENCODED"

    # Batch item 1 under the same queue_id must never load Ep01's checkpoint
    assert ju.load_valid_checkpoint(qid, pass_index=0, batch_select=1, source_name="Ep02.mkv", path=jpath) is None
    assert ju.load_valid_checkpoint(qid, pass_index=0, source_name="Ep02.mkv", path=jpath) is None

    # Writing checkpoint for batch_select=1 wipes stale out_path/dl_path from Ep01
    dl1 = tmp_path / "ep02.mkv"
    dl1.write_bytes(b"ep2_src")
    entry1 = ju.record_checkpoint(
        qid,
        "DOWNLOADED",
        pass_index=0,
        dl_path=str(dl1),
        batch_select=1,
        source_name="Ep02.mkv",
        path=jpath,
    )
    assert "out_path" not in entry1
    assert entry1["batch_select"] == 1
    assert entry1["source_name"] == "Ep02.mkv"


def test_r1_02_journal_completed_passes_and_ejob_fast_forward(tmp_path, monkeypatch):
    from bot.utils import bot_utils as bu
    from bot.utils import journal_utils as ju
    from bot.workers.auto.transcode import _compute_pass_index

    jpath = str(tmp_path / "journal.json")
    f1 = tmp_path / "ffmpeg.txt"
    f2 = tmp_path / "ffmpeg2.txt"
    f3 = tmp_path / "ffmpeg3.txt"
    f4 = tmp_path / "ffmpeg4.txt"
    f1.write_text("ffmpeg -i {} -c:v libx265 {} -y", encoding="utf-8")
    f2.write_text("ffmpeg -i {} -c:v libx264 {} -y", encoding="utf-8")
    monkeypatch.setattr(bu, "ffmpeg_file", str(f1))
    monkeypatch.setattr(bu, "ffmpeg_file2", str(f2))
    monkeypatch.setattr(bu, "ffmpeg_file3", str(f3))
    monkeypatch.setattr(bu, "ffmpeg_file4", str(f4))

    dl = tmp_path / "src.mkv"
    dl.write_bytes(b"src_data")
    qid = (-100555, 10)
    ju.record_checkpoint(
        qid,
        "DOWNLOADED",
        pass_index=1,
        dl_path=str(dl),
        source_name="src.mkv",
        completed_passes=[0],
        path=jpath,
    )

    completed = ju.get_completed_passes(qid, source_name="src.mkv", path=jpath)
    assert completed == [0]
    assert ju.get_completed_passes(qid, source_name="other.mkv", path=jpath) == []

    ej = bu.Encode_job()
    ej.capture_snapshots()
    assert _compute_pass_index(ej) == 0
    while ej.pending() and _compute_pass_index(ej) in completed:
        ej.done()
    assert _compute_pass_index(ej) == 1
    assert ej.pending() == str(f2)


@pytest.mark.asyncio
async def test_r1_03_force_kill_sends_sigkill_on_cancelled_error_and_abort_unawaited(monkeypatch):
    from bot.workers.encoders import encode as enc_mod

    enc = enc_mod.Encoder("100:200")
    proc = SimpleNamespace(
        pid=43210,
        returncode=None,
        wait=AsyncMock(side_effect=asyncio.CancelledError()),
        terminate=MagicMock(),
        kill=MagicMock(),
    )
    enc.process = proc

    killed_groups = []
    sigkill_num = getattr(signal, "SIGKILL", 9)
    monkeypatch.setattr(enc_mod.signal, "SIGKILL", sigkill_num, raising=False)
    monkeypatch.setattr(enc_mod.os, "getpgid", lambda pid: 43210, raising=False)
    monkeypatch.setattr(enc_mod.os, "killpg", lambda pgid, sig: killed_groups.append((pgid, sig)), raising=False)

    with pytest.raises(asyncio.CancelledError):
        await enc._force_kill(grace_timeout=1.2)

    assert (43210, signal.SIGTERM) in killed_groups
    assert (43210, sigkill_num) in killed_groups

    # Verify kill_all_active_encoders clears registry even if await fails
    enc_mod.register_encoder("100:200", enc)
    with patch.object(enc, "_force_kill", AsyncMock(side_effect=RuntimeError("boom"))):
        await enc_mod.kill_all_active_encoders(grace_timeout=1.2)
    assert len(enc_mod._ACTIVE_ENCODERS) == 0

    # Verify abort_unawaited cancels reader tasks & cleans registration + decode
    enc2 = enc_mod.Encoder("100:201")
    enc2.req_clean = True
    enc2.log_enc_id = "999:201"
    enc_mod.register_encoder("100:201", enc2)
    enc_mod.register_encoder("999:201", enc2)
    enc2._updater_task = asyncio.create_task(asyncio.sleep(60))
    enc2._watchdog_task = asyncio.create_task(asyncio.sleep(60))
    with (
        patch.object(enc2, "_force_kill", AsyncMock()) as m_fk,
        patch.object(enc_mod, "decode") as m_dec,
    ):
        await enc2.abort_unawaited(grace_timeout=1.2)
    m_fk.assert_awaited_once_with(grace_timeout=1.2)
    assert enc2._updater_task.cancelled() or enc2._updater_task.done()
    assert enc2._watchdog_task.cancelled() or enc2._watchdog_task.done()
    assert enc_mod.get_active_encoder("100:201") is None
    assert enc_mod.get_active_encoder("999:201") is None
    m_dec.assert_any_call("100:201", pop=True)
    m_dec.assert_any_call("999:201", pop=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_phase", ["followups", "subtitle_cleanup"])
async def test_r1_04_pipeline_cancel_after_persist_does_not_preserve_checkpoint(tmp_path, cancel_phase):
    from bot.workers.auto import pipeline as pipe_mod
    from bot.workers.auto import transcode as tc_mod
    from bot.utils.queue_utils import QueueSnapshot

    out_f = tmp_path / "done.mkv"
    dl_f = tmp_path / "src.mkv"
    out_f.write_bytes(b"done")
    dl_f.write_bytes(b"src")

    mgr = pipe_mod.UploadPipelineManager(maxsize=1)
    mgr._preserve_checkpoints_on_cancel = True

    qid = (-100888, 99)
    ctx = pipe_mod.UploadJobContext(
        queue_id=qid,
        chat_id=-100888,
        target_chat_id=-100888,
        target_c_id=-100888,
        enc_id="-100888:99",
        name="src.mkv",
        fname="done.mkv",
        out=str(out_f),
        dl_to_clean=str(dl_f),
    )

    orig_q = dict(_bot.queue)
    save = AsyncMock(return_value=True)
    try:
        _bot.queue.clear()
        _bot.queue[qid] = ("src.mkv", (1, None), (None, None, ("tg", "None"), None, (True, None)))
        if cancel_phase == "subtitle_cleanup":
            _bot.queue_meta[qid] = {"web_subtitle": "temp/web_subs/" + "a" * 32 + ".srt"}

        async def _upload_all(**kwargs):
            return SimpleNamespace(
                telegram=SimpleNamespace(success=True, state="SUCCESS", message=None, messages=[]),
                turbo=None,
                overall_success=True,
                summary="Upload Status: ok",
            )

        with (
            patch.object(tc_mod, "upload_to_all", side_effect=_upload_all),
            patch("bot.utils.media_profile.probe_media_profile", AsyncMock(return_value={})),
            patch.object(tc_mod, "record_encode_history"),
            patch.object(tc_mod, "save2db_queue_and_batches", save),
            patch.object(mgr, "_maybe_send_quiet_followups", AsyncMock(side_effect=asyncio.CancelledError() if cancel_phase == "followups" else None)),
            patch.object(QueueSnapshot, "discard_removed_subtitles", AsyncMock(side_effect=asyncio.CancelledError())) if cancel_phase == "subtitle_cleanup" else nullcontext(),
            patch.object(tc_mod, "mark_file_as_done"),
            patch("bot.utils.journal_utils.clear_checkpoint") as m_clr,
            patch("bot.utils.track_utils.clear_job_map_override"),
            patch.object(mgr, "_cleanup_download_source", AsyncMock()) as m_clean_src,
            patch.object(mgr, "_ensure_checkpoint_preserved") as m_preserve,
        ):
            with pytest.raises(asyncio.CancelledError):
                await mgr._process_job(ctx)

        # Once both stores are committed, cancelling follow-ups can release the artifacts.
        assert qid not in _bot.queue
        assert [entry.args for entry in save.await_args_list] == [()]
        m_preserve.assert_not_called()
        m_clr.assert_called_with(qid)
        m_clean_src.assert_awaited_once()
        assert not out_f.exists()
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        mgr._active_ctx = None
        mgr._in_flight_qids.clear()


def test_r1_05_atomic_writes_and_corrupt_file_resilience(tmp_path, monkeypatch):
    import update as update_mod
    from bot.utils import ani_utils
    from bot.utils import bot_utils as bu
    from bot.utils import watermark_utils as wu

    # 1) safe_read_text handles missing & undecodable bytes without throwing
    bad_file = tmp_path / "corrupt.txt"
    bad_file.write_bytes(b"\xff\xfehello")
    assert bu.safe_read_text(str(bad_file)) is not None
    assert bu.safe_read_text(str(tmp_path / "missing.txt"), default="fallback") == "fallback"

    # 2) atomic_write_text & atomic_write_bytes leave no .tmp files
    tfile = tmp_path / "cfg.txt"
    bu.atomic_write_text(str(tfile), "abc\n")
    assert tfile.read_text(encoding="utf-8") == "abc\n"
    bfile = tmp_path / "bin.dat"
    bu.atomic_write_bytes(str(bfile), b"\x89PNG\r\n")
    assert bfile.read_bytes() == b"\x89PNG\r\n"
    assert [p.name for p in tmp_path.iterdir() if ".tmp" in p.name] == []

    # 3) update.varssaver atomic write
    vfile = tmp_path / "vars.txt"
    update_mod.varssaver("KEY=VAL", vfile)
    assert vfile.read_text(encoding="utf-8") == "KEY=VAL\n"
    assert [p.name for p in tmp_path.iterdir() if ".tmp" in p.name] == []

    # 4) 0-byte ffmpeg2.txt does NOT count as active pass
    f2 = tmp_path / "ffmpeg2.txt"
    f3 = tmp_path / "ffmpeg3.txt"
    f4 = tmp_path / "ffmpeg4.txt"
    f2.write_bytes(b"")
    monkeypatch.setattr(bu, "ffmpeg_file2", str(f2))
    monkeypatch.setattr(bu, "ffmpeg_file3", str(f3))
    monkeypatch.setattr(bu, "ffmpeg_file4", str(f4))
    assert bu.Encode_job.Jobs().f2 is False
    f2.write_text("ffmpeg -i {} {} -y", encoding="utf-8")
    assert bu.Encode_job.Jobs().f2 is True

    # 5) Malformed (<3 line) & 0-byte filter_file in ani_utils.filter_name
    fil = tmp_path / "filter.txt"
    monkeypatch.setattr(ani_utils, "filter_file", str(fil))
    fil.write_bytes(b"")
    name0, ftag0, ctag0 = asyncio.run(ani_utils.filter_name("MyShow [Sub].mkv", None))
    assert name0 == "MyShow [Sub].mkv"
    assert ftag0 == ""
    fil.write_text("[Sub]\nCustomTag", encoding="utf-8")
    name1, ftag1, ctag1 = asyncio.run(ani_utils.filter_name("MyShow [Sub].mkv", None))
    assert "[Sub]" not in name1
    assert ftag1 == "CustomTag"
    assert ctag1 is None

    # 6) Watermark image restore leaves no .tmp
    monkeypatch.chdir(tmp_path)
    wm_img = tmp_path / "fonts" / "wm.png"
    wm_cfg = tmp_path / "watermark.json"
    import base64
    wm_cfg.write_text(
        json.dumps({"image_path": str(wm_img), "image_b64": base64.b64encode(b"\x89PNG\r\n\x1a\nDATA").decode()}),
        encoding="utf-8",
    )
    monkeypatch.setattr(wu, "WATERMARK_IMG_PATH", str(wm_img))
    assert wu.restore_watermark_image_if_needed(path=str(wm_cfg)) is True
    assert wm_img.read_bytes() == b"\x89PNG\r\n\x1a\nDATA"
    assert [p.name for p in wm_img.parent.iterdir() if ".tmp" in p.name] == []


# ---------------------------------------------------------------------------
# Track 2 — State Leaks, Locks, Process/Transfer Cleanup (R2-01..R2-10)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r2_01_downloader_and_uploader_cancelled_error_cleanup(monkeypatch):
    from bot.workers.downloaders import download as dl_mod
    from bot.workers.uploaders import upload as up_mod

    # Both transfers are mocked. Assert their UI pacing calls without
    # consuming real time; the coroutine still yields before cancellation.
    proxy, pacing = _mocked_status_pacing()
    monkeypatch.setattr(dl_mod, "asyncio", proxy)

    # Downloader start2 CancelledError cleanup
    with patch.object(dl_mod, "get_aria2", return_value=MagicMock()):
        d2 = dl_mod.Downloader(_id="1:2", uri="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567")
    d2.aria2 = SimpleNamespace(add=MagicMock(return_value=[SimpleNamespace(gid="g1")]), get_download=MagicMock())
    with (
        patch.object(d2, "log_download", AsyncMock()),
        patch.object(d2, "progress_for_aria2", AsyncMock(side_effect=asyncio.CancelledError())),
        patch.object(d2, "clean_download", AsyncMock()) as m_clean2,
        patch.object(d2, "un_register") as m_unreg2,
    ):
        with pytest.raises(asyncio.CancelledError):
            await d2.start2("a.mkv", None, None, None)
    assert d2.is_cancelled is True
    m_clean2.assert_awaited_once()
    m_unreg2.assert_called_once()

    # Downloader start3 CancelledError cleanup
    d3 = dl_mod.Downloader(_id="1:3", uri="magnet:?xt=urn:btih:1234", qbit=True)
    with (
        patch.object(d3, "log_download", AsyncMock()),
        patch.object(dl_mod, "get_qbclient", side_effect=asyncio.CancelledError()),
        patch.object(d3, "clean_download", AsyncMock()) as m_clean3,
        patch.object(d3, "un_register") as m_unreg3,
    ):
        with pytest.raises(asyncio.CancelledError):
            await d3.start3("b.mkv", None, None, None, None)
    assert d3.is_cancelled is True
    m_clean3.assert_awaited_once()
    m_unreg3.assert_called_once()
    assert pacing.await_args_list == [call(3), call(3)]

    # Uploader.start & upload_video CancelledError pop decode
    up = up_mod.Uploader(123, "500:600")
    monkeypatch.setattr(up_mod, "file_exists", lambda p: False)
    with (
        patch.object(up_mod, "code"),
        patch.object(up_mod, "prepare_thumbnail", AsyncMock(side_effect=asyncio.CancelledError())),
        patch.object(up_mod, "decode") as m_dec,
    ):
        with pytest.raises(asyncio.CancelledError):
            await up.start(500, "x.mkv", None, None, "cap", None)
    m_dec.assert_called_with("500:600", pop=True)


@pytest.mark.asyncio
async def test_r2_02_queue_status_pyrogram_and_bounded():
    from bot.utils import queue_utils as qu

    orig_qs = list(_bot.queue_status)
    try:
        _bot.queue_status.clear()
        pyro_msg = SimpleNamespace(chat=SimpleNamespace(id=-100777), id=88)

        with patch.object(qu.tg_gate, "execute", AsyncMock()):
            await qu.queue_status(pyro_msg)
            assert "-100777 88" in _bot.queue_status
            assert await qu.q_dup_check(pyro_msg) is False

            # Exceed 256 entries -> list remains bounded
            for i in range(300):
                m_i = SimpleNamespace(chat=SimpleNamespace(id=-100999 - i), id=i + 1)
                await qu.queue_status(m_i)
        assert len(_bot.queue_status) <= 256
    finally:
        _bot.queue_status.clear()
        _bot.queue_status.extend(orig_qs)


@pytest.mark.asyncio
async def test_r2_05_dl_helpers_and_cache_dl_and_badrequest_sleep():
    from bot.workers.downloaders import dl_helpers as dh
    from bot.workers.downloaders import download as dl_mod

    # get_leech_name always cleans aria2 on timeout/error
    fake_dl = SimpleNamespace(status="error", error_code="1", error_message="fail", followed_by_ids=[], gid="g9")
    fake_dl.live = fake_dl
    fake_aria = SimpleNamespace(
        add=MagicMock(return_value=[fake_dl]),
        get_download=MagicMock(return_value=fake_dl),
    )
    with (
        patch.object(dh, "get_aria2", return_value=fake_aria),
        patch.object(dh, "clean_aria_dl") as m_clean_aria,
    ):
        info = await dh.get_leech_name("https://example.com/file.mkv")
    assert info.error
    m_clean_aria.assert_called_once_with(fake_dl)

    # base_get_torrent cleans torrent + tag on metaDL timeout/error in finally
    fake_tor = SimpleNamespace(hash="h123", state="error", name="x")
    fake_qb = SimpleNamespace(
        torrents_add=MagicMock(return_value="Ok."),
        torrents_info=MagicMock(return_value=[fake_tor]),
    )
    with (
        patch.object(dh, "get_qbclient", return_value=fake_qb),
        patch.object(dh, "rm_torrent_file", AsyncMock()) as m_rm_tf,
        patch.object(dh, "rm_torrent_tag", AsyncMock()) as m_rm_tag,
    ):
        qi = await dh.base_get_torrent("magnet:?xt=urn:btih:123")
    assert qi.error
    m_rm_tf.assert_awaited_once()
    m_rm_tag.assert_awaited_once()

    # BadRequest in progress_for_aria2 sleeps instead of spinning tightly
    d = dl_mod.Downloader()
    d.get_dl_info = AsyncMock(return_value=[])
    bad_exc = dl_mod.pyro_errors.BadRequest("MESSAGE_NOT_MODIFIED")
    with (
        patch.object(dl_mod, "edit_progress_message", AsyncMock(side_effect=bad_exc)),
        patch.object(dl_mod.asyncio, "sleep", AsyncMock()) as m_sleep,
    ):
        fake_aria_dl = SimpleNamespace(live=SimpleNamespace(
            status="active",
            followed_by_ids=[],
            name="x.mkv",
            is_torrent=False,
            total_length=10,
            completed_length=1,
            download_speed=1,
            progress=10.0,
            eta=9,
            error_code="",
            error_message="",
            files=[],
        ))
        await d.progress_for_aria2(fake_aria_dl, 1.0, SimpleNamespace(chat=SimpleNamespace(id=1), id=2), silent=False)
    m_sleep.assert_awaited_once_with(10)


@pytest.mark.asyncio
async def test_r2_06_07_en_upload_hardsub_and_locks_and_tg_gate_bounds(tmp_path):
    from bot.utils import tg_gate as tg_mod
    from bot.workers.handlers import manage as manage_mod
    from bot.workers.handlers import rebut as rebut_mod

    # en_upload cleans downloads2/{chat}_{id}/ even on local --ext error
    local_src = tmp_path / "clip.mp4"
    local_src.write_bytes(b"video")
    ev = SimpleNamespace(sender_id=conf.OWNER.split()[0], chat_id=111, id=222, reply_to=None, args="")
    ev.sender_id = int(ev.sender_id)
    folder = f"downloads2/{ev.chat_id}_{ev.id}/"
    fake_client = SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(id=222)))
    proxy, pacing = _mocked_status_pacing()
    with (
        patch.object(rebut_mod, "asyncio", proxy),
        patch.object(rebut_mod, "user_is_owner", return_value=True),
        patch.object(rebut_mod, "reply_message", AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=111), id=333))),
        patch.object(rebut_mod, "edit_message", AsyncMock()),
        patch.object(rebut_mod, "safe_resolve_under", return_value=str(local_src)),
        patch.object(rebut_mod, "s_remove", wraps=rebut_mod.s_remove) as m_srem,
    ):
        # Mock Uploader.start to raise so finally runs when download is None
        with patch.object(rebut_mod, "uploader", return_value=SimpleNamespace(start=AsyncMock(side_effect=RuntimeError("up fail")), force_up_as_files=False)):
            await rebut_mod.en_upload(ev, f'-f "{local_src}" --ext .mkv', fake_client)
    assert any(entry.args == (folder,) and entry.kwargs.get("folders") is True for entry in m_srem.call_args_list)
    pacing.assert_awaited_once_with(3)

    # rss_dict_lock is NOT locked when del_rss awaits event.reply
    orig_rss = dict(_bot.rss_dict)
    lock_held_at_reply = []

    async def _reply_spy(text):
        lock_held_at_reply.append(manage_mod.rss_dict_lock.locked())

    try:
        _bot.rss_dict.clear()
        fake_ev = SimpleNamespace(sender_id=int(conf.OWNER.split()[0]), reply=_reply_spy)
        with patch.object(manage_mod, "user_is_owner", return_value=True):
            await manage_mod.del_rss(fake_ev, "missing_feed", None)
        assert lock_held_at_reply == [False]
    finally:
        _bot.rss_dict.clear()
        _bot.rss_dict.update(orig_rss)

    # TelegramProgressPublisher is_final pops state even when edit fails + _message_flood_until hard cap
    pacer = tg_mod.TelegramGate()
    pacer._max_cache_size = 5
    for i in range(12):
        await pacer.record_flood_wait(60, method="edit", chat_id=i, msg_id=100 + i)
    assert len(pacer._message_flood_until) <= 5

    pub = tg_mod.TelegramProgressPublisher(pacer, interval=1.0)
    with patch.object(pacer, "safe_edit_message", AsyncMock(side_effect=RuntimeError("edit boom"))):
        with pytest.raises(RuntimeError):
            await pub.report_progress(SimpleNamespace(chat=SimpleNamespace(id=1), id=2), "done", is_final=True, job_id="j1")
    assert "j1" not in pub._states

    for i in range(10):
        pub.cancel_job(f"job_{i}")
    assert len(pub._cancelled_keys) <= pacer._max_cache_size


# ---------------------------------------------------------------------------
# Track 3 — Callbacks, Turn UI, HTML & Carry-Over P2s (R3-01..R3-03)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_01_callbacks_answer_on_error_and_turn_page_and_batch_expiry():
    from bot.utils import batch_utils, queue_utils
    from bot.workers.handlers import e_callbacks

    owner_id = int(conf.OWNER.split()[0])

    # e_callbacks download/v_info/back/upload answer even if decode throws
    for handler in (
        e_callbacks.download_button_callback,
        e_callbacks.v_info,
        e_callbacks.back,
        e_callbacks.upload_button_callback,
    ):
        q = SimpleNamespace(
            from_user=SimpleNamespace(id=owner_id),
            message=SimpleNamespace(chat=SimpleNamespace(id=10), id=20),
            data="cancel_download",
            answer=AsyncMock(),
        )
        with (
            patch.object(e_callbacks, "decode", side_effect=RuntimeError("db fail")),
            patch.object(e_callbacks, "logger", AsyncMock()),
        ):
            await handler(None, q)
        assert q.answer.await_count >= 1

    # batch_utils.preview_actions answers expired preview when state is empty
    orig_pre = list(_bot.preview_list)
    orig_ing = list(_bot.batch_ing)
    try:
        _bot.preview_list.clear()
        _bot.batch_ing.clear()
        q_pre = SimpleNamespace(
            from_user=SimpleNamespace(id=owner_id),
            message=SimpleNamespace(chat=SimpleNamespace(id=10), id=20),
            data="preview next",
            answer=AsyncMock(),
        )
        await batch_utils.preview_actions(q_pre)
        assert "expired" in q_pre.answer.await_args.args[0].lower()
    finally:
        _bot.preview_list[:] = orig_pre
        _bot.batch_ing[:] = orig_ing

    # queue_utils.turn_page answers BEFORE get_queue_msg and answers on error
    order = []

    async def _ans_spy(*a, **kw):
        order.append("answer")

    async def _qmsg_spy(**kw):
        order.append("get_queue_msg")
        return "msg", []

    q_pg = SimpleNamespace(
        from_user=SimpleNamespace(id=owner_id),
        message=SimpleNamespace(chat=SimpleNamespace(id=10), id=20),
        data="qpage_2",
        answer=AsyncMock(side_effect=_ans_spy),
    )
    with (
        patch.object(queue_utils, "user_is_allowed", return_value=True),
        patch.object(queue_utils, "get_queue_msg", side_effect=_qmsg_spy),
        patch("bot.utils.msg_utils.edit_message", AsyncMock()),
    ):
        await queue_utils.turn_page(q_pg)
    assert order == ["answer", "get_queue_msg"]


@pytest.mark.asyncio
async def test_r3_02_wait_for_turn_uses_ui_button_and_validates_len():
    from bot.utils import msg_utils

    orig_rq = list(_bot.r_queue)
    try:
        # Oversized turn_id gets aliased via validate_callback_data to <= 64 UTF-8 bytes
        long_tid = "t" * 60
        _bot.r_queue.clear()
        _bot.r_queue.append(long_tid)
        long_msg = SimpleNamespace(
            chat=SimpleNamespace(id=1),
            id=2,
            edit_reply_markup=AsyncMock(),
            delete=AsyncMock(),
        )
        with (
            patch.object(msg_utils.asyncio, "sleep", AsyncMock()),
            patch.object(msg_utils, "try_delete", AsyncMock()),
        ):
            await msg_utils.wait_for_turn(long_tid, long_msg)
        kb_long = long_msg.edit_reply_markup.await_args.kwargs["reply_markup"]
        cb_long = kb_long.inline_keyboard[0][0].callback_data
        assert len(cb_long.encode("utf-8")) <= 64
        assert cb_long.startswith("cbo_")

        _bot.r_queue.clear()
        _bot.r_queue.append("short_1")
        pyro_msg = SimpleNamespace(
            chat=SimpleNamespace(id=1),
            id=2,
            edit_reply_markup=AsyncMock(),
            delete=AsyncMock(),
        )
        with (
            patch.object(msg_utils.asyncio, "sleep", AsyncMock()),
            patch.object(msg_utils, "try_delete", AsyncMock()),
        ):
            res = await msg_utils.wait_for_turn("short_1", pyro_msg)
        assert res == 1
        assert pyro_msg.edit_reply_markup.await_count == 1
        kb = pyro_msg.edit_reply_markup.await_args.kwargs["reply_markup"]
        assert kb.inline_keyboard[0][0].callback_data == "cancel_turn short_1"
    finally:
        _bot.r_queue[:] = orig_rq


@pytest.mark.asyncio
async def test_r3_03_carry_over_p2s(tmp_path):
    from bot.utils import caption_template as ct
    from bot.utils import os_utils
    from bot.utils import video_filters as vf
    from bot.workers.handlers import media_tools as mt

    # P2-1: detect_consensus_crop uses -threads + nice/ionice priority wrapper
    vid = tmp_path / "crop.mkv"
    vid.write_bytes(b"00")
    captured = []

    class _FakeProc:
        returncode = 0

        def __init__(self):
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_data(b"[Parsed_cropdetect_0] crop=1920:800:0:140\n")
            self.stderr.feed_eof()

        def kill(self):
            pass

        async def wait(self):
            pass

    async def _exec_spy(*argv, **kw):
        captured.append(list(argv))
        return _FakeProc()

    with (
        patch.object(vf.asyncio, "create_subprocess_exec", side_effect=_exec_spy),
        patch.object(os_utils, "_wrap_helper_ffmpeg_priority", side_effect=lambda a: ["nice", "-n", "15", *a]),
    ):
        crop = await vf.detect_consensus_crop(str(vid), 100.0, width=1920, height=1080)
    assert crop == "crop=1920:800:0:140"
    assert len(captured) == 3
    for cmd in captured:
        assert cmd[:3] == ["nice", "-n", "15"]
        assert "-threads" in cmd

    # P2-2: /tracks audio-only remux sets force_up_as_files=True and force_video=False
    token = "tok12345"
    owner_id = int(conf.OWNER.split()[0])
    out_audio = tmp_path / "song.m4a"
    out_audio.write_bytes(b"audio")
    sess = {
        "owner_id": owner_id,
        "src": str(tmp_path / "src.mkv"),
        "display_name": "src.mkv",
        "work_dir": str(tmp_path),
        "streams": [
            {"index": 1, "type": "video", "selected": False},
            {"index": 0, "type": "audio", "selected": True},
        ],
    }
    fake_up = SimpleNamespace(
        force_up_as_files=False,
        is_cancelled=False,
        upload_error=None,
        start=AsyncMock(return_value=SimpleNamespace(id=55)),
    )
    q_trk = SimpleNamespace(
        from_user=SimpleNamespace(id=owner_id),
        message=SimpleNamespace(chat=SimpleNamespace(id=10), id=20),
        data=f"trk_m_{token}",
        answer=AsyncMock(),
    )
    with (
        patch.object(mt, "get_track_session", return_value=sess),
        patch.object(mt, "pop_track_session", return_value=sess),
        patch.object(mt, "build_map_args_from_selection", return_value=["-map", "0:0"]),
        patch.object(mt, "build_remux_selected_argv", return_value=["ffmpeg"]),
        patch.object(mt, "run_subprocess_exec", AsyncMock(return_value=(0, "", ""))),
        patch.object(mt, "edit_message", AsyncMock()),
        patch.object(mt, "try_delete", AsyncMock()),
        patch.object(mt, "cleanup_track_session_async", AsyncMock()),
        patch.object(mt, "uploader", return_value=fake_up),
        patch("os.path.isfile", return_value=True),
        patch("os.path.getsize", return_value=123),
    ):
        await mt.tracks_callback(None, q_trk)
    assert fake_up.force_up_as_files is True
    assert fake_up.start.await_args.kwargs["force_video"] is False

    # Video+audio remux keeps force_up_as_files=False and force_video=True
    sess_vid = {
        **sess,
        "streams": [
            {"index": 1, "type": "video", "selected": True},
            {"index": 0, "type": "audio", "selected": True},
        ],
    }
    fake_up_vid = SimpleNamespace(
        force_up_as_files=False,
        is_cancelled=False,
        upload_error=None,
        start=AsyncMock(return_value=SimpleNamespace(id=56)),
    )
    with (
        patch.object(mt, "get_track_session", return_value=sess_vid),
        patch.object(mt, "pop_track_session", return_value=sess_vid),
        patch.object(mt, "build_map_args_from_selection", return_value=["-map", "0:1", "-map", "0:0"]),
        patch.object(mt, "build_remux_selected_argv", return_value=["ffmpeg"]),
        patch.object(mt, "run_subprocess_exec", AsyncMock(return_value=(0, "", ""))),
        patch.object(mt, "edit_message", AsyncMock()),
        patch.object(mt, "try_delete", AsyncMock()),
        patch.object(mt, "cleanup_track_session_async", AsyncMock()),
        patch.object(mt, "uploader", return_value=fake_up_vid),
        patch("os.path.isfile", return_value=True),
        patch("os.path.getsize", return_value=123),
    ):
        await mt.tracks_callback(None, q_trk)
    assert fake_up_vid.force_up_as_files is False
    assert fake_up_vid.start.await_args.kwargs["force_video"] is True

    # P2-3: validate_caption_template enforces balanced Telegram HTML tags
    assert ct.validate_caption_template('<b>{title}</b>\n<a href="{mediainfo_link}">Report</a>')[0] is True
    assert ct.validate_caption_template("<blockquote expandable>{title}</blockquote>")[0] is True
    assert ct.validate_caption_template("{title} < {res}")[0] is True  # Plain-text mode

    ok_unclosed, _, err_unclosed = ct.validate_caption_template("<b>{title}")
    assert ok_unclosed is False and "Unclosed HTML" in err_unclosed

    ok_mis, _, err_mis = ct.validate_caption_template("<b><i>{title}</b></i>")
    assert ok_mis is False and "Mismatched HTML" in err_mis

    ok_close, _, err_close = ct.validate_caption_template("{title}</b>")
    assert ok_close is False and "Unexpected closing HTML" in err_close

    ok_lt, _, err_lt = ct.validate_caption_template("<b>1 < 2</b>")
    assert ok_lt is False and "Unescaped '<'" in err_lt
