"""Queue and RSS mutations must publish only after the durable write succeeds."""

import asyncio
import copy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from bot import batch_lock, queue_lock, rss_dict_lock
from bot.config import _bot
from bot.utils import backup_utils, db_utils, queue_query, queue_utils
from bot.workers.auto import pipeline, transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import e_callbacks, manage, media_tools, queue

OWNER = 123456789
QID = (1, 3)


def entry(i):
    return [f"ep{i}.mkv", (OWNER, None), ("", "", ("tg", "None"), None, (False, None))]


@pytest.fixture(params=["false", "error", "cancel"])
def failure(request):
    return request.param


def failed_save(monkeypatch, module, name, failure, *, batches=False, rss=False, queued=True):
    locks = []

    async def save(*args, **kwargs):
        locks.append(
            (
                queue_lock.owned_by_current_task(),
                batch_lock.owned_by_current_task(),
                rss_dict_lock.owned_by_current_task(),
            )
        )
        if failure == "cancel":
            raise asyncio.CancelledError
        if failure == "error":
            raise OSError("disk full")
        return False

    monkeypatch.setattr(module, name, save)

    def verify():
        assert locks == [(queued and not rss, batches, rss)]

    return verify


async def attempt(coro, failure):
    async with asyncio.timeout(4):
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await coro
        else:
            return await coro


@pytest.fixture
def jobs(monkeypatch):
    for i in range(1, 4):
        _bot.queue[1, i] = entry(i)
    _bot.queue_meta[QID] = {"file_unique_id": "abc", "preset": "old"}
    _bot.batch_queue[QID] = ["torrent", {0: 1}]
    _bot.job_map_overrides["1:3"] = "override"
    monkeypatch.setattr(transcode, "_job_attempts", {QID: 1, str(QID): 1})
    monkeypatch.setattr(queue, "_active_queue_uids", {"abc": QID})
    monkeypatch.setattr(queue.einfo, "queue_id", (1, 1))
    monkeypatch.setattr(dl_helpers, "cancel_prefetch", Mock())
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    maps = [
        _bot.queue,
        _bot.queue_meta,
        _bot.batch_queue,
        _bot.job_map_overrides,
        transcode._job_attempts,
        queue._active_queue_uids,
    ]
    original = copy.deepcopy(maps)

    def verify():
        assert list(_bot.queue) == list(original[0])
        assert maps == original
        dl_helpers.cancel_prefetch.assert_not_called()

    return verify


@pytest.mark.parametrize("action", ["setp", "pset", "top", "del"])
async def test_manager_rollback(monkeypatch, jobs, failure, action):
    deleting = action == "del"
    verify = failed_save(
        monkeypatch,
        db_utils,
        "save2db_queue_and_batches" if deleting else "save2db",
        failure,
        batches=deleting,
    )
    monkeypatch.setattr(queue_utils, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr("bot.utils.preset_utils.load_presets", lambda: {"new": {"cmd": "-c copy"}})
    token = queue_utils.register_qm_key(QID)
    query = NS(sender_id=OWNER, chat_id=1, message_id=5, data=f"qm_{action}_{token}_1_new".encode())
    await attempt(queue_utils.handle_queue_manage_callback(None, query), failure)
    verify()
    jobs()
    alert = queue_utils.safe_callback_answer.await_args
    assert alert.kwargs["show_alert"] and "persist" in alert.args[1]


@pytest.mark.parametrize("text", ["2", "1-2", "all -y"])
async def test_clear_lock_order(monkeypatch, jobs, failure, text):
    verify = failed_save(monkeypatch, queue, "save2db_queue_and_batches", failure, batches=True)
    acquire = batch_lock.acquire
    order = []

    async def traced(lock):
        if lock is batch_lock:
            order.append(queue_lock.owned_by_current_task())
            return await acquire()
        return await original(lock)

    original = type(batch_lock).acquire
    monkeypatch.setattr(type(batch_lock), "acquire", traced)
    event = NS(sender_id=OWNER, reply=AsyncMock())
    await attempt(queue.clearqueue(event, text, None), failure)
    assert order and all(order)
    verify()
    jobs()


async def test_backup_cancel(monkeypatch):
    _bot.queue[QID] = entry(3)
    payload = backup_utils.build_backup_payload(queue={(1, 4): entry(4)}, queue_meta={})
    verify = failed_save(monkeypatch, db_utils, "save2db", "cancel", batches=True)
    await attempt(backup_utils.restore_backup_payload(payload), "cancel")
    verify()
    assert _bot.queue == {QID: entry(3)}
    assert not _bot.queue_meta and not _bot.batch_queue


@pytest.mark.parametrize("action", ["del", "top", "pri"])
async def test_bulk_rollback(monkeypatch, jobs, failure, action):
    deleting = action == "del"
    verify = failed_save(
        monkeypatch,
        queue,
        "save2db_queue_and_batches" if deleting else "save2db",
        failure,
        batches=deleting,
    )
    undo = queue_query.save_queue_undo_snapshot({}, {}, "prior")
    result = await attempt(
        queue._execute_bulk_queue_action(action, "ep3", action_arg="high", actor_id=OWNER), failure
    )
    verify()
    jobs()
    assert queue_query.peek_queue_undo_snapshot() is undo
    if failure != "cancel":
        ok, msg, count = result
        assert not ok and not count and "persist" in msg


@pytest.mark.parametrize(
    "handler,args",
    [
        (queue.sort_queue, "name desc"),
        (queue.move_queue, "2 1"),
        (queue.promote_queue, "2"),
        (queue.edit_queue, "2 -d changed.mkv"),
    ],
)
async def test_queue_edits_rollback(monkeypatch, jobs, handler, args):
    undo = queue_query.save_queue_undo_snapshot({(1, 4): entry(4)}, {}, "prior")
    verify = failed_save(monkeypatch, queue, "save2db", "false")
    event = NS(sender_id=OWNER, reply=AsyncMock())
    await handler(event, args, None)
    verify()
    jobs()
    assert queue_query.peek_queue_undo_snapshot() is undo
    assert "persist" in str(event.reply.await_args or queue.reply_message.await_args)


@pytest.mark.parametrize("mode", ["link", "multi", "torrent", "batch", "multi_batch", "tg"])
async def test_enqueue_rollback(monkeypatch, failure, mode):
    monkeypatch.setattr(_bot, "sas", True)
    monkeypatch.setattr(_bot, "sqs", True)
    monkeypatch.setattr(queue, "_active_queue_uids", {})
    monkeypatch.setattr(queue, "logger", AsyncMock())
    monkeypatch.setattr(queue, "reply_message", AsyncMock())
    monkeypatch.setattr(queue, "get_filename", lambda _: "movie.mkv")
    monkeypatch.setattr(queue, "bot_is_paused", lambda: False)
    monkeypatch.setattr(queue, "release_pause_lease_now", Mock())
    monkeypatch.setattr(queue, "acquire_pause_lease", Mock(return_value="token"))
    batch = "batch" in mode
    multi = "multi" in mode
    url = "https://example.com/movie.mkv"
    file = NS(
        error=None,
        name="movie.mkv",
        size=123,
        count=2 if batch else 1,
        file_list=["movie.mkv", "other.mkv"],
    )
    monkeypatch.setattr(queue, "get_leech_name", AsyncMock(return_value=file))
    monkeypatch.setattr(queue, "get_torrent", AsyncMock(return_value=file))
    monkeypatch.setattr(queue, "batch_preview", AsyncMock(return_value=[file, {0: 1}]))
    verify = failed_save(
        monkeypatch, queue, "save2db_queue_and_batches" if batch else "save2db", failure, batches=batch
    )
    first = NS(file=None, text=url, id=8, reply=AsyncMock())
    event = NS(
        sender_id=OWNER,
        chat_id=OWNER,
        id=4,
        reply=AsyncMock(),
        reply_to=None,
        is_reply=multi,
        reply_to_msg_id=8,
        get_reply_message=AsyncMock(return_value=first),
        from_user=NS(id=OWNER),
        document=None,
        video=NS(file_unique_id="uid", file_size=123, duration=10),
    )
    client = NS(get_messages=AsyncMock(return_value=first))
    if mode == "tg":
        coro = queue.pencode(event)
    else:
        handler = queue.enleech if mode in ("link", "multi") else queue.enleech2
        coro = handler(event, ("-b -y " if batch else "") + ("2" if multi else url), client)
    await attempt(coro, failure)
    verify()
    assert (
        not _bot.queue and not _bot.queue_meta and not queue._active_queue_uids and not _bot.batch_queue
    )
    assert "persist" in str(
        queue.reply_message.await_args or event.reply.await_args or first.reply.await_args
    )


@pytest.mark.parametrize(
    "handler,args",
    [
        (manage.rss_editor, "-p old"),
        (manage.del_rss, "old"),
        (manage.rss_sub, "-c /l -t new https://example.com/rss"),
    ],
)
async def test_rss_rollback(monkeypatch, handler, args, failure):
    original = {"old": {"paused": False}, "untouched": {"paused": True}}
    monkeypatch.setattr(_bot, "rss_dict", copy.deepcopy(original))
    verify = failed_save(monkeypatch, manage, "save2db2", failure, rss=True)
    monkeypatch.setattr(
        manage,
        "get_html",
        AsyncMock(
            return_value="<rss><channel><title>test</title><item><title>1</title><link>https://example.com/a</link></item></channel></rss>"
        ),
    )
    monkeypatch.setattr(manage, "logger", AsyncMock())
    monkeypatch.setattr(manage, "avoid_flood", AsyncMock())
    event = NS(sender_id=OWNER, reply=AsyncMock())
    await attempt(handler(event, args, None), failure)
    verify()
    assert _bot.rss_dict == original and list(_bot.rss_dict) == list(original)
    assert "persist" in event.reply.await_args.args[0]
    manage.avoid_flood.assert_not_awaited()


@pytest.mark.parametrize("handler", [manage._execute_clean_queue, manage._execute_clean_all])
async def test_clean_rollback(monkeypatch, jobs, failure, handler):
    verify = failed_save(monkeypatch, manage, "save2db_queue_and_batches", failure, batches=True)
    monkeypatch.setattr(pipeline.upload_pipeline, "cancel_all", AsyncMock())
    monkeypatch.setattr(manage, "qclean", AsyncMock())
    result = await attempt(handler(), failure)
    verify()
    jobs()
    manage.qclean.assert_not_awaited()
    if handler is manage._execute_clean_queue:
        pipeline.upload_pipeline.cancel_all.assert_not_awaited()
    else:
        pipeline.upload_pipeline.cancel_all.assert_awaited_once()
    if failure != "cancel":
        assert "persist" in result


@pytest.mark.parametrize("single", [True, False])
async def test_failed_retry_rollback(monkeypatch, failure, single):
    item = {"queue_id": QID, "job_entry": entry(3), "queue_meta": {"crf": 28}}
    monkeypatch.setattr(_bot, "failed_jobs", [item])
    monkeypatch.setattr(transcode, "persist_failed_jobs", Mock())
    verify = failed_save(
        monkeypatch, db_utils if single else media_tools, "save2db", failure, batches=True
    )
    if single:
        e_callbacks.retry_buttons(item, NS(chat_id=123, id=4))
        token = next(reversed(e_callbacks._retry_tokens))
        result = await attempt(e_callbacks.retry_job(OWNER, 123, 4, f"rjob_m_{token}"), failure)
        assert token in e_callbacks._retry_tokens
        e_callbacks._retry_tokens.pop(token)
    else:
        monkeypatch.setattr(media_tools, "reply_message", AsyncMock(side_effect=lambda _, msg, **kw: msg))
        result = await attempt(media_tools.failed_cmd(NS(sender_id=OWNER), "retry", None), failure)
    verify()
    if failure != "cancel":
        assert "persist" in result
    assert not _bot.queue and not _bot.queue_meta and _bot.failed_jobs == [item]
    transcode.persist_failed_jobs.assert_not_called()


async def test_crf_rollback(monkeypatch, tmp_path, failure):
    path = tmp_path / "ffmpeg.txt"
    original = b'ffmpeg -i "{}" -crf 27 "{}"\r\n'
    path.write_bytes(original)
    monkeypatch.setattr(media_tools, "ffmpeg_file", str(path))
    monkeypatch.setattr(media_tools, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(media_tools, "extract_callback_identity", lambda q: (OWNER, 1, 1, "crfa_23"))
    verify = failed_save(monkeypatch, media_tools, "save2db2", failure, queued=False)
    await attempt(media_tools.apply_crftest_callback(None, NS()), failure)
    verify()
    assert path.read_bytes() == original
    if failure != "cancel":
        assert "persist" in media_tools.safe_callback_answer.await_args.args[1]


async def test_web_rss_cancel(monkeypatch):
    from bot.web import intake

    monkeypatch.setattr(_bot, "rss_dict", {"feed": {"paused": False}})
    verify = failed_save(monkeypatch, db_utils, "save2db2", "cancel", rss=True)
    await attempt(intake.rss_action("toggle", {"title": "feed"}), "cancel")
    verify()
    assert _bot.rss_dict == {"feed": {"paused": False}}


async def test_rss_monitor_cursor_rollback(monkeypatch):
    from bot.utils import rss_utils

    original = {"feed": {"init_cursor_only": True, "link": "https://example.com/rss"}}
    monkeypatch.setattr(_bot, "rss_dict", copy.deepcopy(original))
    monkeypatch.setattr(rss_utils.conf, "RSS_CHAT", "123")
    monkeypatch.setattr(rss_utils, "get_html", AsyncMock(return_value="feed"))
    monkeypatch.setattr(
        rss_utils,
        "sync_to_async",
        AsyncMock(return_value=NS(entries=[{"link": "item", "title": "title"}])),
    )
    monkeypatch.setattr(rss_utils, "log", Mock())
    monkeypatch.setattr(_bot, "rss_ran_once", True)
    verify = failed_save(monkeypatch, rss_utils, "save2db2", "false", rss=True)
    await rss_utils.rss_monitor()
    verify()
    assert _bot.rss_dict == original


async def test_batch_selection_is_staged(monkeypatch):
    from bot.utils import batch_utils

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(batch_utils, "save2db", AsyncMock())
    event = NS(sender_id=OWNER, reply=AsyncMock(return_value=NS(delete=AsyncMock())))
    torrent = NS(file_list=["episode.mkv", "notes.txt"])
    selection = await batch_utils.batch_preview(
        event, torrent, *QID, "", "", select_all=True, defer_save=True
    )
    assert selection == [torrent, {0: 1, 1: 3}]
    assert not _bot.batch_queue
    batch_utils.save2db.assert_not_awaited()


async def test_saved_view_save_failure(monkeypatch, jobs):
    token = queue_query.register_qfilter_token("ep3", OWNER, reviewed_ids=[QID])
    monkeypatch.setattr(queue, "extract_callback_identity", lambda _: (OWNER, 1, 1, f"qv_del_{token}"))
    monkeypatch.setattr(queue, "safe_callback_answer", AsyncMock())
    verify = failed_save(monkeypatch, queue, "save2db_queue_and_batches", "false", batches=True)
    await queue.saved_queue_view_callback(None, NS())
    verify()
    jobs()
    assert "persist" in queue.safe_callback_answer.await_args.args[1]


async def test_bulk_cancel_alert(monkeypatch, jobs):
    verify = failed_save(monkeypatch, queue, "save2db_queue_and_batches", "cancel", batches=True)
    await attempt(queue.qbulk_cmd(NS(sender_id=OWNER), "del ep3"), "cancel")
    verify()
    jobs()
    assert "persist" in queue.reply_message.await_args.args[1]


async def test_qundo_batch_selections(monkeypatch, jobs):
    monkeypatch.setattr(queue, "save2db_queue_and_batches", AsyncMock(return_value=True))
    selections = _bot.batch_queue[QID][1]
    assert (await queue._execute_bulk_queue_action("del", "ep3", actor_id=OWNER))[0]
    selections.clear()
    _bot.queue[1, 4] = entry(4)
    _bot.batch_queue[1, 4] = ["new", {1: 2}]
    _bot.batch_queue[1, 1] = ["active", {2: 1}]
    await queue.qundo_cmd(NS(sender_id=OWNER), "")
    assert _bot.batch_queue[QID] == ["torrent", {0: 1}]
    assert _bot.batch_queue[1, 4] == ["new", {1: 2}]
    assert _bot.batch_queue[1, 1] == ["active", {2: 1}]
    assert queue.save2db_queue_and_batches.await_count == 2


@pytest.mark.parametrize("action", ["pri", "del"])
async def test_qundo_later_removal(monkeypatch, jobs, action):
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(queue, "save2db_queue_and_batches", AsyncMock(return_value=True))
    assert (await queue._execute_bulk_queue_action(action, "ep3", action_arg="high", actor_id=OWNER))[0]
    if action == "del":
        _bot.queue[QID] = entry(3)
        async with queue_lock, batch_lock:
            assert await queue._remove_jobs_locked([QID])
    else:
        _bot.queue.pop(QID)
        _bot.batch_queue.pop(QID)
    await queue.qundo_cmd(NS(sender_id=OWNER), "")
    assert QID not in _bot.queue and QID not in _bot.queue_meta and QID not in _bot.batch_queue


async def test_qundo_atomic_failure(monkeypatch, jobs, failure):
    monkeypatch.setattr(queue, "save2db_queue_and_batches", AsyncMock(return_value=True))
    assert (await queue._execute_bulk_queue_action("del", "ep3", actor_id=OWNER))[0]
    snap = queue_query.peek_queue_undo_snapshot()
    verify = failed_save(monkeypatch, queue, "save2db_queue_and_batches", failure, batches=True)
    await attempt(queue.qundo_cmd(NS(sender_id=OWNER), ""), failure)
    verify()
    assert queue_query.peek_queue_undo_snapshot() is snap
    assert QID not in _bot.queue and QID not in _bot.queue_meta and QID not in _bot.batch_queue


@pytest.mark.parametrize("operation", ["rename", "mux", "ffmpeg", "filter", "autoname", "permit", "unpermit"])
async def test_owner_config_rollback(monkeypatch, tmp_path, operation, failure):
    from bot.workers.handlers import stuff

    path = tmp_path / "config.txt"
    path.write_bytes(b"original\r\n")
    for attr in ("ffmpeg_file", "mux_file", "filter_file", "rename_file"):
        monkeypatch.setattr(manage, attr, str(path))
    monkeypatch.setattr(_bot, "custom_rename", "original")
    original = ["2222"] if operation == "unpermit" else []
    monkeypatch.setattr(_bot, "temp_users", original.copy())
    monkeypatch.setattr(manage, "reply_message", AsyncMock())
    monkeypatch.setattr(manage, "logger", AsyncMock())
    module = stuff if operation.endswith("permit") else manage
    verify = failed_save(monkeypatch, module, "save2db2", failure, queued=False)
    event = NS(sender_id=OWNER, reply=AsyncMock(), is_reply=False)
    handler, arg = {
        "rename": (manage.custom_rename, "changed"),
        "mux": (manage.set_mux_args, "-map 0"),
        "ffmpeg": (manage.reffmpeg, ""),
        "filter": (manage.rmfilter, ""),
        "autoname": (manage.auto_rename, "before|after"),
        "permit": (stuff.temp_auth, "2222"),
        "unpermit": (stuff.temp_unauth, "2222"),
    }[operation]
    await attempt(handler(event, arg, None), failure)
    verify()
    assert _bot.custom_rename == "original"
    assert _bot.temp_users == original
    assert path.read_bytes() == b"original\r\n"


async def test_batch_edit_rollback(monkeypatch, jobs, failure):
    from bot.utils import batch_utils

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    event = NS(sender_id=OWNER, reply=AsyncMock(return_value=NS(delete=AsyncMock())))
    verify = failed_save(monkeypatch, batch_utils, "save2db", failure, batches=True)
    torrent = NS(file_list=["episode.mkv"])
    _bot.batch_queue[QID] = [torrent, {0: 2}]
    result = await attempt(batch_utils.batch_preview(
        event, torrent, *QID, "", "", reuse=True, select_all=True
    ), failure)
    verify()
    assert not result and _bot.batch_queue[QID] == [torrent, {0: 2}]


async def test_batch_reply_cancel(monkeypatch):
    from bot.utils import batch_utils

    monkeypatch.setattr(_bot, "batch_ing", [])
    event = NS(sender_id=OWNER, reply=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await batch_utils.batch_preview(event, NS(file_list=[]), *QID, "", "")
    assert not _bot.batch_ing


async def test_qundo_preserves_later_studio_edits(monkeypatch, jobs):
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(queue, "save2db_queue_and_batches", AsyncMock(return_value=True))
    assert (await queue._execute_bulk_queue_action("pri", "ep3", action_arg="high", actor_id=OWNER))[0]
    _bot.queue_meta[QID].update(web_subtitle="later.srt", subtitle_mode="softsub")
    _bot.queue[QID] = entry(33)
    await queue.qundo_cmd(NS(sender_id=OWNER), "")
    assert _bot.queue[QID] == entry(33)
    assert _bot.queue_meta[QID]["web_subtitle"] == "later.srt"
    assert "priority" not in _bot.queue_meta[QID]


async def test_qundo_deleted_subtitle(monkeypatch, jobs, tmp_path):
    from bot.utils import web_subs

    monkeypatch.chdir(tmp_path)
    path = "temp/web_subs/" + "a" * 32 + ".srt"
    web_subs.store(path, b"text")
    _bot.queue_meta[QID].update(web_subtitle=path, subtitle_mode="softsub")
    monkeypatch.setattr(queue, "save2db_queue_and_batches", AsyncMock(return_value=True))
    assert (await queue._execute_bulk_queue_action("del", "ep3", actor_id=OWNER))[0]
    await queue.qundo_cmd(NS(sender_id=OWNER), "")
    assert not (tmp_path / path).exists()
    assert "web_subtitle" not in _bot.queue_meta[QID]
    assert "subtitle_mode" not in _bot.queue_meta[QID]


async def test_replace_backup_subtitle_cleanup(monkeypatch, jobs, tmp_path):
    from bot.utils import web_subs

    monkeypatch.chdir(tmp_path)
    path = "temp/web_subs/" + "b" * 32 + ".srt"
    web_subs.store(path, b"text")
    _bot.queue_meta[QID].update(web_subtitle=path, subtitle_mode="softsub")
    bundle = {"version": 1, "queue": []}
    await backup_utils.restore_backup_payload(bundle, mode="replace", dry_run=True)
    assert (tmp_path / path).exists()
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=True))
    await backup_utils.restore_backup_payload(bundle, mode="replace", confirm_empty=True)
    assert QID not in _bot.queue and not (tmp_path / path).exists()


async def test_configure_batch_isolation(monkeypatch, jobs):
    from bot.web import api
    from aiohttp import web

    async def fail():
        async with batch_lock:
            _bot.batch_queue[1, 2] = ["new", {1: 2}]
        return False

    monkeypatch.setattr(api, "save2db", fail)
    with pytest.raises(web.HTTPServiceUnavailable):
        await api.configure(dict(id=api.identity(QID), revision=_bot.queue_version, rename="new"))
    assert (1, 2) in _bot.batch_queue


async def test_rss_add_dns_failure(monkeypatch):
    from bot.web import intake

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(side_effect=OSError))
    monkeypatch.setattr(db_utils, "save2db2", AsyncMock(return_value=True))
    with pytest.raises(intake.APIError):
        await intake.rss_action("add", {"title": "feed", "url": "https://feeds.example.org/rss"})
    db_utils.save2db2.assert_not_awaited()


async def test_quarantine_replay_rollback(monkeypatch, tmp_path, failure):
    from bot.utils import quarantine_utils as store

    monkeypatch.setattr(store, "STORE", tmp_path / "held.json")
    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
    transcode._record_failed_job(QID, "ep3", "corrupt", job_val=entry(3), err_type="INPUT_INVALID")
    verify = failed_save(monkeypatch, db_utils, "save2db", failure, batches=True)
    await attempt(store.command(["replay", "all"]), failure)
    verify()
    assert QID not in _bot.queue and QID not in _bot.queue_meta
    assert store.held_rows()


async def test_quarantine_file_failure(monkeypatch, tmp_path):
    from bot.utils import quarantine_utils as store

    monkeypatch.setattr(store, "STORE", tmp_path / "held.json")
    monkeypatch.setattr(_bot, "quarantine", {})
    monkeypatch.setattr(_bot, "quarantine_max_failures", 1)
    transcode._record_failed_job(QID, "ep3", "corrupt", job_val=entry(3), err_type="INPUT_INVALID")
    monkeypatch.setattr(db_utils, "save2db", AsyncMock(return_value=True))
    monkeypatch.setattr(store, "atomic_write_text", Mock(return_value=False))
    with pytest.raises(OSError):
        await store.command(["replay", "all"])
    assert db_utils.save2db.await_count == 2
    assert QID not in _bot.queue and store.held_rows()


async def test_bulk_target_refresh(monkeypatch, jobs):
    monkeypatch.setattr(queue, "save2db", AsyncMock(return_value=True))
    _bot.queue_meta[QID]["target_size"] = "100MB"
    assert (await queue._execute_bulk_queue_action("target", "ep3", action_arg="200MB", actor_id=OWNER))[0]
    assert _bot.queue_meta[QID].get("target_size", "200MB") == "200MB"
    assert _bot.queue_meta[QID]["target_size_bytes"] == 200 * 1024**2


@pytest.mark.parametrize("route", ["remove", "clear_idle", "manager", "clear"])
async def test_qundo_removal_paths(monkeypatch, jobs, route):
    from bot.web import api

    for module in (db_utils, api, queue):
        monkeypatch.setattr(module, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr("bot.utils.msg_utils.edit_message", AsyncMock())
    monkeypatch.setattr(queue_utils, "safe_callback_answer", AsyncMock())
    monkeypatch.setattr(queue, "try_delete", AsyncMock())
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert (await queue._execute_bulk_queue_action("del", "ep3", actor_id=OWNER))[0]
    snap = queue_query.peek_queue_undo_snapshot()
    assert QID not in queue_query.get_completed_qids_since_snapshot(snap)
    _bot.queue[QID] = entry(3)
    if route == "manager":
        token = queue_utils.register_qm_key(QID)
        query = NS(sender_id=OWNER, chat_id=1, message_id=5, data=f"qm_del_{token}_1_new".encode())
        await queue_utils.handle_queue_manage_callback(None, query)
    elif route == "clear":
        await queue.clearqueue(NS(sender_id=OWNER, reply=AsyncMock()), "2", None)
    else:
        await api.queue_action(route, dict(id=api.identity(QID), confirm=True, revision=_bot.queue_version))
    assert QID not in _bot.queue
    assert QID in queue_query.get_completed_qids_since_snapshot(snap)
    await queue.qundo_cmd(NS(sender_id=OWNER), "")
    assert QID not in _bot.queue


async def test_prefetch_requires_isolated_staging(monkeypatch):
    async def denied(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(dl_helpers, "file_io", denied)
    monkeypatch.setattr(dl_helpers.pyro, "download_media", AsyncMock())
    assert await dl_helpers.download2("downloads/test.mkv", "file-id", target_qid=QID) is None
    dl_helpers.pyro.download_media.assert_not_awaited()


@pytest.mark.parametrize("operation", ["clear", "bulk", "manager"])
async def test_committed_telegram_removal_finalizes_before_subtitle_cleanup(monkeypatch, jobs, operation):
    _bot.queue_meta[QID]["web_subtitle"] = "temp/web_subs/" + "a" * 32 + ".srt"
    prior = queue_query.save_queue_undo_snapshot({}, {}, "prior")
    monkeypatch.setattr(queue, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(db_utils, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(queue_utils, "safe_callback_answer", AsyncMock())
    entered = asyncio.Event()
    released = asyncio.Event()

    async def blocked_cleanup(*args, **kwargs):
        entered.set()
        await released.wait()

    monkeypatch.setattr(queue_utils.asyncio, "to_thread", blocked_cleanup)

    async def direct_clear():
        async with queue_lock, batch_lock:
            return await queue._remove_jobs_locked([QID])

    if operation == "clear":
        coro = direct_clear()
    elif operation == "bulk":
        coro = queue._execute_bulk_queue_action("del", "ep3", actor_id=OWNER)
    else:
        token = queue_utils.register_qm_key(QID)
        query = NS(sender_id=OWNER, chat_id=1, message_id=5, data=f"qm_del_{token}_1".encode())
        coro = queue_utils.handle_queue_manage_callback(None, query)
    task = asyncio.create_task(coro)
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    try:
        await asyncio.sleep(0)
        assert not task.done(), "cleanup must settle before cancellation returns"
    finally:
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert QID not in _bot.queue
    assert "abc" not in queue._active_queue_uids
    dl_helpers.cancel_prefetch.assert_called_once_with(target_qid=QID)
    if operation == "manager":
        queue_utils.safe_callback_answer.assert_not_awaited()
    if operation == "bulk":
        undo = queue_query.peek_queue_undo_snapshot()
        assert undo is not prior and QID in undo["deleted_keys"]
        assert QID not in undo["removed_again"]
        assert QID not in queue_query.get_completed_qids_since_snapshot(undo)


async def test_committed_snapshot_batches_owned_subtitle_cleanup(monkeypatch, jobs):
    from bot.utils import web_subs

    removed = [(1, 2), QID]
    for i, key in enumerate(removed):
        _bot.queue_meta.setdefault(key, {})["web_subtitle"] = "temp/web_subs/" + str(i) * 32 + ".srt"
    before = queue_utils.QueueSnapshot(deleting=True)
    for key in removed:
        _bot.queue.pop(key)
        _bot.queue_meta.pop(key)
    discard = Mock()
    monkeypatch.setattr(web_subs, "discard", discard)
    to_thread = AsyncMock(wraps=asyncio.to_thread)
    monkeypatch.setattr(queue_utils.asyncio, "to_thread", to_thread)
    assert await before.persist(AsyncMock(return_value=True))
    to_thread.assert_awaited_once()
    assert discard.call_count == 2


@pytest.mark.parametrize("operation", ["cancel_job", "clean_queue"])
async def test_cancel_during_committed_cleanup_does_not_leave_active_uid_or_undo(monkeypatch, jobs, operation):
    from bot.workers.auto import job_control

    _bot.queue_meta[QID]["web_subtitle"] = "temp/web_subs/" + "a" * 32 + ".srt"
    prior = queue_query.save_queue_undo_snapshot({}, {}, "prior")
    version = _bot.queue_version
    monkeypatch.setattr(queue_utils.QueueSnapshot, "discard_removed_subtitles",
                        AsyncMock(side_effect=asyncio.CancelledError()))
    monkeypatch.setattr(transcode, "save2db_queue_and_batches", AsyncMock(return_value=True))
    monkeypatch.setattr(manage, "save2db_queue_and_batches", AsyncMock(return_value=True))
    with pytest.raises(asyncio.CancelledError):
        if operation == "cancel_job":
            await job_control._finish_cancel(NS(queue_id=QID, keep_job_map=False), False)
        else:
            await manage._execute_clean_queue()
    assert QID not in _bot.queue
    assert "abc" not in queue._active_queue_uids
    assert _bot.queue_version > version
    if operation == "clean_queue":
        assert queue_query.peek_queue_undo_snapshot() is None
        dl_helpers.cancel_prefetch.assert_any_call(target_qid=QID)
    else:
        assert queue_query.peek_queue_undo_snapshot() is prior


async def test_committed_snapshot_does_not_report_failure_if_optional_cleanup_cannot_start(monkeypatch, jobs):
    _bot.queue_meta[QID]["web_subtitle"] = "temp/web_subs/" + "a" * 32 + ".srt"
    before = queue_utils.QueueSnapshot(deleting=True)
    _bot.queue.pop(QID)
    _bot.queue_meta.pop(QID)
    monkeypatch.setattr(queue_utils.asyncio, "to_thread", AsyncMock(side_effect=RuntimeError("executor stopping")))
    assert await before.persist(AsyncMock(return_value=True))
    assert QID not in _bot.queue


@pytest.mark.parametrize("section", [{}, {"queue": None}, {"queue": []}])
@pytest.mark.parametrize("normalized", [True, False])
async def test_replace_requires_reviewed_queue(monkeypatch, jobs, section, normalized):
    raw = {"version": 1, "settings": {}, **section}
    payload = backup_utils.validate_backup_payload(raw)[2] if normalized else raw
    save = AsyncMock(return_value=True)
    for name in ("save2db", "save2db_queue_and_batches"):
        monkeypatch.setattr(db_utils, name, save)
    before = _bot.queue.copy()
    with pytest.raises(ValueError, match="confirm" if section.get("queue") == [] else "merge"):
        await backup_utils.restore_backup_payload(payload, mode="replace")
    save.assert_not_called()
    assert _bot.queue == before
    await backup_utils.restore_backup_payload(payload, mode="merge", persist_db=False)
    assert _bot.queue == before


async def test_restore_dedup_web_ids_and_telegram_legacy(jobs):
    uid = "same-file"
    source = ["One.mkv", [123, None], ["", "", ["tg", "None"], None, [False, None]]]
    rows = [{"queue_id": [1, qid], "queue_id_is_tuple": True, "entry": source,
             "meta": {"file_unique_id": uid, **force}} for qid, force in [
                 (123, {}), ("web_normal_123", {}), ("123_0abc", {}), ("123_1abc", {"force_dup": False}),
             ]]
    result = await backup_utils.restore_backup_payload({"version": 1, "queue": rows}, persist_db=False)
    assert result["queue_added"] == 2
    assert (1, "123_0abc") in _bot.queue
    assert (1, "web_normal_123") not in _bot.queue and (1, "123_1abc") not in _bot.queue


def test_preclear_skips_newer_invalid_schema(tmp_path):
    import json
    import os

    older = tmp_path / "pre_clear_older.json"
    newer = tmp_path / "pre_clear_newer.json"
    older.write_text(json.dumps({"version": 1, "queue": []}))
    newer.write_text(json.dumps({"version": 1, "settings": {}}))
    os.utime(older, (1, 1))
    os.utime(newer, (2, 2))
    assert backup_utils.get_latest_pre_clear_backup(str(tmp_path))[0] == str(older)


@pytest.mark.parametrize("size", [500, 1000, 2000])
def test_bulk_restore_priority_matches_reference(size, monkeypatch):
    import random
    import time
    from bot.workers.handlers import queue, queue_enqueue

    rng = random.Random(87)
    original = {i: [i] for i in range(37)}
    incoming = {i: [i] for i in range(37, size + 37)}
    meta = {i: {"priority": rng.choice([0, 1, 2, 3])} for i in original | incoming}
    monkeypatch.setattr(queue.einfo, "queue_id", 3)
    monkeypatch.setattr(queue, "_get_in_flight_upload_qids", lambda: {11, 59})
    expected = original.copy()
    for qid, entry in incoming.items():
        queue._insert_queue_item_with_priority(expected, qid, entry, meta[qid]["priority"], meta)
    count = 0
    get_priority = queue._get_item_priority

    def measured(meta_map, qid):
        nonlocal count
        count += 1
        return get_priority(meta_map, qid)

    monkeypatch.setattr(queue, "_get_item_priority", measured)
    started = time.perf_counter()
    queue_enqueue.insert_restore_rows(original, incoming.items(), meta)
    print(f"{size} rows in {(time.perf_counter() - started) * 1000:.2f} ms with {count} priority reads")
    assert list(original.items()) == list(expected.items())
    assert count < 2 * size
