"""Railway /update must use maintenance drain, never destructive runtime self-update."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import deployment_revision, drain_state, os_utils
from bot.workers.handlers import manage


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", [
    "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID",
])
@pytest.mark.parametrize("action,drain_enabled", [
    ("", None), ("status", None), ("prepare", True), ("cancel", False), ("unknown", None),
])
async def test_railway_update_owner_never_cleans_or_restarts(monkeypatch, env_name, action, drain_enabled):
    monkeypatch.setenv(env_name, "test")
    monkeypatch.setattr(manage, "user_is_owner", lambda _: True)
    monkeypatch.setattr(manage, "clean_all_qb", AsyncMock())
    monkeypatch.setattr(manage, "updater", AsyncMock())
    monkeypatch.setattr(manage, "enquoter", AsyncMock())
    monkeypatch.setattr(deployment_revision, "runtime_revision", lambda _: SimpleNamespace(label="0123456789ab"))
    monkeypatch.setattr(drain_state, "drain_status", lambda: "running")
    set_drain = Mock(return_value="draining" if drain_enabled else "running")
    monkeypatch.setattr(drain_state, "set_drain", set_drain)

    message = SimpleNamespace(
        sender_id=1,
        command=["update"] + ([action] if action else []),
        reply=AsyncMock(),
    )
    await manage.update2(None, message)
    manage.clean_all_qb.assert_not_awaited()
    manage.updater.assert_not_awaited()
    manage.enquoter.assert_not_awaited()
    if drain_enabled is None:
        set_drain.assert_not_called()
    else:
        set_drain.assert_called_once_with(drain_enabled, owner=1)
    message.reply.assert_awaited_once()
    response = message.reply.await_args.args[0]
    if action in ("", "status"):
        assert "0123456789ab" in response
        assert "/update prepare" in response
    elif action == "prepare":
        assert "No restart or deployment" in response
    elif action == "cancel":
        assert "Other pause reasons" in response
    else:
        assert "Usage:" in response


@pytest.mark.asyncio
async def test_railway_update_rejects_non_owner_before_drain(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    monkeypatch.setattr(manage, "user_is_owner", lambda _: False)
    monkeypatch.setattr(manage, "try_delete", AsyncMock())
    monkeypatch.setattr(manage, "clean_all_qb", AsyncMock())
    monkeypatch.setattr(manage, "updater", AsyncMock())
    monkeypatch.setattr(drain_state, "set_drain", Mock())
    message = SimpleNamespace(sender_id=42, command=["update", "prepare"], reply=AsyncMock())
    await manage.update2(None, message)
    manage.try_delete.assert_awaited_once_with(message)
    manage.clean_all_qb.assert_not_awaited()
    manage.updater.assert_not_awaited()
    drain_state.set_drain.assert_not_called()
    message.reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", [
    "RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID",
])
async def test_direct_railway_updater_is_side_effect_free(monkeypatch, tmp_path, env_name):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(env_name, "test")
    monkeypatch.setattr(os_utils, "_graceful_restart_drain", AsyncMock())
    monkeypatch.setattr(os_utils, "bashrun", Mock())
    monkeypatch.setattr(os_utils, "_exec_bot_process", Mock())
    assert await os_utils.updater() is False
    os_utils._graceful_restart_drain.assert_not_awaited()
    os_utils.bashrun.assert_not_called()
    os_utils._exec_bot_process.assert_not_called()
    assert not (tmp_path / "update").exists()


@pytest.mark.asyncio
async def test_update_prepare_and_cancel_preserve_other_pause_reasons(monkeypatch):
    from bot.config import _bot
    from bot.utils import operations_audit

    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    monkeypatch.setattr(manage, "user_is_owner", lambda _: True)
    monkeypatch.setattr(manage, "clean_all_qb", AsyncMock())
    monkeypatch.setattr(manage, "updater", AsyncMock())
    monkeypatch.setattr(operations_audit, "record", Mock())
    monkeypatch.setattr(_bot, "paused", ["manual"])
    monkeypatch.setattr(_bot, "draining", False)
    monkeypatch.setattr(_bot, "drain_owner", None)
    message = SimpleNamespace(sender_id=7, command=["update", "prepare"], reply=AsyncMock())
    await manage.update2(None, message)
    assert _bot.draining is True
    assert _bot.drain_owner == 7
    assert _bot.paused == ["manual"]

    # The existing worker owns the durable idle-boundary decision.
    _bot.paused.append("maintenance")
    _bot.draining = False
    message.command = ["update", "cancel"]
    await manage.update2(None, message)
    assert _bot.draining is False
    assert _bot.paused == ["manual"]
    assert _bot.drain_owner is None
    manage.clean_all_qb.assert_not_awaited()
    manage.updater.assert_not_awaited()
