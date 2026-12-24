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


@pytest.mark.asyncio
async def test_alert_lazy_hydration_retries_without_overwriting_saved_rules(monkeypatch):
    from bot.utils import db_utils

    rule = {"name": "synthetic", "channel": "telegram", "events": ["oom_storm"], "target": "owner_dm"}
    monkeypatch.setattr(alerts_hub, "_rules", {})
    monkeypatch.setattr(alerts_hub, "_loaded", False)
    monkeypatch.setattr(local_db_utils, "_get_state_status", lambda: (None, False))
    monkeypatch.setattr(db_utils, "is_mongo_store_active", lambda: True)
    read = Mock(side_effect=[OSError("synthetic transient read failure"), {"synthetic": rule}])
    monkeypatch.setattr(db_utils, "read_mongo_store", read)
    commit = Mock(return_value=True)
    monkeypatch.setattr(local_db_utils, "_commit", commit)
    with pytest.raises(APIError) as err:
        await alerts_hub.change("delete", {"name": "synthetic"})
    assert err.value.status == 503
    assert not alerts_hub._loaded
    commit.assert_not_called()
    snap = await alerts_hub.loaded_snapshot()
    assert [r["name"] for r in snap["items"]] == ["synthetic"]
    alert_loaded = alerts_hub._loaded
    assert alert_loaded
    assert read.call_count == 2
