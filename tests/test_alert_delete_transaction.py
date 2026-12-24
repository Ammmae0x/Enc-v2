"""A failed alert-rule deletion retains the unchanged rule's cooldown.

No notification is sent or external destination accessed by this test.
"""
from unittest.mock import Mock

import pytest

from bot.utils import alerts_hub, local_db_utils
from bot.web.ops import APIError


@pytest.mark.asyncio
async def test_delete_cooldown_changes_only_after_successful_save(monkeypatch):
    rule = {"name": "synthetic", "channel": "telegram", "events": ["oom_storm"]}
    monkeypatch.setattr(alerts_hub, "_rules", {"synthetic": rule})
    monkeypatch.setattr(alerts_hub, "_loaded", True)
    key = ("synthetic", "oom_storm")
    monkeypatch.setattr(alerts_hub, "_last_sent", {key: 100.0})
    monkeypatch.setattr(alerts_hub, "_last_sent_exp", {key: 400.0})
    commit = Mock(return_value=False)
    monkeypatch.setattr(local_db_utils, "_commit", commit)
    with pytest.raises(APIError) as err:
        await alerts_hub.change("delete", {"name": "synthetic"})
    assert err.value.status == 503
    assert alerts_hub._rules == {"synthetic": rule}
    assert alerts_hub._last_sent[key] == 100.0
    assert alerts_hub._last_sent_exp[key] == 400.0
    commit.return_value = True
    assert await alerts_hub.change("delete", {"name": "synthetic"}) == {"ok": True}
    assert not alerts_hub._rules
    assert key not in alerts_hub._last_sent
    assert key not in alerts_hub._last_sent_exp
