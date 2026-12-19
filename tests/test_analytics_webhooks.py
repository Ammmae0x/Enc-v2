import asyncio
import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from bot.config import _bot
from bot.utils import analytics_utils as analytics
from bot.utils import local_db_utils, public_http
from bot.utils import webhook_utils as hooks
from bot.utils.media_profile import _recommend_preset_for_inspection
from bot.utils.sqlite_state import State
from bot.web import api
from bot.web.ops import APIError

URL = "https://93.184.216.34/hidden-token"
ROW = {
    "name": "notify",
    "url": URL,
    "format": "json",
    "secret": "signing-key",
    "events": ["encode_completed"],
    "enabled": True,
}


def test_analytics_weighting_and_windows():
    now = 35 * 86400
    base = {
        "preset": "fast720",
        "codec": "hevc",
        "category": "anime",
        "input_bytes": 2_000_000_000,
        "output_bytes": 1_000_000_000,
        "media_seconds": 100,
        "encode_seconds": 50,
        "ssim": 0.96,
    }
    data = analytics.analytics(
        [
            dict(base, timestamp=now),
            dict(base, timestamp=now - 10 * 86400),
            dict(base, status="quarantined"),
            dict(base, success=False),
            {
                "preset": "broken",
                "input_bytes": float("inf"),
                "saved_pct": float("nan"),
                "ssim": float("inf"),
                "encode_seconds": "NaN",
            },
        ],
        now=now,
    )
    json.dumps(data, allow_nan=False)
    best = data["presets"][0]
    assert (
        best["jobs"] == 4
        and best["success_rate"] == 50
        and best["quarantine_rate"] == 25
    )
    assert best["avg_speed"] == 2 and best["avg_ssim"] == 0.96
    assert best["avg_saved_pct"] == 50 and best["saved_gb"] == 2
    assert data["categories"]["anime"]["best_preset"] == "fast720"
    assert data["categories"]["movie"]["best_preset"] is None
    assert data["trends"]["7d"]["jobs"] == 1 and data["trends"]["30d"]["jobs"] == 2
    assert len(data["trends"]["30d"]["daily"]) == 30


async def test_personalized_probe_and_api(monkeypatch):
    row = {"height": 720, "category": "anime", "preset": "fast720", "ssim": 0.99}
    monkeypatch.setattr(
        _bot, "encode_history", {"records": [row, row, dict(row, preset="removed")]}
    )
    result = _recommend_preset_for_inspection("anime", height=720, is_hdr=False)
    assert result["preset"] == "fast720" and "similar" in result["reason"]
    assert not analytics.recommend("anime", 1080, False, {"fast720"})
    assert not analytics.recommend("anime", 720, True, {"fast720"})
    assert not analytics.recommend("movie", 720, False, {"fast720"})
    assert (await api.snapshot("/api/analytics", {}))["presets"][0]["completed"] == 2


@pytest.fixture
async def store(tmp_path, monkeypatch):
    state = State(tmp_path / "test.sqlite3", {})
    monkeypatch.setattr(local_db_utils, "_state", state)
    monkeypatch.setattr(hooks, "_hooks", {})
    yield state
    await hooks.stop()
    state.close()


async def test_persistence_and_masking(store):
    await api.change("/api/webhooks/save", ROW)
    await hooks.load()
    assert store.read("webhooks")["notify"] == ROW
    listed = json.dumps(await api.snapshot("/api/webhooks", {}))
    assert "signing-key" not in listed and "hidden-token" not in listed
    await hooks.change("save", {"name": "notify", "enabled": False})
    assert store.read("webhooks")["notify"]["secret"] == ROW["secret"]
    await hooks.change("delete", {"name": "notify"})
    assert store.read("webhooks") == {}


@pytest.mark.parametrize(
    "url", ["http://localhost", "https://127.1", "file:///tmp/path", "http://[::1]"]
)
async def test_unsafe_hook_save_and_delivery(store, url):
    with pytest.raises(APIError):
        await hooks.change("save", dict(ROW, url=url))
    assert not await hooks.deliver(dict(ROW, url=url), {"event": "test"})
    assert not hooks.snapshot()["items"]


async def test_webhook_redirect_guard(monkeypatch):
    response = SimpleNamespace(
        status=307, headers={"Location": "http://169.254.169.254/"}
    )
    response.release = lambda: None

    @asynccontextmanager
    async def redirect(self, method, url, **kwargs):
        assert url == URL and kwargs["allow_redirects"] is False
        yield response

    monkeypatch.setattr(aiohttp.ClientSession, "request", redirect)
    with pytest.raises(APIError):
        async with public_http.request("POST", URL):
            pytest.fail("unsafe redirect followed")


@pytest.mark.parametrize("fmt", ["json", "discord", "slack"])
def test_payload_signature_and_format(fmt):
    event = {"name": "episode 1", "event": "encode_completed"}
    body, headers = hooks.payload(dict(ROW, format=fmt), event)
    data = json.loads(body)
    if fmt == "json":
        assert event == data
        signature = hmac.new(b"signing-key", body, hashlib.sha256).hexdigest()
        assert headers["X-Enc-Signature"] == "sha256=" + signature
    else:
        assert "X-Enc-Signature" not in headers
        assert "episode 1" in data["text" if fmt == "slack" else "content"]


async def test_retries_isolation_and_backpressure(monkeypatch, store):
    attempts = []

    @asynccontextmanager
    async def fail(*args, **kwargs):
        attempts.append(args)
        yield SimpleNamespace(status=503)

    monkeypatch.setattr(public_http, "request", fail)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert not await hooks.deliver(ROW, {"event": "test"})
    assert len(attempts) == 3
    await hooks.change("save", ROW)
    wait = asyncio.Event()

    async def stalled(*args):
        await wait.wait()
        raise RuntimeError("unavailable")

    monkeypatch.setattr(hooks, "deliver", stalled)
    hooks.emit("quarantined")
    assert hooks._pending.empty()
    for _ in range(150):
        hooks.emit("encode_completed", name="job")
    assert hooks._pending.qsize() == 128 and len(hooks._workers) <= 4
    wait.set()
    await asyncio.wait_for(hooks._pending.join(), 2)


@pytest.mark.parametrize("result", [False, OSError(), asyncio.CancelledError()])
async def test_store_rollback(monkeypatch, store, result):
    def persist(**kwargs):
        if result:
            raise result
        return False

    monkeypatch.setattr(local_db_utils, "_commit", persist)
    with pytest.raises((APIError, OSError, asyncio.CancelledError)):
        await hooks.change("save", ROW)
    assert not hooks.snapshot()["items"]


async def test_webhook_command_is_owner_only_and_redacts_endpoints(store, monkeypatch):
    from bot.utils import msg_utils

    event = SimpleNamespace(sender_id=42, reply=AsyncMock())
    monkeypatch.setattr(msg_utils, "user_is_owner", lambda uid: uid == 1)
    args = f"save notify json {URL} disk_guard"
    await hooks.webhook_cmd(event, args)
    assert not hooks.snapshot()["items"]
    event.sender_id = 1
    await hooks.webhook_cmd(event, args)
    await hooks.webhook_cmd(event, "disable notify")
    await hooks.webhook_cmd(event, "list")
    message = event.reply.await_args.args[0]
    assert (
        "disk_guard" in message and "off" in message and "hidden-token" not in message
    )
    assert not store.read("webhooks")["notify"]["enabled"]


async def test_stats_alias_selects_requested_window(monkeypatch):
    from bot.workers.handlers import media_tools

    event = SimpleNamespace(sender_id=1, text="/stats 7d")
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda uid: True)
    monkeypatch.setattr(
        media_tools, "format_history_stats_report", lambda window: (window, [])
    )
    reply = AsyncMock()
    monkeypatch.setattr(media_tools, "reply_message", reply)
    await media_tools.history_cmd(event, "7d", None)
    assert reply.await_args.args == (event, "7d")


async def test_terminal_failure_dispatches_on_event_loop(monkeypatch, store):
    import threading

    from bot.utils import quarantine_utils
    from bot.workers.auto import transcode

    loop_thread = threading.get_ident()
    writes = []
    delivered = []

    def persist():
        writes.append(threading.get_ident())

    async def deliver(hook, event):
        assert threading.get_ident() == loop_thread
        delivered.append(event["event"])
        return True

    monkeypatch.setattr(transcode, "persist_failed_jobs", persist)
    monkeypatch.setattr(quarantine_utils, "record", lambda item: True)
    monkeypatch.setattr(hooks, "deliver", deliver)
    await hooks.change("save", dict(ROW, events=["encode_failed", "quarantined"]))
    await transcode.record_failure(
        (1, 91), "Show", "unsupported codec", err_type="ENCODE"
    )
    await asyncio.wait_for(hooks._pending.join(), 2)
    assert writes and writes[0] != loop_thread
    assert delivered == ["encode_failed", "quarantined"]
