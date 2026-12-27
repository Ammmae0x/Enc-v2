"""Changing one pending preset needs only that metadata row for rollback."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import queue_lock
from bot.config import _bot
from bot.utils import db_utils, msg_utils, preset_utils, queue_utils
from bot.utils.bot_utils import encode_info


class TrackedMap(dict):
    copies = 0

    def copy(self):
        self.copies += 1
        return super().copy()


@pytest.mark.parametrize("initial", ["present", "missing", "null"])
@pytest.mark.parametrize("preset", ["fast", "-"])
@pytest.mark.parametrize("outcome", ["success", "false", "error", "cancel", "committed", "unknown"])
async def test_manager_preset_scoped_rollback(monkeypatch, initial, preset, outcome):
    ids = [(1, i) for i in range(4)]
    target = ids[2]
    jobs = TrackedMap({k: [f"neutral{i}.mkv", (123456789, None), []] for i, k in enumerate(ids)})
    meta = TrackedMap({k: {"nested": {"i": i}} for i, k in enumerate(ids)})
    if initial == "present":
        meta[target].update(preset="old", explicit_fields=["spoiler"])
    elif initial == "missing":
        del meta[target]
    else:
        meta[target] = None
    previous = meta.get(target)
    others = {k: meta[k] for k in ids if k != target}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", meta)
    monkeypatch.setattr(_bot, "queue_version", 10)
    monkeypatch.setattr(_bot, "queue_manage_msgs", set())
    monkeypatch.setattr(_bot, "queue_manage_return_pages", {}, raising=False)
    monkeypatch.setattr(encode_info, "queue_id", ids[0])
    monkeypatch.setattr(preset_utils, "load_presets", lambda: {"fast": {}})
    monkeypatch.setattr(msg_utils, "edit_message", AsyncMock())
    monkeypatch.setattr(queue_utils, "safe_callback_answer", AsyncMock())

    async def save():
        assert queue_lock.locked()
        assert list(jobs) == ids
        assert "preset" in meta[target]["explicit_fields"]
        assert meta[target].get("preset") == ("fast" if preset == "fast" else None)
        if outcome in ("cancel", "committed"):
            exc = asyncio.CancelledError()
            exc.outcome = "committed" if outcome == "committed" else "failed"
            raise exc
        if outcome in ("error", "unknown"):
            exc = RuntimeError("simulated save problem")
            if outcome == "unknown":
                exc.outcome = "unknown"
            raise exc
        return outcome == "success"

    saver = AsyncMock(side_effect=save)
    monkeypatch.setattr(db_utils, "save2db", saver)
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=123456789),
        message=SimpleNamespace(id=50, chat=SimpleNamespace(id=123456789)),
        data=f"qm_setp_2_1_{preset}",
        answer=AsyncMock(),
    )
    if outcome in ("cancel", "committed", "unknown"):
        expected = RuntimeError if outcome == "unknown" else asyncio.CancelledError
        with pytest.raises(expected):
            await queue_utils.handle_queue_manage_callback(None, query)
    else:
        await queue_utils.handle_queue_manage_callback(None, query)

    if outcome in ("false", "error", "cancel"):
        assert (target in meta) == (initial != "missing")
        assert meta.get(target) is previous
        assert _bot.queue_version == 12
    else:
        assert "preset" in meta[target]["explicit_fields"]
        assert meta[target].get("preset") == ("fast" if preset == "fast" else None)
        assert _bot.queue_version == 11
        if initial == "present":
            assert meta[target]["nested"] is previous["nested"]
            assert meta[target]["explicit_fields"] == ["spoiler", "preset"]
    assert _bot.queue is jobs and list(jobs) == ids
    assert _bot.queue_meta is meta
    assert all(meta[k] is v for k, v in others.items())
    saver.assert_awaited_once()
    assert jobs.copies == meta.copies == 0
