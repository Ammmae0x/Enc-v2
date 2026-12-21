"""Regression tests for Stage 2 fixes: REM-04, REM-05, REM-06."""

import glob
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot import ffmpeg_file, ffmpeg_file2
from bot.config import _bot
from bot.utils import batch_utils, queue_utils
from bot.utils.bot_utils import code, decode, get_codec
from bot.utils.bot_utils import encode_info as einfo
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.msg_utils import report_encode_status, report_failed_download
from bot.workers.auto import status as status_mod
from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import e_callbacks, manage
from bot.workers.handlers import queue as queue_handler


@pytest.fixture(autouse=True)
def _reset_stage2_state():
    orig_report = _bot.report_failed_enc
    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.paused.clear()
    _bot.preview_batch.clear()
    _bot.preview_list.clear()
    _bot.batch_ing.clear()
    einfo.reset()
    ejob.reset(force=True)
    yield
    _bot.report_failed_enc = orig_report
    _bot.queue.clear()
    _bot.batch_queue.clear()
    _bot.paused.clear()
    _bot.preview_batch.clear()
    _bot.preview_list.clear()
    _bot.batch_ing.clear()
    einfo.reset()
    ejob.reset(force=True)


# ---------------------------------------------------------------------------
# REM-04: report_encode_status() & report_failed_download() compatibility
# ---------------------------------------------------------------------------


class _StrictPyroMsg:
    def __init__(self, chat_id=-1001, msg_id=50):
        self.chat = SimpleNamespace(id=chat_id)
        self.id = msg_id
        self.delete = AsyncMock()
        self.reply_document = AsyncMock(side_effect=self._on_reply_doc)
        self.edit = AsyncMock(return_value=self)

    async def _on_reply_doc(self, **kwargs):
        return SimpleNamespace(text="Error log uploaded", caption=None, id=51)

    async def reply(self, *args, **kwargs):
        if "file" in kwargs or "force_document" in kwargs:
            raise TypeError("Pyrogram Message.reply() does not accept Telethon file= kwarg")
        return SimpleNamespace(text=str(args[0] if args else ""), id=52)


@pytest.mark.asyncio
async def test_rem04_report_encode_status_pyro_doc_and_log_reply_text():
    """Long error reports use reply_document on Pyrogram messages, pass str to log_msg, and remove temp files."""
    msg = _StrictPyroMsg()
    msg_2_delete = _StrictPyroMsg(msg_id=55)

    tele_log = MagicMock()
    tele_log.chat_id = -100999
    tele_log.id = 88
    tele_log.respond = AsyncMock()
    tele_log.reply = AsyncMock()
    tele_log.edit = AsyncMock()

    proc = SimpleNamespace(returncode=1)
    long_err = ("X" * 5000).encode("utf-8")

    async def fake_exec(f, *a, **kw):
        filtered = {k: v for k, v in kw.items() if k not in ("max_retries", "max_wait", "raise_on_flood", "priority")}
        res = f(*a, **filtered)
        if hasattr(res, "__await__"):
            return await res
        return res

    before_txts = set(glob.glob("testpfx_*_error.txt"))
    report_msg = MagicMock()
    report_msg.chat_id = 123456789
    report_msg.id = 99
    report_msg.reply = AsyncMock()
    _bot.report_failed_enc = True

    with patch("bot.utils.msg_utils.edit_message", AsyncMock()), \
         patch("bot.utils.msg_utils.asyncio.sleep", AsyncMock()), \
         patch("bot.utils.msg_utils.tele.send_message", AsyncMock(return_value=report_msg)), \
         patch("bot.utils.msg_utils.tg_gate.execute", side_effect=fake_exec):
        await report_encode_status(
            proc,
            "-1001:55",
            long_err,
            msg,
            123456789,
            file="encode/out.mkv",
            msg_2_delete=msg_2_delete,
            log_msg=tele_log,
            pyro_msg=True,
            exe_prefix="testpfx",
        )

    assert msg.reply_document.await_count == 1
    assert msg_2_delete.reply_document.await_count == 0
    doc_path = msg.reply_document.await_args.kwargs["document"]
    assert "testpfx_" in doc_path
    # Temp error file must be removed after delivery
    assert not os.path.exists(doc_path)
    assert set(glob.glob("testpfx_*_error.txt")) == before_txts
    # Both report DM and log_msg received file= document upload cleanly (never a raw Message object)
    assert report_msg.reply.await_count == 1
    assert "file" in report_msg.reply.await_args.kwargs
    assert tele_log.reply.await_count == 1
    assert "file" in tele_log.reply.await_args.kwargs


@pytest.mark.asyncio
async def test_rem04_report_failed_download_int_canceller_no_attribute_error():
    """report_failed_download handles int canceller from Telethon callbacks and links c_id cleanly."""
    dl = SimpleNamespace(is_cancelled=True, canceller=987654321, download_error=None)
    msg = MagicMock()
    msg.chat_id = -1001
    msg.id = 10

    captured = []

    async def fake_edit(m, txt, **kwargs):
        captured.append(txt)

    cached_user = SimpleNamespace(id=987654321, first_name="ModAdmin")
    with patch("bot.utils.msg_utils.tg_gate.get_cached_user", AsyncMock(return_value=cached_user)), \
         patch("bot.utils.msg_utils.edit_message", side_effect=fake_edit):
        await report_failed_download(dl, msg, "video.mkv", user=111222)

    assert len(captured) == 1
    assert "ModAdmin" in captured[0]
    assert "tg://user?id=987654321" in captured[0]


# ---------------------------------------------------------------------------
# REM-05: stuff.beck NameError & Callback Authorization (CWE-862)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rem05_stuff_beck_unauthorized_no_nameerror():
    """Unauthorized beck callback with Pyrogram-like query (_client only) must not raise NameError on tele."""
    query = MagicMock(spec=["_client", "sender_id", "sender", "answer", "edit"])
    query._client = MagicMock()
    query.sender_id = 999888777
    query.sender = SimpleNamespace(first_name="Stranger")
    query.answer = AsyncMock()
    query.edit = AsyncMock()

    with patch("bot.workers.handlers.stuff.temp_is_allowed", return_value=False), \
         patch("bot.workers.handlers.stuff.user_is_allowed", return_value=False), \
         patch("bot.workers.handlers.stuff.tg_gate.get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))), \
         patch("bot.workers.handlers.stuff.edit_message", AsyncMock()) as m_edit:
        await e_callbacks.beck_callback(None, query)

    assert m_edit.await_count == 1
    assert "not allowed access" in m_edit.await_args.args[1]


@pytest.mark.asyncio
async def test_rem05_callback_authorization_enforced_for_unauthorized_users():
    """Unauthorized users cannot trigger stats, pres, dl_stat, turn_page, or preview_actions."""
    unauth_id = 999888777
    q_id = "-1001:42"
    code(MagicMock(pid=1), "dl.mkv", "encode/dl.mkv", 123456789, 100.0, index=q_id)
    dl_obj = SimpleNamespace(sender=123456789, path="downloads/dl.mkv", file_name="dl.mkv", time=100.0)
    code(dl_obj, index="-1001:43")

    def make_query(data, msg_id=42):
        q = MagicMock()
        q.from_user = SimpleNamespace(id=unauth_id)
        q.message = SimpleNamespace(chat=SimpleNamespace(id=-1001), id=msg_id)
        q.data = data
        q.id = 1
        q.answer = AsyncMock()
        return q

    with patch("bot.workers.handlers.e_callbacks.user_is_allowed", return_value=False), \
         patch("bot.workers.handlers.e_callbacks.user_is_owner", return_value=False), \
         patch("bot.utils.queue_utils.user_is_allowed", return_value=False), \
         patch("bot.utils.batch_utils.user_is_owner", return_value=False):

        for handler, data, mid in [
            (e_callbacks.stats, "stats1", 42),
            (e_callbacks.pres, "pres", 42),
            (e_callbacks.dl_stat, "more 0", 43),
            (e_callbacks.turn_page_callback, "status next", 42),
            (e_callbacks.preview_actions_callback, "preview cancel", 42),
        ]:
            q = make_query(data, msg_id=mid)
            await handler(None, q)
            assert q.answer.await_count == 1
            assert "not allowed" in q.answer.await_args.kwargs.get("text", q.answer.await_args.args[0]).lower()

        # Also test direct entry to preview_actions & turn_page
        _bot.preview_batch[0] = 1
        _bot.batch_ing.append(123456789)
        orig_page = queue_utils.PAGE_NO
        q_prev = make_query("preview cancel")
        await batch_utils.preview_actions(q_prev)
        assert _bot.preview_batch == {0: 1}
        assert _bot.batch_ing == [123456789]

        q_turn = make_query("status next")
        await queue_utils.turn_page(q_turn)
        assert queue_utils.PAGE_NO == orig_page

    decode(q_id, pop=True)
    decode("-1001:43", pop=True)


# ---------------------------------------------------------------------------
# REM-06: clearqueue batch integrity, active job protection, P1-A12 & P1-A13
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rem06_clearqueue_key_batch_cleanup_and_active_protection():
    """
    /clear <index> removes only target batch by key, protects active einfo.queue_id (even bypassed non-[0]),
    and /clear 0 is blocked while active.
    """
    k0 = (100, 10)  # Bypassed URI at [0]
    k1 = (100, 11)  # Active job at [1]
    k2 = (100, 12)  # Pending batch at [2]
    k3 = (100, 13)  # Pending batch at [3]

    _bot.queue[k0] = ["bypassed.mkv", (123456789, None), (None, None, ("aria2", "None"), None, (True, "https://x/1.mkv"))]
    _bot.queue[k1] = ["active.mkv", (123456789, None), (None, None, ("tg", "None"), None, (True, None))]
    _bot.queue[k2] = ["batch2.mkv", (123456789, None), (None, None, ("qbit", "Batch."), None, (True, None))]
    _bot.queue[k3] = ["batch3.mkv", (123456789, None), (None, None, ("qbit", "Batch."), None, (True, None))]
    _bot.batch_queue[k2] = ["torrent2", {0: 1}]
    _bot.batch_queue[k3] = ["torrent3", {0: 1}]

    einfo.queue_id = k1  # Active job sits at index 1!

    ev = MagicMock()
    ev.sender_id = 123456789
    ev.reply = AsyncMock()
    ev.delete = AsyncMock()

    with patch("bot.workers.handlers.queue.user_is_owner", return_value=True), \
         patch("bot.workers.handlers.queue.user_is_allowed", return_value=True), \
         patch("bot.workers.handlers.queue.save2db", AsyncMock(return_value=True)), \
         patch("bot.workers.handlers.queue.save2db_queue_and_batches", AsyncMock(return_value=True)), \
         patch("bot.workers.handlers.queue.try_delete", AsyncMock()), \
         patch("bot.workers.handlers.queue.asyncio.sleep", AsyncMock()):
        # Attempt to clear active job at index 1 must fail safely
        await queue_handler.clearqueue(ev, "1", None)
        assert k1 in _bot.queue
        assert "executing" in ev.reply.await_args.args[0].lower()

        # Clear index 2 (k2 batch): must pop k2 from queue AND k2 from batch_queue while keeping k3!
        await queue_handler.clearqueue(ev, "2", None)
        assert k2 not in _bot.queue
        assert k2 not in _bot.batch_queue
        assert k3 in _bot.batch_queue
        assert k1 in _bot.queue

        # Range clear 0-2 must skip active k1 and clear k0 & k3
        await queue_handler.clearqueue(ev, "0-2", None)
        assert k1 in _bot.queue
        assert k0 not in _bot.queue
        assert k3 not in _bot.queue
        assert k3 not in _bot.batch_queue


@pytest.mark.asyncio
async def test_rem06_p1_a12_prefetch_and_status_respect_active_queue_id():
    """cache_dl and encodestat must not prefetch or misidentify active job when bypassed items sit at index 0."""
    k0 = (100, 1)  # Bypassed URI at [0]
    k1 = (100, 2)  # Active job at [1]
    k2 = (100, 3)  # Next processable job at [2]

    _bot.queue[k0] = ["url.mkv", (1, None), (None, None, ("aria2", "None"), None, (True, "https://x/url.mkv"))]
    _bot.queue[k1] = ["active.mkv", (1, None), (None, None, ("tg", "None"), None, (True, None))]
    _bot.queue[k2] = ["next_tg.mkv", (1, MagicMock(empty=False, text=None, video=SimpleNamespace(file_id="FILE_NEXT"))), (None, None, ("tg", "None"), None, (True, None))]
    einfo.queue_id = k1
    einfo.current = "active.mkv"

    prefetched = []

    async def fake_download2(dl, file, message=None, e=None, **kwargs):
        prefetched.append((dl, file, kwargs.get("target_qid")))

    # This test exercises queue ordering, not the developer machine's free space.
    ample_disk = SimpleNamespace(free=64 * 1024**3)
    with (
        patch.object(dl_helpers.shutil, "disk_usage", return_value=ample_disk),
        patch("bot.workers.downloaders.dl_helpers.download2", side_effect=fake_download2),
    ):
        await dl_helpers.cache_dl(active_queue_id=k1)

    assert prefetched == [("downloads/next_tg.mkv", "FILE_NEXT", k2)]

    with patch("bot.workers.auto.status.tg_gate.get_cached_me", AsyncMock(return_value=SimpleNamespace(first_name="Bot"))), \
         patch("bot.workers.auto.status.qparse", AsyncMock(side_effect=lambda fn, *a: fn)), \
         patch("bot.workers.auto.status.get_codec", AsyncMock(return_value="HEVC")):
        stat_msg = await status_mod.encodestat()

    assert "active.mkv" in stat_msg
    assert "next_tg.mkv" in stat_msg


@pytest.mark.asyncio
async def test_rem06_p1_a13_multipass_ffmpeg_snapshot_isolated_from_reset(tmp_path, monkeypatch):
    """Deleting/modifying ffmpeg2.txt mid-job via /reset -2 must not crash or alter active pass-2 template."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ffmpeg_file).write_text("ffmpeg -i {} -c:v libx265 {} -y\n", encoding="utf-8")
    (tmp_path / ffmpeg_file2).write_text("ffmpeg -i {} -c:v libsvtav1 {} -y\n", encoding="utf-8")

    ejob.reset(force=True)
    ejob.capture_snapshots()
    ejob.busy = True

    # Simulate pass 1 completed -> pending() now points to ffmpeg2.txt
    ejob.done()
    assert ejob.pending() == ffmpeg_file2

    # Owner runs /reset -2 mid-job (deletes ffmpeg2.txt on disk)
    ev = MagicMock(sender_id=123456789)
    ev.reply = AsyncMock()
    with patch("bot.workers.handlers.manage.user_is_owner", return_value=True), \
         patch("bot.workers.handlers.manage.save2db2", AsyncMock()):
        await manage.reffmpeg(ev, "-2", None)

    assert not (tmp_path / ffmpeg_file2).exists()
    # Active job's snapshotted template & codec parsing remain intact!
    assert "libsvtav1" in ejob.get_template(ffmpeg_file2)
    codec_label = await get_codec(ffmpeg_file2)
    assert codec_label
