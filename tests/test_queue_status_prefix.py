"""Status pages count all jobs without retaining off-page pending tuples."""
from types import SimpleNamespace

import pytest

from bot.config import _bot
from bot.utils import queue_utils
from bot.utils.bot_utils import encode_info
from bot.workers.auto import job_control


@pytest.mark.parametrize("page", [1, 5, 999])
@pytest.mark.parametrize("active_change", [None, (1, 3), (1, 69), (1, 999)])
async def test_status_uses_snapshot_prefix_across_active_changes(monkeypatch, page, active_change):
    jobs = {
        (1, i): [f"Neutral {i}.mkv", (123, None), ("v1", "norm", (0, "enc"), None, (True, None))]
        for i in range(70)
    }
    inflight = {(1, 1), (1, 7)}
    initial = (1, 2)
    delivering = inflight | {(1, 5)}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(_bot, "queue_meta", {key: {"media_seconds": 1} for key in jobs})
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(encode_info, "queue_id", initial)
    monkeypatch.setattr(job_control, "active", None)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", lambda: inflight)
    monkeypatch.setattr(queue_utils, "_delivery_eta_qids", lambda: delivering)
    monkeypatch.setattr(queue_utils, "compute_speed_averages", tuple)
    monkeypatch.setattr(queue_utils, "estimate_job_seconds", lambda d, **_: (d, False))
    monkeypatch.setattr(queue_utils, "_queue_eta_encoder", lambda _: None)
    monkeypatch.setattr(queue_utils, "project_finish_clock_with_window", lambda secs, **_: f"clock-{secs}-end")

    pending = [row for row in queue_utils._pending_queue_snapshot() if row[1] not in delivering]
    pages = (len(pending) + queue_utils.STATUS_LIMIT - 1) // queue_utils.STATUS_LIMIT
    start = (min(page, pages) - 1) * queue_utils.STATUS_LIMIT
    window = pending[start:start + queue_utils.STATUS_LIMIT]
    new_active = active_change if active_change in jobs else (1, 0)
    active_seconds = int(new_active not in {k for _, k, _ in pending} and new_active not in delivering)

    async def get_user(*_):
        encode_info.queue_id = active_change
        return SimpleNamespace(first_name="Fixture")

    monkeypatch.setattr(queue_utils.tg_gate, "get_cached_user", get_user)

    def forbidden(*args, **kwargs):
        pytest.fail("Status retained a full pending-row snapshot")

    monkeypatch.setattr(queue_utils, "_pending_queue_snapshot", forbidden)
    message, _ = await queue_utils.get_queue_msg(page=page)
    assert f"<code>{len(pending)}</code> pending" in message
    for off, (index, _, _) in enumerate(window, start + 1):
        assert f"<b>{index}.</b> <code>Neutral {index}.mkv</code>" in message
        assert f"clock-{active_seconds + off}-end" in message
