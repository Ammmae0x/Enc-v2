"""A denied media item never merits cooling down its otherwise healthy host."""
import pytest

from bot.utils.host_circuit_breaker import (
    HostCircuitBreaker, HostCoolingDownError, _failure, with_mirrors,
)


class StatusError(RuntimeError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


@pytest.mark.parametrize("status", [403, None])
@pytest.mark.parametrize("detail", [
    "Content is private",
    "Password-protected file",
    "Members-only video",
    "Signature has expired",
    "Token has expired",
    "URL has expired",
    "Link has expired",
])
def test_typed_and_textual_item_specific_403_do_not_charge_host(status, detail):
    assert _failure(StatusError(f"HTTP Error 403: Forbidden - {detail}", status)) is None


@pytest.mark.parametrize(("status", "detail", "reason"), [
    (403, "Forbidden", "403"),
    (403, "Cloudflare CAPTCHA: content is private", "403"),
    (None, "HTTP Error 403: CAPTCHA challenge; signature expired", "403"),
    (401, "Content is private", "401"),
    (429, "Token has expired", "429"),
    (503, "Link has expired", "5xx"),
])
def test_actual_host_and_throttle_failures_remain_charged(status, detail, reason):
    assert _failure(StatusError(detail, status)) == reason


async def test_three_private_failures_do_not_starve_next_public_item():
    registry = HostCircuitBreaker(lambda: 0.0)
    calls = []
    private = "https://public.example.test/private"
    public = "https://public.example.test/healthy"
    error = StatusError("HTTP Error 403: content is private", 403)

    async def refuse(url):
        calls.append(url)
        raise error

    # The exact denial propagates, never tries a mirror, and never counts
    # towards OPEN. Every other URL still has to pass normal access checks.
    for _ in range(3):
        with pytest.raises(StatusError) as caught:
            await with_mirrors(private, refuse, registry=registry)
        assert caught.value is error
    assert calls == [private] * 3
    assert registry.cooldown(private) == 0.0

    async def healthy(url):
        calls.append(url)
        return "ok"

    assert await with_mirrors(public, healthy, registry=registry) == "ok"
    assert calls[-1] == public


async def test_generic_403_still_opens_and_defers_host():
    registry = HostCircuitBreaker(lambda: 0.0)
    url = "https://public.example.test/blocked"
    calls = []

    async def refuse(candidate):
        calls.append(candidate)
        raise StatusError("HTTP Error 403: Forbidden", 403)

    for _ in range(3):
        with pytest.raises(StatusError):
            await with_mirrors(url, refuse, registry=registry)
    assert registry.cooldown(url) == 60.0
    with pytest.raises(HostCoolingDownError):
        await with_mirrors(url, refuse, registry=registry)
    assert calls == [url] * 3
