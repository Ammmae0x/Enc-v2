"""Operator-controlled drain state shared by the queue worker and its controls."""

from bot.config import _bot


def drain_status():
    if _bot.draining:
        return "draining"
    return "drained" if "maintenance" in _bot.paused else "running"


def set_drain(enabled, *, owner=None):
    """Arm or release maintenance without changing other pause reasons."""
    from bot.utils.operations_audit import record

    before = drain_status()
    if enabled:
        if drain_status() != "drained":
            _bot.draining = True
            if owner is not None:
                _bot.drain_owner = owner
    else:
        _bot.draining = False
        _bot.drain_owner = None
        _bot.paused[:] = [reason for reason in _bot.paused if reason != "maintenance"]
    state = drain_status()
    if state != before:
        record("drain_on" if enabled else "drain_off")
    return state


def drain_message(status):
    return {
        "draining": "Draining active work. New jobs will wait.",
        "drained": "Drained & safe to deploy/restart.",
        "running": "Drain is off.",
    }[status]
