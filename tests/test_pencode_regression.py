from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot
from bot.workers.handlers.queue import pencode


@pytest.mark.asyncio
async def test_pencode_empty_queue_no_unbound_local_error():
    """
    Verify that pencode with an empty queue and unpaused bot does not
    raise UnboundLocalError for variable xxx.
    """
    _bot.queue.clear()
    _bot.paused.clear()

    message = MagicMock()
    message.chat.id = 12345
    message.from_user.id = 12345
    message.id = 1001
    message.document = None
    message.video = MagicMock()
    message.reply = AsyncMock()

    with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True),          patch("bot.workers.handlers.queue.get_var", return_value=True),          patch("bot.workers.handlers.queue.get_filename", return_value="test_video.mp4"),          patch("bot.workers.handlers.queue.save2db", new_callable=AsyncMock),          patch("bot.workers.handlers.queue.add_multi", new_callable=AsyncMock):

        # Should complete smoothly without UnboundLocalError
        await pencode(message)

    # Job must be in queue
    assert (12345, 1001) in _bot.queue
    assert _bot.queue[(12345, 1001)][0] == "test_video.mp4"
    _bot.queue.clear()


@pytest.mark.asyncio
async def test_pencode_duplicate_file_empty_queue_handled_cleanly():
    """
    Verify that when duplicate file is detected while xxx is None, it uses
    message.reply() without raising UnboundLocalError.
    """
    _bot.queue.clear()
    _bot.paused.clear()

    # Pre-populate queue with existing item
    _bot.queue[(12345, 999)] = [
        "duplicate_video.mp4",
        (12345, None),
        (None, None, ("tg", "None"), None, (True, None)),
    ]

    message = MagicMock()
    message.chat.id = 12345
    message.from_user.id = 12345
    message.id = 1002
    message.document = None
    message.video = MagicMock()
    reply_msg = MagicMock()
    reply_msg.edit = AsyncMock()
    message.reply = AsyncMock(return_value=reply_msg)

    with patch("bot.workers.handlers.queue.user_is_allowed", return_value=True),          patch("bot.workers.handlers.queue.get_var", return_value=True),          patch("bot.workers.handlers.queue.get_filename", return_value="duplicate_video.mp4"):

        await pencode(message)

    # Since get_queue() was not empty, xxx was sent and edited
    reply_msg.edit.assert_called_once()
    assert "ALREADY BEEN ADDED TO QUEUE" in reply_msg.edit.call_args[0][0]
    _bot.queue.clear()
