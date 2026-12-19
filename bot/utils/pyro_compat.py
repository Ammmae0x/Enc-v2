"""Legacy handler vocabulary backed by the single wzgram client."""

import asyncio
import os
from types import SimpleNamespace

from wzgram import errors as rpc
from wzgram import raw

# Resolve the current Telegram layer once. Legacy copy descriptors can be
# converted independently without changing wzgram's lazy raw-type registry.
types = SimpleNamespace(
    **{
        name: getattr(raw.types, name)
        for name in (
            "KeyboardInlineButton",
            "InlineButtonTypeCopy",
            "KeyboardButtonCopy",
        )
        if hasattr(raw.types, name)
    }
)


class FloodWaitError(Exception):
    """Compatibility for legacy callbacks that read seconds."""

    def __init__(self, request=None, capture=1):
        self.seconds = capture
        super().__init__(f"Flood wait of {capture} seconds")


errors = SimpleNamespace(
    FloodWaitError=FloodWaitError,
    rpcerrorlist=SimpleNamespace(
        MessageNotModifiedError=rpc.MessageNotModified,
        MessageDeleteForbiddenError=rpc.MessageDeleteForbidden,
    ),
)


class Button:
    """Use the installed Telegram layer's raw button types as UI descriptors."""

    @staticmethod
    def _get_style(style=None, icon=None):
        if not style and icon is None:
            return None
        if style and not isinstance(style, str):
            return style
        return raw.types.KeyboardButtonStyle(
            bg_primary=style == "primary",
            bg_success=style == "success",
            bg_danger=style == "danger",
            icon=icon,
        )

    @classmethod
    def _make(cls, text, payload, style=None, icon=None):
        return raw.types.KeyboardInlineButton(
            text=str(text), type=payload, style=cls._get_style(style, icon)
        )

    @classmethod
    def inline(cls, text, data=None, **kwargs):
        value = text if data is None else data
        if not isinstance(value, bytes):
            value = str(value).encode()
        return cls._make(text, raw.types.InlineButtonTypeCallback(data=value), **kwargs)

    @classmethod
    def url(cls, text, url, **kwargs):
        return cls._make(text, raw.types.InlineButtonTypeUrl(url=url), **kwargs)

    @classmethod
    def switch_inline(cls, text, query="", same_peer=False, **kwargs):
        return cls._make(
            text,
            raw.types.InlineButtonTypeSwitchInline(query=query, same_peer=same_peer),
            **kwargs,
        )


def _id(value):
    return getattr(value, "id", value)


def _options(kwargs):
    from bot.utils.msg_utils import convert_buttons_to_pyrogram
    from bot.utils.tg_gate import normalize_parse_mode

    if "buttons" in kwargs:
        kwargs["reply_markup"] = convert_buttons_to_pyrogram(kwargs.pop("buttons"))
    if "parse_mode" in kwargs:
        kwargs["parse_mode"] = normalize_parse_mode(
            kwargs["parse_mode"], is_pyrogram=True
        )
    if "link_preview" in kwargs:
        kwargs["disable_web_page_preview"] = not kwargs.pop("link_preview")
    if "disable_preview" in kwargs:
        kwargs["disable_web_page_preview"] = bool(kwargs.pop("disable_preview"))
    if "silent" in kwargs:
        kwargs["disable_notification"] = kwargs.pop("silent")
    if "reply_to" in kwargs:
        kwargs["reply_to_message_id"] = _id(kwargs.pop("reply_to"))
    if "progress_callback" in kwargs:
        kwargs["progress"] = kwargs.pop("progress_callback")
    kwargs.pop("quote", None)
    return kwargs


class PyroTeleCompatClient:
    def __init__(self, client):
        self.pyro = client

    @property
    def loop(self):
        return getattr(self.pyro, "loop", None) or asyncio.get_running_loop()

    def is_connected(self):
        state = self.pyro.is_connected
        return bool(state() if callable(state) else state)

    async def disconnect(self):
        """Only the lifecycle manager owns client shutdown."""

    def wrap(self, message):
        if isinstance(message, (list, tuple)):
            return [self.wrap(m) for m in message]
        if message is None or isinstance(message, (bool, PyroEventAdapter)):
            return message
        if getattr(message, "empty", False) is True:
            return None
        return PyroEventAdapter(message, self)

    async def send_message(self, entity, message=None, **kwargs):
        file = kwargs.pop("file", None)
        if file is not None:
            return await self.send_file(
                entity, file, caption=kwargs.pop("caption", message or ""), **kwargs
            )
        text = kwargs.pop("text", message)
        return self.wrap(
            await self.pyro.send_message(_id(entity), text, **_options(kwargs))
        )

    async def edit_message(self, entity, message=None, text=None, **kwargs):
        if isinstance(entity, PyroEventAdapter):
            entity, message, text = (
                entity.chat_id,
                entity.id,
                text if text is not None else message,
            )
        options = _options(kwargs)
        if text is None:
            return self.wrap(
                await self.pyro.edit_message_reply_markup(
                    _id(entity), _id(message), **options
                )
            )
        return self.wrap(
            await self.pyro.edit_message_text(
                _id(entity), _id(message), text, **options
            )
        )

    async def get_messages(self, entity, ids=None, **kwargs):
        ids = kwargs.pop("message_ids", ids)
        return self.wrap(await self.pyro.get_messages(_id(entity), ids, **kwargs))

    async def send_file(self, entity, file, caption="", force_document=False, **kwargs):
        if isinstance(file, (tuple, list)):
            return [
                await self.send_file(entity, f, caption, force_document, **kwargs)
                for f in file
            ]
        options = _options(kwargs)
        options.pop("disable_web_page_preview", None)
        if isinstance(file, os.PathLike):
            file = os.fspath(file)
        name = str(getattr(file, "name", file)).partition("?")[0].lower()
        if not force_document and name.endswith((".png", ".jpg", ".jpeg", ".webp")):
            fn = self.pyro.send_photo
        elif not force_document and name.endswith((".mp4", ".mov", ".m4v")):
            fn = self.pyro.send_video
        else:
            fn = self.pyro.send_document
            options["force_document"] = force_document
        return self.wrap(await fn(_id(entity), file, caption=caption or "", **options))

    async def download_media(self, message, file=None, **kwargs):
        target = message.native if isinstance(message, PyroEventAdapter) else message
        options = _options(kwargs)
        if file is bytes:
            options["in_memory"] = True
        elif file is not None:
            options["file_name"] = os.fspath(file)
        result = await self.pyro.download_media(target, **options)
        return (
            result.getvalue()
            if file is bytes and hasattr(result, "getvalue")
            else result
        )

    async def delete_messages(self, entity, message_ids, **kwargs):
        ids = (
            [_id(i) for i in message_ids]
            if isinstance(message_ids, (tuple, list))
            else _id(message_ids)
        )
        return await self.pyro.delete_messages(_id(entity), ids, **kwargs)

    async def get_me(self):
        return await self.pyro.get_me()

    async def get_entity(self, entity):
        key = _id(entity)
        if isinstance(key, int) and key > 0:
            return await self.pyro.get_users(key)
        return await self.pyro.get_chat(key)


class PyroEventAdapter:
    """An incoming or returned message with the handler-facing event interface."""

    def __init__(self, message, client=None):
        self.native = message
        self.client = (
            client
            if isinstance(client, PyroTeleCompatClient)
            else PyroTeleCompatClient(client or getattr(message, "_client", None))
        )
        self._client = self.client.pyro
        self.id = self.message_id = message.id
        self.chat = message.chat
        self.chat_id = self.chat.id
        self.sender = getattr(message, "from_user", None) or getattr(
            message, "sender_chat", None
        )
        self.sender_id = getattr(self.sender, "id", None)
        self.from_user = getattr(message, "from_user", None)
        self.text = self.raw_text = self.message = str(
            getattr(message, "text", None) or getattr(message, "caption", None) or ""
        )
        chat_type = getattr(self.chat, "type", "")
        kind = str(getattr(chat_type, "value", chat_type)).lower()
        self.is_private = kind in ("private", "bot")
        self.is_group = kind in ("group", "supergroup", "forum", "community")
        self.is_channel = kind in ("channel", "supergroup", "forum", "community")
        reply = getattr(message, "reply_to_message", None)
        self.reply_to_msg_id = getattr(message, "reply_to_message_id", None) or getattr(
            reply, "id", None
        )
        self.is_reply = bool(self.reply_to_msg_id)
        topic = getattr(message, "message_thread_id", None) or getattr(
            message, "reply_to_top_message_id", None
        )
        self.message_thread_id = topic
        self.business_connection_id = getattr(message, "business_connection_id", None)
        self.direct_messages_topic_id = getattr(
            message, "direct_messages_topic_id", None
        )
        self.reply_to = (
            SimpleNamespace(
                forum_topic=bool(topic),
                reply_to_top_id=topic,
                reply_to_msg_id=self.reply_to_msg_id,
            )
            if topic or self.is_reply
            else None
        )
        self.photo = getattr(message, "photo", None)
        self.video = getattr(message, "video", None)
        self.document = getattr(message, "document", None) or self.video
        media = (
            self.document
            or self.photo
            or getattr(message, "audio", None)
            or getattr(message, "animation", None)
        )
        self.media = message if media else None
        self.file = None
        if media:
            name = getattr(media, "file_name", None)
            self.file = SimpleNamespace(
                name=name,
                size=getattr(media, "file_size", None),
                mime_type=getattr(media, "mime_type", None),
                ext=os.path.splitext(name or "")[1],
            )

    async def get_reply_message(self):
        reply = getattr(self.native, "reply_to_message", None)
        if reply:
            return self.client.wrap(reply)
        if self.is_reply:
            return await self.client.get_messages(
                self.chat_id, ids=self.reply_to_msg_id
            )
        return None

    async def reply(self, message=None, **kwargs):
        if (
            kwargs.pop("quote", True)
            and "reply_parameters" not in kwargs
            and "reply_to_message_id" not in kwargs
        ):
            kwargs.setdefault("reply_to", self.id)
        return await self.respond(message, **kwargs)

    async def respond(self, message=None, **kwargs):
        from bot.utils.msg_utils import _extract_pyro_context_kwargs

        _extract_pyro_context_kwargs(self, kwargs)
        return await self.client.send_message(self.chat_id, message, **kwargs)

    async def edit(self, text=None, **kwargs):
        return await self.client.edit_message(self.chat_id, self.id, text, **kwargs)

    async def delete(self, **kwargs):
        return await self.client.delete_messages(self.chat_id, self.id, **kwargs)

    async def download_media(self, file=None, **kwargs):
        return await self.client.download_media(self.native, file=file, **kwargs)

    async def get_sender(self):
        return self.sender

    async def get_chat(self):
        return self.chat

    async def pin(self, **kwargs):
        if self._client is None:
            return None
        return await self._client.pin_chat_message(self.chat_id, self.id, **kwargs)

    async def unpin(self, **kwargs):
        if self._client is None:
            return None
        return await self._client.unpin_chat_message(self.chat_id, self.id, **kwargs)
