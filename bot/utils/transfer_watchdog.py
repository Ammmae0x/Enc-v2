"""One idle deadline per active transfer, armed only after admission."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar


class MissingReceipt(RuntimeError):
    pass


class TransferStalled(TimeoutError):
    pass


class Progress:
    def __init__(self, seconds, deadline, clock):
        self.seconds, self.deadline, self.clock = seconds, deadline, clock
        self.current = 0
        self.sent = False

    def update(self, current, total=0):
        if current > self.current and not self.deadline.expired():
            self.current = current
            self.sent = bool(total and current >= total)
            self.deadline.reschedule(self.clock() + self.seconds)


_active = ContextVar("transfer_watch", default=None)


def advance(current, total=0):
    if (state := _active.get()) is not None:
        state.update(current, total)


def restart_download_progress():
    """Rebase byte counts when a download starts over, without extending its idle deadline."""
    if (state := _active.get()) is not None:
        state.current = 0


@asynccontextmanager
async def watch(seconds=90, *, uploading=False):
    deadline = asyncio.timeout(seconds)
    state = Progress(seconds, deadline, asyncio.get_running_loop().time)
    token = _active.set(state)
    try:
        async with deadline:
            yield state
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        if uploading and state.sent:
            # Retrying a complete body with a missing receipt can duplicate delivery.
            raise MissingReceipt("Upload acknowledgement unavailable") from exc
        raise TransferStalled("Transfer stalled without byte progress") from exc
    finally:
        _active.reset(token)


def transfer_limit(configured):
    from bot.utils.encode_ram_state import overlap_state, snapshot
    from bot.utils.tg_gate import tg_gate

    if tg_gate.is_flooded():
        return 1
    state = overlap_state()
    if state == "PRESSURE":
        return 1
    return min(configured, 2) if state == "MODERATE" and snapshot() else configured
