import asyncio
from types import SimpleNamespace

import pytest

from bot.utils.host_circuit_breaker import HostCircuitBreaker, mirrors, with_mirrors
from bot.utils import transfer_watchdog as wd


def test_budget_and_half_open():
    clock = [0]
    cb = HostCircuitBreaker(lambda: clock[0])
    for i in range(300):
        cb.record(f"{i}.example", "5xx")
    assert len(cb.hosts) == 256
    for _ in range(3):
        cb.record("origin.example", "stall")
    assert not cb.admit("origin.example")
    clock[0] = 60
    assert cb.admit("origin.example") and not cb.admit("origin.example")
    cb.record("origin.example")
    assert cb.admit("origin.example")
    clock[0] = 2000
    assert cb.snapshot() == [] and len(cb.hosts) == 0


async def test_mirror_guard(monkeypatch):
    from bot.web import intake

    cb = HostCircuitBreaker()
    verified = []
    url = "https://bunkr.cr/v/abc"
    assert not mirrors(url + "?token=x") and not mirrors("https://t.co/path")

    async def validate(candidate, **kwargs):
        assert kwargs["fail_closed_on_dns_error"]
        verified.append(candidate)
        return candidate

    monkeypatch.setattr(intake, "resolve_and_validate_public_http_url", validate)

    async def fetch(candidate):
        if candidate == url:
            raise TimeoutError
        return candidate

    for _ in range(2):
        cb.record(url, "stall")
    result = await with_mirrors(url, fetch, registry=cb)
    assert verified == [result] and result.endswith("/v/abc")
    cb.reset(url)
    for _ in range(3):
        cb.record(url, "403")
    with pytest.raises(TimeoutError):
        await with_mirrors(url, fetch, registry=cb)
    assert len(verified) == 1


async def test_stall_watch():
    with pytest.raises(wd.TransferStalled):
        async with wd.watch(0.015):
            wd.advance(0)
            await asyncio.sleep(0.1)
    async with wd.watch(0.1):
        for count in range(1, 6):
            await asyncio.sleep(0.03)
            wd.advance(count)
    with pytest.raises(RuntimeError, match="acknowledgement"):
        async with wd.watch(0.015, uploading=True):
            wd.advance(10, 10)
            await asyncio.sleep(0.1)


def test_progress_only_increases():
    times = []
    state = wd.Progress(
        30, SimpleNamespace(expired=lambda: False, reschedule=times.append), lambda: 5
    )
    for size in [0, 5, 5, 2, 12]:
        state.update(size)
    assert times == [35, 35]
