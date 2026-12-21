import asyncio
import time

import pytest

from bot.utils.tg_gate import TelegramGate


@pytest.mark.asyncio
async def test_expired_reservations_cannot_dispatch_at_the_same_time():
    gate = TelegramGate(max_concurrent=1, min_interval=0.06, jitter=0)
    began = asyncio.Event()
    release = asyncio.Event()
    stamps = []

    async def first():
        began.set()
        await release.wait()

    async def other():
        stamps.append(time.monotonic())

    head = asyncio.create_task(gate.execute(first, method="send_message"))
    await began.wait()
    following = [asyncio.create_task(gate.execute(other, method="send_message")) for _ in range(3)]
    await asyncio.sleep(0.30)
    release.set()
    await asyncio.gather(head, *following)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(gaps) == 2
    assert all(gap >= 0.05 for gap in gaps), gaps
