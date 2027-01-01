"""Regression tests for delivery receipt mutation guards, ladder dedup/settlement, and cancel retention."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import backup_utils, db_utils, queue_utils
from bot.web import api, server
from bot.workers.auto import job_control, transcode
from bot.workers.handlers import queue as queue_facade
from bot.workers.handlers import queue_bulk
from bot.workers.uploaders import receipts
from tests.dashboard_client import dashboard_post


def _entry(name="ep01.mkv", uid=101, uri="https://8.8.8.8/ep01.mkv"):
    return [name, (uid, None), ("-c:v libx265", None, ("aria2", "None"), None, (False, uri))]


def _receipt_meta(**extra):
    meta = {
        receipts._FIELD: {
            "deadbeef": {"pending": True, "destination": "telegram", "messages": []},
        }
    }
    meta.update(extra)
    return meta


@pytest.fixture
def clean_queue_state(monkeypatch):
    orig_q = dict(_bot.queue)
    orig_meta = dict(_bot.queue_meta)
    orig_bq = dict(_bot.batch_queue)
    orig_hist = _bot.encode_history
    orig_ver = _bot.queue_version
    orig_paused = list(_bot.paused)
    _bot.queue.clear()
    _bot.queue_meta.clear()
    _bot.batch_queue.clear()
    _bot.encode_history = {}
    _bot.paused.clear()
    monkeypatch.setattr(queue_facade, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(queue_facade, "user_is_owner", lambda _u: True)
    monkeypatch.setattr(queue_utils, "user_is_allowed", lambda _u: True)
    monkeypatch.setattr(queue_utils, "user_is_owner", lambda _u: True)
    monkeypatch.setattr(queue_utils, "is_any_stage_active", lambda: False)
    try:
        yield
    finally:
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.queue_meta.clear()
        _bot.queue_meta.update(orig_meta)
        _bot.batch_queue.clear()
        _bot.batch_queue.update(orig_bq)
        _bot.encode_history = orig_hist
        _bot.queue_version = orig_ver
        _bot.paused[:] = orig_paused


@pytest.mark.asyncio
async def test_dashboard_preset_blocks_row_with_delivery_receipts(clean_queue_state, monkeypatch):
    qid0 = (1, 1)
    qid1 = (1, 2)
    _bot.queue.update({qid0: _entry("a.mkv"), qid1: _entry("b.mkv")})
    _bot.queue_meta[qid1] = _receipt_meta(preset="fast")
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(api, "save2db", save)
    monkeypatch.setattr(api, "load_presets", lambda: {"fast": {}, "anime": {}})

    async with TestClient(TestServer(server.create_app("owner-token"))) as client:
        res = await dashboard_post(
            client,
            "/api/queue/preset",
            headers={"Authorization": "Bearer owner-token"},
            json={"id": api.identity(qid1), "preset": "anime", "revision": _bot.queue_version},
        )
    assert res.status == 409
    assert _bot.queue_meta[qid1]["preset"] == "fast"
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_qm_setp_blocks_row_with_delivery_receipts(clean_queue_state, monkeypatch):
    qid0 = (1, 10)
    qid1 = (1, 11)
    _bot.queue.update({qid0: _entry("a.mkv"), qid1: _entry("b.mkv")})
    _bot.queue_meta[qid1] = _receipt_meta(preset="fast")
    tok = queue_utils.register_qm_key(qid1)
    save = AsyncMock(return_value=True)
    alerts = []

    async def fake_answer(_q, text="", **_kw):
        alerts.append(text)

    monkeypatch.setattr("bot.utils.db_utils.save2db", save)
    monkeypatch.setattr("bot.utils.preset_utils.load_presets", lambda: {"fast": {}, "anime": {}})
    monkeypatch.setattr(queue_utils, "safe_callback_answer", fake_answer)
    monkeypatch.setattr("bot.utils.bot_utils.encode_info", SimpleNamespace(queue_id=None))

    query = SimpleNamespace(
        data=f"qm_setp_{tok}_1_anime",
        sender_id=101,
        chat_id=1,
        message_id=99,
        from_user=SimpleNamespace(id=101),
    )
    await queue_utils.handle_queue_manage_callback(None, query)
    assert _bot.queue_meta[qid1]["preset"] == "fast"
    save.assert_not_awaited()
    assert any("receipt" in a.lower() for a in alerts), f"unexpected alerts: {alerts!r}"


@pytest.mark.asyncio
async def test_qbulk_preset_target_and_qundo_skip_receipt_rows(clean_queue_state, monkeypatch):
    qid0 = (1, 20)
    qid_rcpt = (1, 21)
    qid_ok = (1, 22)
    _bot.queue.update({
        qid0: _entry("active.mkv"),
        qid_rcpt: _entry("rcpt.mkv"),
        qid_ok: _entry("ok.mkv"),
    })
    _bot.queue_meta[qid_rcpt] = _receipt_meta(preset="fast", target_size_bytes=1000)
    _bot.queue_meta[qid_ok] = {"preset": "fast"}
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(queue_facade, "save2db", save)
    monkeypatch.setattr(queue_facade, "save2db_queue_and_batches", save)
    monkeypatch.setattr("bot.utils.preset_utils.get_preset", lambda p: {"name": p})
    monkeypatch.setattr(queue_facade, "_get_in_flight_upload_qids", lambda: frozenset())
    monkeypatch.setattr(queue_facade, "einfo", SimpleNamespace(queue_id=qid0))

    ok, html, affected = await queue_bulk._execute_bulk_queue_action(
        "preset", "mkv", action_arg="anime", actor_id=101
    )
    assert ok is True, html
    assert affected == 1
    assert _bot.queue_meta[qid_rcpt]["preset"] == "fast"
    assert _bot.queue_meta[qid_ok]["preset"] == "anime"

    ok2, html2, affected2 = await queue_bulk._execute_bulk_queue_action(
        "target", "mkv", action_arg="50m", actor_id=101
    )
    assert ok2 is True, html2
    assert affected2 == 1
    assert _bot.queue_meta[qid_rcpt]["target_size_bytes"] == 1000
    assert _bot.queue_meta[qid_ok]["target_size_bytes"] == 50 * 1024 * 1024

    # If a receipt arrives on qid_ok before /qundo, undo must not revert receipt-key fields.
    _bot.queue_meta[qid_ok][receipts._FIELD] = {"cafe": {"pending": True}}
    replies = []
    monkeypatch.setattr(queue_facade, "reply_message", AsyncMock(side_effect=lambda _e, t, **_kw: replies.append(t)))
    await queue_bulk.qundo_cmd(SimpleNamespace(sender_id=101), "", None)
    assert _bot.queue_meta[qid_ok]["target_size_bytes"] == 50 * 1024 * 1024


@pytest.mark.asyncio
async def test_edit_queue_blocks_uri_change_with_delivery_receipts(clean_queue_state, monkeypatch):
    qid0 = (1, 30)
    qid1 = (1, 31)
    _bot.queue.update({qid0: _entry("a.mkv"), qid1: _entry("b.mkv", uri="https://8.8.8.8/orig.mkv")})
    _bot.queue_meta[qid1] = _receipt_meta()
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(queue_facade, "save2db", save)
    replies = []

    async def fake_reply(text):
        replies.append(text)

    ev = SimpleNamespace(sender_id=101, reply=fake_reply)
    await queue_facade.edit_queue(ev, "1 -u https://8.8.8.8/new.mkv", None)
    assert _bot.queue[qid1][2][4][1] == "https://8.8.8.8/orig.mkv"
    save.assert_not_awaited()
    assert any("receipt" in r.lower() for r in replies)


@pytest.mark.asyncio
async def test_ladder_cmd_deduplicates_url_and_tg_and_preserves_unknown_or_committed_save(
    clean_queue_state, monkeypatch
):
    replies = []

    async def fake_reply(_ev, text, **_kw):
        assert not queue_facade.queue_lock.locked(), "Telegram reply must run outside queue_lock"
        replies.append(str(text))

    monkeypatch.setattr(queue_facade, "reply_message", fake_reply)
    monkeypatch.setattr(queue_facade, "get_filename", lambda _m: "clip.mkv")
    monkeypatch.setattr(queue_facade, "save2db", AsyncMock(return_value=True))

    # 1. URL dedup against existing queue item
    _bot.queue[(1, 1)] = _entry("existing.mkv", uri="https://8.8.8.8/dup.mkv")
    ev_url = SimpleNamespace(sender_id=101, chat_id=1, id=2, is_reply=False)
    await queue_facade.ladder_cmd(ev_url, "720p,480p https://8.8.8.8/dup.mkv", None)
    assert list(_bot.queue) == [(1, 1)]
    assert any("duplicate" in r.lower() or "already" in r.lower() for r in replies)

    # 2. Telegram file_unique_id dedup against active queue
    _bot.queue_meta[(1, 1)] = {"file_unique_id": "AgAD-DUP-1"}
    rep_msg = SimpleNamespace(id=55, file=object())
    media_msg = SimpleNamespace(
        id=55,
        empty=False,
        video=SimpleNamespace(file_size=1024, file_unique_id="AgAD-DUP-1"),
        document=None,
    )
    client = SimpleNamespace(get_messages=AsyncMock(return_value=media_msg))
    ev_tg = SimpleNamespace(
        sender_id=101, chat_id=1, id=3, is_reply=True, get_reply_message=AsyncMock(return_value=rep_msg)
    )
    await queue_facade.ladder_cmd(ev_tg, "720p,480p", client)
    assert list(_bot.queue) == [(1, 1)]

    # 3. Unknown write outcome must NOT roll back in-memory queue
    monkeypatch.setattr(queue_facade, "save2db", AsyncMock(side_effect=db_utils.QueueWriteUnknown("timeout")))
    ev_unk = SimpleNamespace(sender_id=101, chat_id=1, id=4, is_reply=False)
    await queue_facade.ladder_cmd(ev_unk, "720p,480p https://8.8.8.8/fresh_unk.mkv", None)
    assert (1, 4) in _bot.queue, f"replies={replies!r}"

    # 4. SettledCancellation("committed") must NOT roll back in-memory queue
    monkeypatch.setattr(
        queue_facade,
        "save2db",
        AsyncMock(side_effect=db_utils.SettledCancellation("committed")),
    )
    ev_com = SimpleNamespace(sender_id=101, chat_id=1, id=5, is_reply=False)
    with pytest.raises(asyncio.CancelledError):
        await queue_facade.ladder_cmd(ev_com, "720p,480p https://8.8.8.8/fresh_com.mkv", None)
    assert (1, 5) in _bot.queue


@pytest.mark.asyncio
async def test_finish_cancel_sets_keep_job_map_on_unknown_write(clean_queue_state, monkeypatch):
    qid = (1, 90)
    _bot.queue[qid] = _entry("cancelme.mkv")
    monkeypatch.setattr(
        transcode,
        "save2db_queue_and_batches",
        AsyncMock(side_effect=db_utils.QueueWriteUnknown("ambiguous")),
    )
    job = SimpleNamespace(queue_id=qid, keep_job_map=False)
    with pytest.raises(db_utils.QueueWriteUnknown):
        await job_control._finish_cancel(job, requeue=False)
    assert job.keep_job_map is True


def test_restore_subtitles_claims_receipt_rows_first_to_avoid_renaming_key(tmp_path, monkeypatch):
    from bot.utils import web_subs

    sub_root = tmp_path / "temp" / "web_subs"
    sub_root.mkdir(parents=True)
    monkeypatch.setattr(web_subs, "ROOT", str(sub_root))
    monkeypatch.setattr(web_subs, "checked", lambda p: str(tmp_path / p) if not str(p).startswith("/") else p)
    monkeypatch.setattr(
        web_subs,
        "store",
        lambda p, d: (sub_root / p.split("/")[-1]).write_bytes(d),
    )
    shared = f"{sub_root}/" + "a" * 32 + ".srt"
    jobs = {
        "no_rcpt": {"web_subtitle": shared, "subtitle_mode": "softsub"},
        "has_rcpt": {
            "web_subtitle": shared,
            "subtitle_mode": "softsub",
            receipts._FIELD: {"x": {"pending": True}},
        },
    }
    embedded = {shared: b"1\n00:00:00,000 --> 00:00:01,000\nHi\n"}
    created, warnings, reserved = [], [], set()
    backup_utils._restore_subtitles(jobs, embedded, created, warnings, reserved)
    assert jobs["has_rcpt"]["web_subtitle"] == shared
    assert jobs["no_rcpt"]["web_subtitle"] != shared

def test_restore_subtitles_refuses_to_rename_receipt_bound_collision(tmp_path, monkeypatch):
    from bot.utils import web_subs

    path = str(tmp_path / "same.srt")
    monkeypatch.setattr(web_subs, "checked", lambda p: p)
    row = {"web_subtitle": path, "subtitle_mode": "softsub",
           receipts._FIELD: {"x": {"pending": True}}}
    data = {path: b"subtitle"}
    with pytest.raises(ValueError, match="delivery receipts"):
        backup_utils._restore_subtitles({"pending": row}, data, [], [], {path})
    assert row["web_subtitle"] == path and row["subtitle_mode"] == "softsub"
    with pytest.raises(ValueError, match="delivery receipts"):
        backup_utils._restore_subtitles({"pending": row}, {}, [], [], set())
    assert row["web_subtitle"] == path and row["subtitle_mode"] == "softsub"
