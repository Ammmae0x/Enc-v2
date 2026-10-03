"""
Pytest configuration and fixtures.
"""

import os
import pytest_asyncio
from aiohttp import web

# Ensure required environment variables for bot config exist during tests
os.environ.setdefault("BOT_TOKEN", "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
os.environ.setdefault("APP_ID", "123456")
os.environ.setdefault("API_HASH", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("OWNER", "123456789")
os.environ.setdefault("TELEGRAM_MIN_REQUEST_INTERVAL", "0.0")
os.environ.setdefault("TELEGRAM_REQUEST_JITTER", "0.0")
os.environ.setdefault("TELEGRAM_CONTROL_BURST_LIMIT", "1")
os.environ.setdefault("MAX_CONCURRENT_TRANSMISSIONS", "1")
os.environ.setdefault("TELEGRAM_DOWNLOAD_CONCURRENCY", "2")
os.environ.setdefault("TELEGRAM_UPLOAD_CONCURRENCY", "2")
os.environ.setdefault("TELEGRAM_GETFILE_CONCURRENCY", "1")
os.environ.setdefault("TELEGRAM_GETFILE_MIN_INTERVAL", "0.0")


@pytest_asyncio.fixture(autouse=True)
async def reset_tg_gate():
    """Ensure TelegramGate singleton state does not leak across tests."""
    from bot.utils.tg_gate import tg_gate
    tg_gate.reset()
    yield
    tg_gate.reset()


@pytest_asyncio.fixture
async def aiohttp_server():
    """
    Self-contained fixture to spin up a real local test aiohttp server.
    """
    runners = []

    async def _make_server(app: web.Application):
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        class TestServer:
            def make_url(self, path: str = "") -> str:
                return f"http://127.0.0.1:{port}{path}"

        runners.append(runner)
        return TestServer()

    yield _make_server

    for runner in runners:
        try:
            await runner.cleanup()
        except Exception:
            pass
