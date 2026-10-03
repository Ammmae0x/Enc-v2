import asyncio
import inspect
import sys
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import wzgram
import pyrogram
from pyrogram import Client
from pyrogram import errors as pyro_errors
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto


def test_wzgram_engine_identity():
    """Verify wzgram is installed and acts as drop-in replacement for pyrogram."""
    assert wzgram is not None
    assert pyrogram is not None
    # Verify module aliasing
    assert sys.modules["pyrogram"] is sys.modules["wzgram"]
    assert wzgram.Client is pyrogram.Client


def test_warpcrypto_backend_available():
    """Verify high-performance Rust cryptographic backend warpcrypto is active."""
    import warpcrypto
    assert hasattr(warpcrypto, "ige256_encrypt")
    assert hasattr(warpcrypto, "ige256_decrypt")
    assert hasattr(warpcrypto, "ctr256_encrypt")


def test_wzgram_client_parameters():
    """Verify wzgram Client supports concurrency and performance parameters."""
    sig = inspect.signature(Client.__init__)
    params = sig.parameters
    assert "max_concurrent_transmissions" in params
    assert "workers" in params
    assert "sleep_threshold" in params

    # Create dummy client instance without connecting
    client = Client(
        "test_wzgram_session",
        api_id=12345,
        api_hash="abcdef0123456789abcdef0123456789",
        bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        workers=4,
        max_concurrent_transmissions=8,
        in_memory=True,
    )
    assert client.workers == 4
    assert client.max_concurrent_transmissions == 8
    assert client.save_file_semaphore._value == 8
    assert client.get_file_semaphore._value == 8


def test_wzgram_exceptions_compatibility():
    """Verify Telegram error types preserve attributes expected by Enc-v2."""
    fw = pyro_errors.FloodWait(value=42)
    assert fw.value == 42
    assert isinstance(fw, pyro_errors.RPCError)

    br = pyro_errors.BadRequest("MESSAGE_NOT_MODIFIED")
    assert "MESSAGE_NOT_MODIFIED" in str(br)

    assert hasattr(pyro_errors, "MessageNotModified")


def test_wzgram_types_compatibility():
    """Verify Telegram types used by Enc-v2 maintain expected schema."""
    btn = InlineKeyboardButton("Test", callback_data="cb_test")
    markup = InlineKeyboardMarkup([[btn]])
    assert markup.inline_keyboard[0][0].text == "Test"
    assert markup.inline_keyboard[0][0].callback_data == "cb_test"

    photo = InputMediaPhoto(media="test.jpg", caption="caption")
    assert photo.media == "test.jpg"
    assert photo.caption == "caption"


def test_wzgram_stop_transmission_exception():
    """Verify stop_transmission raises pyrogram.StopTransmission."""
    client = Client("test_dummy", in_memory=True)
    with pytest.raises(pyrogram.StopTransmission):
        client.stop_transmission()


@pytest.mark.asyncio
async def test_wzgram_progress_callback_cancellation():
    """Verify Downloader.progress_for_pyrogram calls client.stop_transmission on cancellation."""
    from bot.workers.downloaders.download import Downloader
    downloader = Downloader(sender=123, _id="test_dl:1")
    downloader.is_cancelled = True

    mock_app = MagicMock()
    mock_msg = MagicMock()

    await downloader.progress_for_pyrogram(
        current=100,
        total=1000,
        app=mock_app,
        ud_type="test",
        message=mock_msg,
        start=0.0,
    )

    mock_app.stop_transmission.assert_called_once()
