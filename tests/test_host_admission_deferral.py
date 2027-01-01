"""A circuit-only denial never consumes a genuine transfer retry."""
import asyncio
import sys
from types import SimpleNamespace

import pytest

from bot.utils import host_circuit_breaker as cb
from bot.workers.auto import transcode_retry as retry


def _retry_facade(monkeypatch, attempts):
    from bot.workers import auto

    qid = (1, 2)
    meta = {qid: {"retry": {"attempts": attempts}}}
    bot = SimpleNamespace(queue_meta=meta)
    facade = SimpleNamespace(
        _bot=bot, MAX_JOB_RETRIES=2, _job_attempts={qid: attempts} if attempts else {},
        _scope_cooldowns={}, _scope_reentry={}, random=SimpleNamespace(uniform=lambda *_: 1.0),
        get_queue=lambda: {qid: object()}, retry_attempts=lambda _: attempts,
    )
    monkeypatch.setattr(auto, "transcode", facade, raising=False)
    monkeypatch.setitem(sys.modules, "bot.utils.queue_utils", SimpleNamespace(bump_queue_version=lambda: None))
    return qid, facade


@pytest.mark.parametrize("attempts", [0, 1, 2])
def test_typed_admission_deferral_does_not_charge_retry_budget(monkeypatch, attempts):
    qid, facade = _retry_facade(monkeypatch, attempts)
    monkeypatch.setattr(cb, "breaker", SimpleNamespace(cooldown=lambda _: 75))
    assert retry.defer_retry(qid, "Media host cooling down", scope="host:example.test",
                             now=100, cooldown_only=True)
    row = facade._bot.queue_meta[qid]["retry"]
    assert row["attempts"] == attempts and row["eligible_at"] == 175
    assert facade._job_attempts.get(qid, 0) == attempts
    assert facade._scope_cooldowns == {"host:example.test": 175}


def test_half_open_admission_denial_does_not_spin(monkeypatch):
    qid, facade = _retry_facade(monkeypatch, 1)
    monkeypatch.setattr(cb, "breaker", SimpleNamespace(cooldown=lambda _: 0))
    assert retry.defer_retry(qid, "Media host cooling down", scope="host:example.test",
                             now=100, cooldown_only=True)
    row = facade._bot.queue_meta[qid]["retry"]
    assert row["attempts"] == 1 and row["eligible_at"] == 103


@pytest.mark.parametrize(("reason", "flag"), [("Media host cooling down", False),
                                             ("HTTP 429", True), ("Download timed out", True)])
def test_real_or_untyped_failures_still_exhaust_retry_budget(monkeypatch, reason, flag):
    qid, facade = _retry_facade(monkeypatch, 1)
    assert retry.defer_retry(qid, reason, scope="host:example.test", now=100,
                             cooldown_only=flag) is False
    assert facade._bot.queue_meta[qid]["retry"]["attempts"] == 1


def test_first_real_transfer_failure_still_charged(monkeypatch):
    qid, facade = _retry_facade(monkeypatch, 0)
    monkeypatch.setattr(cb, "breaker", SimpleNamespace(cooldown=lambda _: 0))
    assert retry.defer_retry(qid, "Download timed out", scope="host:example.test", now=100)
    assert facade._bot.queue_meta[qid]["retry"]["attempts"] == 1


def _intake_stub(monkeypatch):
    async def validate(url, **kwargs):
        return url
    monkeypatch.setitem(sys.modules, "bot.web.intake", SimpleNamespace(resolve_and_validate_public_http_url=validate))


def test_all_hosts_denied_emits_typed_non_attempt(monkeypatch):
    _intake_stub(monkeypatch)
    monkeypatch.setattr(cb, "mirrors", lambda _: ())
    registry = SimpleNamespace(admit=lambda _: False, snapshot=lambda: [])
    calls = []

    async def operation(url):
        calls.append(url)

    async def check():
        with pytest.raises(cb.HostCoolingDownError, match="Media host cooling down"):
            await cb.with_mirrors("https://example.test/video", operation, registry=registry)

    asyncio.run(check())
    assert calls == []


def test_actual_failed_operation_never_becomes_typed_admission_denial(monkeypatch):
    _intake_stub(monkeypatch)
    monkeypatch.setattr(cb, "mirrors", lambda _: ())
    admits = iter((True, False))
    registry = SimpleNamespace(admit=lambda _: next(admits), record=lambda *_: None, snapshot=lambda: [])
    calls = []

    async def operation(url):
        calls.append(url)
        raise TimeoutError("Media host cooling down")

    async def check():
        with pytest.raises(TimeoutError, match="Media host cooling down") as exc:
            await cb.with_mirrors("https://example.test/video", operation, registry=registry)
        assert type(exc.value) is TimeoutError

    asyncio.run(check())
    assert len(calls) == 1


@pytest.mark.parametrize("typed", [True, False])
def test_downloader_keeps_typed_admission_distinct_from_same_remote_error(monkeypatch, typed):
    import importlib.util
    from pathlib import Path
    import time

    from bot.workers import downloaders

    errors, cleaned, unregistered = [], [], []

    async def logger(exc):
        errors.append(exc)

    async def mirrors(url, operation):
        if typed:
            raise cb.HostCoolingDownError("Media host cooling down")
        raise TimeoutError("Media host cooling down")

    async def clean():
        cleaned.append(True)

    async def noop():
        pass

    facade = SimpleNamespace(asyncio=asyncio, time=time, safe_join_under=lambda *args: "/neutral",
                             logger=logger)
    monkeypatch.setattr(downloaders, "download", facade, raising=False)
    monkeypatch.setitem(sys.modules, "bot.utils.os_utils", SimpleNamespace(sanitize_filename=lambda v, **kw: v))
    monkeypatch.setitem(sys.modules, "bot.utils.intel_settings", SimpleNamespace(get_runtime_flag=lambda _: False))
    monkeypatch.setitem(sys.modules, "bot.utils.ytdlp_utils", SimpleNamespace(download=None))
    monkeypatch.setattr(cb, "with_mirrors", mirrors)
    path = Path(__file__).resolve().parents[1] / "bot/workers/downloaders/download_ytdlp.py"
    spec = importlib.util.spec_from_file_location("bot.workers.downloaders._host_deferral_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    d = module.YtDlp()
    d.log_download, d.clean_download = noop, clean
    d.un_register = lambda **kw: unregistered.append(True)
    d.uri, d.yt_height, d.dl_folder = "https://example.test/video", 720, "/tmp"
    d.dashboard_progress = SimpleNamespace(display_name="neutral")
    d.download_error = None
    assert asyncio.run(d.start2("neutral", None, None, None)) is None
    assert d.host_cooldown_deferred is typed
    assert d.download_error == "Media host cooling down"
    assert len(errors) == int(not typed)
    assert cleaned == unregistered == [True]
