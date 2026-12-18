"""In-memory shapes for exercising the remaining legacy compatibility boundary."""

from types import SimpleNamespace

from wzgram.parser.html import Parser


class PeerChannel:
    def __init__(self, channel_id):
        self.channel_id = channel_id


def get_peer_id(peer):
    return -1000000000000 - peer.channel_id


class UpdateBotCallbackQuery(SimpleNamespace):
    pass


class CallbackEvent:
    __module__ = "telethon.events.callbackquery"

    def __init__(self, update, peer, msg_id):
        self.id = update.query_id
        self.query = update
        self.sender_id = update.user_id
        self.chat_id = get_peer_id(peer)
        self.message_id = msg_id
        self.data = update.data
        self.is_private = False
        self.is_group = True
        self.is_channel = True

    def _set_client(self, client):
        self._client = self.client = client

    @property
    def sender(self):
        return self._sender

    async def get_sender(self):
        return self.sender

    async def edit(self, text, **kwargs):
        return await self.client.edit_message(
            self.chat_id, self.message_id, text, **kwargs
        )

    async def answer(self, message=None, **kwargs):
        return await self.client(SimpleNamespace(message=message, **kwargs))


events = SimpleNamespace(CallbackQuery=SimpleNamespace(Event=CallbackEvent))


def parse(text):
    parser = Parser(None)
    parser.feed(text)
    parser.close()
    return parser.text, parser.entities
