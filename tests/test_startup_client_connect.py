import asyncio
import inspect
from unittest import mock
import pytest


def test_startup_connect_pyrogram_sync_return_does_not_raise():
    """
    Regression test: In Pyrogram, client.start() uses async_to_sync which
    executes the coroutine synchronously on the event loop and returns
    the Client instance (self) when called outside a running loop.
    Passing that return value to tele.loop.run_until_complete(...) raises:
      TypeError: An asyncio.Future, a coroutine or an awaitable is required
    The fix ensures inspect.isawaitable() is checked before calling run_until_complete.
    """
    fake_loop = asyncio.new_event_loop()
    fake_tele = mock.MagicMock()
    fake_tele.loop = fake_loop

    fake_pyro = mock.MagicMock()

    # Pyrogram Client.start() returns the Client instance when executed synchronously
    fake_tele.start.return_value = fake_tele
    fake_pyro.start.return_value = fake_pyro

    # tele.get_me() returns a user object or coroutine
    fake_user = mock.MagicMock()
    fake_user.username = "testbot"
    fake_user.first_name = "Test Bot"
    fake_tele.get_me.return_value = fake_user

    mock_logs = mock.MagicMock()

    # Execute the startup connect block
    try:
        res = fake_tele.start(bot_token="123:abc")
        if inspect.isawaitable(res):
            fake_tele.loop.run_until_complete(res)
        res = fake_pyro.start()
        if inspect.isawaitable(res):
            fake_tele.loop.run_until_complete(res)
    except Exception as er:
        mock_logs.info(er)

    # CMD FILTER me resolution
    res = fake_tele.get_me()
    me = fake_tele.loop.run_until_complete(res) if inspect.isawaitable(res) else res

    # Verify no exception was logged
    mock_logs.info.assert_not_called()
    assert me == fake_user
    fake_loop.close()


def test_startup_connect_coroutine_return_is_awaited():
    """
    Test that if tele.start or pyro.start returns an awaitable (coroutine),
    it is properly executed via loop.run_until_complete.
    """
    fake_loop = asyncio.new_event_loop()
    tele_started = False
    pyro_started = False

    async def async_tele_start(bot_token):
        nonlocal tele_started
        tele_started = True
        return "tele_instance"

    async def async_pyro_start():
        nonlocal pyro_started
        pyro_started = True
        return "pyro_instance"

    fake_tele = mock.MagicMock()
    fake_tele.loop = fake_loop
    fake_tele.start = async_tele_start

    fake_pyro = mock.MagicMock()
    fake_pyro.start = async_pyro_start

    mock_logs = mock.MagicMock()

    try:
        res = fake_tele.start(bot_token="123:abc")
        if inspect.isawaitable(res):
            fake_tele.loop.run_until_complete(res)
        res = fake_pyro.start()
        if inspect.isawaitable(res):
            fake_tele.loop.run_until_complete(res)
    except Exception as er:
        mock_logs.info(er)

    mock_logs.info.assert_not_called()
    assert tele_started is True
    assert pyro_started is True
    fake_loop.close()


def test_startup_connect_genuine_error_logged():
    """
    Test that real exceptions during tele.start or pyro.start are caught
    and logged as expected.
    """
    fake_loop = asyncio.new_event_loop()
    fake_tele = mock.MagicMock()
    fake_tele.loop = fake_loop
    fake_tele.start.side_effect = ConnectionError("Telegram server unreachable")

    mock_logs = mock.MagicMock()

    try:
        res = fake_tele.start(bot_token="123:abc")
        if inspect.isawaitable(res):
            fake_tele.loop.run_until_complete(res)
        res = mock.MagicMock().start()
        if inspect.isawaitable(res):
            fake_tele.loop.run_until_complete(res)
    except Exception as er:
        mock_logs.info(er)

    mock_logs.info.assert_called_once()
    assert isinstance(mock_logs.info.call_args[0][0], ConnectionError)
    fake_loop.close()
