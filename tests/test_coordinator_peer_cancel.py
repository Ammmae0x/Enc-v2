"""Either destination can be the first to notice a cancel for the upload job."""

import asyncio

import pytest

from bot.workers.uploaders import coordinator


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["telegram", "turbo"])
async def test_cancellation_stops_the_peer_without_waiting_for_progress(monkeypatch, first):
    started = asyncio.Event()
    cleaned = asyncio.Event()
    peer = "turbo" if first == "telegram" else "telegram"

    async def cancelled(*args, **kwargs):
        await started.wait()
        return coordinator.UploadResult(first, success=False, state="CANCELLED")

    async def pending(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(coordinator, f"_upload_{first}", cancelled)
    monkeypatch.setattr(coordinator, f"_upload_{peer}", pending)
    result = await asyncio.wait_for(
        coordinator.upload_to_all(
            filepath="mock.mkv", chat_id=1, reply_msg=None, thumb=None,
            caption="", message=None, sender_id=1, _id="mock-cancel",
            targets=["telegram", "turbo"],
        ),
        timeout=0.3,
    )
    assert result.telegram.state == result.turbo.state == "CANCELLED"
    assert not result.overall_success and cleaned.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", ["telegram", "turbo"])
async def test_cancellation_preserves_a_peer_delivery_that_already_completed(monkeypatch, cancelled):
    sent = "turbo" if cancelled == "telegram" else "telegram"
    completed = []

    async def terminal(dest):
        ok = dest == sent
        return coordinator.UploadResult(dest, success=ok, state="SUCCESS" if ok else "CANCELLED")

    async def telegram(*args, **kwargs):
        return await terminal("telegram")

    async def turbo(*args, **kwargs):
        return await terminal("turbo")

    monkeypatch.setattr(coordinator, "_upload_telegram", telegram)
    monkeypatch.setattr(coordinator, "_upload_turbo", turbo)
    result = await coordinator.upload_to_all(
        filepath="mock.mkv", chat_id=1, reply_msg=None, thumb=None,
        caption="", message=None, sender_id=1, _id="mock-done",
        targets=["telegram", "turbo"],
        on_target_done=lambda dest, _result: completed.append(dest),
    )
    assert result.overall_status == "PARTIAL_SUCCESS"
    assert getattr(result, sent).success
    assert completed == [sent]
