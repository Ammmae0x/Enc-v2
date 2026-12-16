"""Regression tests for wzgram media session idle reaper & KeepAlive guards."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

import pytest

from bot.utils.tg_gate import TelegramMediaGate


def test_wzgram_media_session_idle_timeout_default_without_clobbering_override():
    """bot/__init__.py must set WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT=3600 before pyrogram loads without clobbering overrides."""
    # Check ordering directly in bot/__init__.py source
    with open("bot/__init__.py", "r", encoding="utf-8") as fh:
        init_src = fh.read()
    pos_setdefault = init_src.find('os.environ.setdefault("WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT", "3600")')
    pos_wzgram = init_src.find("from wzgram import")
    pos_pyrogram = init_src.find("from pyrogram import")
    assert pos_setdefault != -1
    assert pos_setdefault < pos_wzgram
    assert pos_setdefault < pos_pyrogram

    # Fresh interpreter subprocess without env var -> defaults to "3600"
    env_clean = os.environ.copy()
    env_clean.pop("WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT", None)
    res_default = subprocess.run(
        [sys.executable, "-c", "import os, bot; print(os.environ.get('WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT'))"],
        capture_output=True,
        text=True,
        env=env_clean,
        check=True,
    )
    assert res_default.stdout.strip().splitlines()[-1] == "3600"

    # Fresh interpreter subprocess with explicit override -> preserved untouched
    env_override = os.environ.copy()
    env_override["WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT"] = "7200"
    res_override = subprocess.run(
        [sys.executable, "-c", "import os, bot; print(os.environ.get('WZGRAM_MEDIA_SESSION_IDLE_TIMEOUT'))"],
        capture_output=True,
        text=True,
        env=env_override,
        check=True,
    )
    assert res_override.stdout.strip().splitlines()[-1] == "7200"


@pytest.mark.asyncio
async def test_intercepted_send_refreshes_last_used_before_and_after_gate():
    """_intercepted_send / _execute_getfile_rpc refreshes last_used before and after waiting on getfile_slot."""
    import pyrogram.session.session as pyro_sess

    class MockGetFile:
        ID = 0xBE5335BE

    seen_in_orig: list[float] = []
    pre_slot_snapshots: list[float] = []

    class FakeSession:
        dc_id = 2

        def __init__(self, with_last_used: bool = True):
            if with_last_used:
                self.last_used = 1.0  # ancient stale timestamp

        async def send(self, data, *args, **kwargs):
            seen_in_orig.append(getattr(self, "last_used", -1.0))
            return "ok"

    orig_session_cls = pyro_sess.Session
    pyro_sess.Session = FakeSession
    gate = TelegramMediaGate(getfile_concurrency=1, getfile_min_interval=0.0, getfile_adaptive=False)
    try:
        gate.install_session_interceptor()
        sess_busy = pyro_sess.Session(with_last_used=True)

        # Hold the sole getfile slot so a waiter queues behind the gate
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        orig_unpatched = pyro_sess.Session._unpatched_send

        async def controlled_send(s_self, data, *args, **kwargs):
            if len(seen_in_orig) == 0:
                first_entered.set()
                await release_first.wait()
            return await orig_unpatched(s_self, data, *args, **kwargs)

        pyro_sess.Session._unpatched_send = controlled_send

        t1 = asyncio.create_task(sess_busy.send(MockGetFile()))
        await first_entered.wait()

        # Second waiter starts with ancient stale timestamp
        sess_waiter = pyro_sess.Session(with_last_used=True)
        sess_waiter.last_used = 1.0
        t2 = asyncio.create_task(sess_waiter.send(MockGetFile()))

        # Yield briefly so t2 enters _intercepted_send / _execute_getfile_rpc and blocks on getfile_slot
        await asyncio.sleep(0.03)
        pre_slot_ts = sess_waiter.last_used
        pre_slot_snapshots.append(pre_slot_ts)
        assert pre_slot_ts > 10.0, "last_used must refresh BEFORE awaiting gate slot"

        # Wait briefly so post-slot refresh produces a strictly newer timestamp
        await asyncio.sleep(0.02)
        release_first.set()
        await asyncio.gather(t1, t2)

        assert len(seen_in_orig) == 2
        post_slot_ts = seen_in_orig[1]
        assert post_slot_ts >= pre_slot_ts + 0.01, "last_used must refresh AFTER acquiring gate slot"

        # Mock sessions without `last_used` attribute must still succeed cleanly
        sess_no_attr = pyro_sess.Session(with_last_used=False)
        res = await sess_no_attr.send(MockGetFile())
        assert res == "ok"
    finally:
        gate.uninstall_session_interceptor()
        pyro_sess.Session = orig_session_cls


@pytest.mark.asyncio
async def test_reap_media_sessions_guard_protects_active_pools_and_allows_idle_reap():
    """Wrapped Client.reap_media_sessions protects active DC pools & active downloads while reaping truly idle DCs."""
    import pyrogram.client as pyro_client_mod

    class FakeMediaSession:
        def __init__(self, last_used: float):
            self.last_used = last_used
            self.results: dict = {}
            self.stopped = False

        async def stop(self):
            self.stopped = True

    class FakeClient:
        MEDIA_SESSION_IDLE_TIMEOUT = 300

        def __init__(self):
            self._media_pool_demand: dict[int, int] = {}
            self.media_session_pools: dict[int, list[FakeMediaSession]] = {}
            self.media_sessions: dict[int, FakeMediaSession] = {}

        async def reap_media_sessions(self):
            now = time.monotonic()
            for dc_id, pool in list(self.media_session_pools.items()):
                kept = []
                for sess in pool:
                    if not sess.results and (now - sess.last_used) >= self.MEDIA_SESSION_IDLE_TIMEOUT:
                        await sess.stop()
                    else:
                        kept.append(sess)
                self.media_session_pools[dc_id] = kept
            for dc_id, sess in list(self.media_sessions.items()):
                if not sess.results and (now - sess.last_used) >= self.MEDIA_SESSION_IDLE_TIMEOUT:
                    await sess.stop()

    orig_client_cls = pyro_client_mod.Client
    pyro_client_mod.Client = FakeClient
    gate = TelegramMediaGate(download_concurrency=1, getfile_concurrency=2, getfile_min_interval=0.0)
    try:
        gate.install_session_interceptor()
        client = FakeClient()
        stale_ts = time.monotonic() - 400.0

        active_pool_sess = FakeMediaSession(stale_ts)
        active_single_sess = FakeMediaSession(stale_ts)
        idle_pool_sess = FakeMediaSession(stale_ts)

        client._media_pool_demand = {2: 1, 4: 0}
        client.media_session_pools = {2: [active_pool_sess], 4: [idle_pool_sess]}
        client.media_sessions = {2: active_single_sess}

        await client.reap_media_sessions()

        # DC 2 has active demand -> refreshed & NOT stopped; DC 4 has 0 demand -> reaped!
        assert active_pool_sess.stopped is False
        assert active_pool_sess.last_used > stale_ts
        assert active_single_sess.stopped is False
        assert active_single_sess.last_used > stale_ts
        assert idle_pool_sess.stopped is True
        assert client.media_session_pools[4] == []

        # Also test protection via gate._active_downloads > 0 even without _media_pool_demand
        dl_pool_sess = FakeMediaSession(stale_ts)
        client._media_pool_demand = {}
        client.media_session_pools = {5: [dl_pool_sess]}
        client.media_sessions = {}

        async with gate.download_slot():
            assert gate._active_downloads == 1
            await client.reap_media_sessions()
            assert dl_pool_sess.stopped is False
            assert dl_pool_sess.last_used > stale_ts

        # Once download finishes (_active_downloads == 0) and session goes stale again, reaper stops it
        assert gate._active_downloads == 0
        dl_pool_sess.last_used = time.monotonic() - 400.0
        await client.reap_media_sessions()
        assert dl_pool_sess.stopped is True
    finally:
        gate.uninstall_session_interceptor()
        pyro_client_mod.Client = orig_client_cls


def test_uninstall_session_interceptor_restores_reap_send_and_invoke():
    """uninstall_session_interceptor() cleanly restores Client.reap_media_sessions, Session.send, and Session.invoke."""
    import pyrogram.client as pyro_client_mod
    import pyrogram.session.session as pyro_sess

    class DummySession:
        async def send(self, data, *args, **kwargs):
            return data

        async def invoke(self, query, *args, **kwargs):
            return query

    class DummyClient:
        async def reap_media_sessions(self):
            return "orig_reap"

    orig_sess = pyro_sess.Session
    orig_client = pyro_client_mod.Client
    orig_send = DummySession.send
    orig_invoke = DummySession.invoke
    orig_reap = DummyClient.reap_media_sessions

    pyro_sess.Session = DummySession
    pyro_client_mod.Client = DummyClient
    gate = TelegramMediaGate(getfile_concurrency=2, getfile_min_interval=0.0)
    try:
        gate.install_session_interceptor()
        assert gate._interceptor_installed is True
        assert DummySession.send is not orig_send
        assert DummySession.invoke is not orig_invoke
        assert DummyClient.reap_media_sessions is not orig_reap
        assert hasattr(DummySession, "_unpatched_send")
        assert hasattr(DummySession, "_unpatched_invoke")
        assert hasattr(DummyClient, "_unpatched_reap_media_sessions")

        gate.uninstall_session_interceptor()
        assert gate._interceptor_installed is False
        assert DummySession.send is orig_send
        assert DummySession.invoke is orig_invoke
        assert DummyClient.reap_media_sessions is orig_reap
        assert not hasattr(DummySession, "_unpatched_send")
        assert not hasattr(DummySession, "_unpatched_invoke")
        assert not hasattr(DummyClient, "_unpatched_reap_media_sessions")
    finally:
        pyro_sess.Session = orig_sess
        pyro_client_mod.Client = orig_client
