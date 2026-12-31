"""Exercise the actual single-client startup and command wiring offline."""

import asyncio
import io
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from wzgram.enums import ChatType, ParseMode
from wzgram.handlers import MessageHandler
from wzgram.types import Chat, Message, User

from bot import __main__ as main
from bot import pyro, tele
from bot.utils.bot_commands import COMMAND_SPECS
from bot.utils.pyro_compat import Button, PyroEventAdapter, PyroTeleCompatClient


@pytest.mark.parametrize("factory", [Mock, AsyncMock])
async def test_single_start(factory, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    me = SimpleNamespace(username="EncTestBot")
    client = SimpleNamespace(
        start=factory(return_value=True), get_me=factory(return_value=me)
    )
    assert await main.connect(client) is me
    client.start.assert_called_once_with()
    client.get_me.assert_called_once_with()
    assert tele.pyro is pyro
    assert "telethon" not in sys.modules
    assert not list(tmp_path.glob("tele.session*"))


async def test_start_failure():
    client = Mock(start=AsyncMock(side_effect=ConnectionError("offline")))
    with pytest.raises(ConnectionError):
        await main.connect(client)
    client.get_me.assert_not_called()


def message(text="/start", mid=42):
    return Message(
        id=mid,
        text=text,
        chat=Chat(id=-100123, type=ChatType.SUPERGROUP),
        from_user=User(id=123456789, first_name="Owner", is_bot=False),
        outgoing=False,
    )


async def test_compat_parity():
    native = message(None)
    native.caption = "caption"
    native.document = SimpleNamespace(
        file_name="clip.mkv", file_size=777, mime_type="video/x-matroska"
    )
    native.reply_to_message_id = 41
    native.message_thread_id = 23
    client = Mock(is_connected=True, loop=asyncio.get_running_loop())
    for name in (
        "send_message",
        "edit_message_text",
        "send_document",
        "send_photo",
        "send_video",
        "get_messages",
        "edit_message_reply_markup",
    ):
        setattr(client, name, AsyncMock(return_value=message(mid=41)))
    client.delete_messages = AsyncMock(return_value=1)
    client.download_media = AsyncMock(return_value=io.BytesIO(b"abc"))
    client.get_me = AsyncMock(return_value=native.from_user)
    client.get_users = AsyncMock(return_value=native.from_user)
    client.get_chat = AsyncMock(return_value=native.chat)
    shim = PyroTeleCompatClient(client)
    event = PyroEventAdapter(native, shim)
    assert event.text == event.raw_text == event.message == "caption"
    assert event.sender_id == 123456789 and event.chat_id == -100123
    assert event.is_group and not event.is_private and event.is_reply
    assert (
        event.file.name == "clip.mkv"
        and event.file.size == 777
        and event.file.ext == ".mkv"
    )
    assert event.reply_to.reply_to_top_id == 23
    assert (await event.get_reply_message()).id == 41
    client.get_messages.assert_awaited_once_with(-100123, 41)
    assert (
        await event.get_sender() is native.from_user
        and await event.get_chat() is native.chat
    )
    reply = await event.reply(
        "x",
        buttons=[[Button.inline("Try", b"try")]],
        parse_mode="html",
        link_preview=False,
    )
    assert isinstance(reply, PyroEventAdapter)
    kw = client.send_message.await_args.kwargs
    assert kw["reply_to_message_id"] == 42 and kw["disable_web_page_preview"]
    assert kw["parse_mode"] == ParseMode.HTML
    assert kw["reply_markup"].inline_keyboard[0][0].callback_data in ("try", b"try")
    await event.respond("plain")
    assert "reply_to_message_id" not in client.send_message.await_args.kwargs
    await reply.edit("new", buttons=[])
    client.edit_message_text.assert_awaited_once_with(
        -100123, 41, "new", reply_markup=None
    )
    await reply.delete()
    client.delete_messages.assert_awaited_once_with(-100123, 41)
    assert await event.download_media(file=bytes) == b"abc"
    client.download_media.assert_awaited_once_with(native, in_memory=True)
    await event.reply(file="file.log", force_document=True)
    client.send_document.assert_awaited_once()
    await shim.send_file(12, "thumb.jpg")
    client.send_photo.assert_awaited_once()
    await shim.send_file(12, "video.mp4")
    client.send_video.assert_awaited_once()
    assert await shim.get_me() is native.from_user
    assert await shim.get_entity(123) is native.from_user
    assert await shim.get_entity(-123) is native.chat
    assert shim.is_connected() and shim.loop is asyncio.get_running_loop()
    await shim.disconnect()
    client.stop.assert_not_called()


class OfflineClient:
    def __init__(self):
        self.me = SimpleNamespace(username="EncTestBot")
        self.handlers = {}

    def on_message(self, filters, group=0):
        def register(fn):
            self.handlers.setdefault(group, []).append(MessageHandler(fn, filters))
            return fn

        return register


async def test_all_commands_and_media(monkeypatch):
    client = OfflineClient()
    dispatch = AsyncMock()
    update = AsyncMock()
    tasks = []

    def track(coro, name):
        tasks.append(asyncio.create_task(coro, name=name))

    monkeypatch.setattr(main, "track_background_task", track)
    monkeypatch.setattr(main, "event_handler", dispatch)
    monkeypatch.setattr(main, "update2", update)
    monkeypatch.setattr(main, "enqueue_pencode_message", Mock())
    monkeypatch.setattr(main, "me", None)
    monkeypatch.setattr(main, "cmd_suffix", "_test")
    main.register_handlers(client, client.me)
    assert len(client.handlers[0]) == len(COMMAND_SPECS)
    assert len(COMMAND_SPECS) >= 91

    async def matching(m, group=0):
        return [h for h in client.handlers[group] if await h.check(client, m)]

    matched = set()
    for spec in COMMAND_SPECS:
        m = message(f"/{spec.command}_test@EncTestBot arg")
        handlers = await matching(m)
        assert len(handlers) == 1, spec.command
        for alias in spec.aliases:
            assert await matching(message(f"/{alias}_test")) == handlers
        matched.add(handlers[0])
        await handlers[0].callback(client, m)
    await asyncio.gather(*tasks)
    assert len(matched) == len(COMMAND_SPECS) and dispatch.await_count == len(COMMAND_SPECS) - 1 and update.await_count == 1
    assert any(task.get_name().startswith("pyro_restart") for task in tasks)
    for value in (
        "/ping",
        "/ping_test_other",
        "/ping_test@AnotherBot",
        "prefix /ping_test",
        "!ping_test",
    ):
        assert not await matching(message(value))
    assert len(await matching(message("!dl_test arg"))) == 1
    photo = message(None)
    photo.photo = object()
    (thumb,) = await matching(photo, 1)
    await thumb.callback(client, photo)
    assert dispatch.await_args.args[1] == main.save_thumb
    video = message(None)
    video.video = object()
    (listener,) = await matching(video, 2)
    await listener.callback(client, video)
    main.enqueue_pencode_message.assert_called_once_with(video)


async def test_restart_teardown_order(monkeypatch):
    from bot import web
    from bot.startup import after
    from bot.utils import db_utils, http_pool, os_utils
    from bot.workers.auto.pipeline import upload_pipeline
    from bot.workers.handlers import settings

    calls = []

    async def stop_dashboard():
        calls.append("web")

    async def stop_client():
        calls.append("pyro")

    monkeypatch.setattr(after, "_terminating", False)
    monkeypatch.setattr(after, "_find_queue_worker_tasks", list)
    monkeypatch.setattr(after, "pyro", SimpleNamespace(stop=stop_client))
    monkeypatch.setattr(after, "tele", SimpleNamespace(disconnect=AsyncMock()))
    monkeypatch.setattr(after, "kill_all_active_encoders", AsyncMock())
    monkeypatch.setattr(after, "cancel_background_tasks", AsyncMock())
    monkeypatch.setattr(web, "stop_dashboard", stop_dashboard)
    monkeypatch.setattr(upload_pipeline, "begin_shutdown", Mock())
    monkeypatch.setattr(upload_pipeline, "shutdown", AsyncMock())
    monkeypatch.setattr(settings, "save_settings_store", Mock())
    monkeypatch.setattr(db_utils, "save2db", AsyncMock())
    monkeypatch.setattr(http_pool, "close_http_session", AsyncMock())
    monkeypatch.setattr(os_utils, "clean_inactive_workspace_dirs", Mock())
    monkeypatch.setattr(os_utils, "_exec_bot_process", lambda *args: calls.append(args))
    await os_utils.re_x("restart", "12:42")
    await after.on_termination(exit_process=False)
    assert calls == ["web", "pyro", ("restart", "12:42")]
    after.tele.disconnect.assert_not_awaited()


async def test_native_failure_notice(monkeypatch):
    from wzgram.parser import Parser

    from bot.workers.handlers import e_callbacks

    sent = message()
    sent.edit_reply_markup = AsyncMock()

    async def execute(fn, *args, **kwargs):
        if fn == pyro.send_message:
            parsed = await Parser(None).parse(args[1], kwargs["parse_mode"])
            assert "a < b" in parsed["message"]
            return sent
        return await fn(*args, **kwargs)

    monkeypatch.setattr(e_callbacks.tg_gate, "execute", execute)
    await e_callbacks.retry_notice({"name": "a < b", "reason": "OOM"})
    buttons = sent.edit_reply_markup.await_args.args[0].inline_keyboard
    assert len(buttons) == 2
    assert buttons[0][0].text == "Retry +2 CRF"
    assert buttons[1][0].text == "Retry hevc720_railway"
