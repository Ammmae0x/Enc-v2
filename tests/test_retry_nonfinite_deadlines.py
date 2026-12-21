"""Legacy nonfinite retry times must not indefinitely hold a normal queue lane."""
import pytest

from bot.config import _bot
from bot.workers.auto import transcode


@pytest.mark.parametrize("invalid", [float("inf"), float("nan")])
def test_invalid_retry_deadline_keeps_valid_scope_deadlines(monkeypatch, invalid):
    old, waiting, unrelated = (-100123, 1), (-100123, 2), (-100456, 1)
    scope = "source_chat:-100123"
    monkeypatch.setattr(_bot, "queue_meta", {
        old: {"retry": {"eligible_at": invalid, "scope_until": invalid, "scope": scope}},
        waiting: {"retry": {"eligible_at": 150.0, "scope_until": 150.0, "scope": scope}},
        unrelated: {},
    })
    monkeypatch.setattr(transcode, "_scope_cooldowns", {})
    monkeypatch.setattr(transcode, "_scope_reentry", {})
    deadlines = transcode.retry_deadlines(now=100.0)
    assert deadlines == {scope: 150.0}
    assert transcode.retry_eligible_at(old, deadlines) == 150.0
    assert transcode.retry_eligible_at(waiting, deadlines) == 150.0
    assert transcode.retry_eligible_at(unrelated, deadlines) == 0.0
