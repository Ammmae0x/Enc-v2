"""Queue page estimates must not project wall clocks for off-screen rows."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.config import _bot
from bot.utils import queue_utils
from bot.utils.bot_utils import encode_info
from bot.workers.auto import job_control


@pytest.mark.parametrize(
    "page,start,stop", [(1, 2, 11), (46, 452, 461), (93, 922, 925)]
)
@pytest.mark.parametrize("active_id", [(1, 0), None])
async def test_only_visible_row_finish_clocks_are_projected(
    monkeypatch, page, start, stop, active_id
):
    def entry(i):
        return [
            f"Episode {i}.mkv",
            (123, None),
            ("v1", "norm", (0, "enc"), None, (True, None)),
        ]

    jobs = {(1, i): entry(i) for i in range(925)}
    monkeypatch.setattr(_bot, "queue", jobs)
    monkeypatch.setattr(
        _bot, "queue_meta", {key: {"media_seconds": 100} for key in jobs}
    )
    monkeypatch.setattr(_bot, "paused", [])
    monkeypatch.setattr(encode_info, "queue_id", active_id)
    monkeypatch.setattr(job_control, "active", None)
    monkeypatch.setattr(queue_utils, "_in_flight_upload_qids", set)
    speed_reads = []
    estimated = []

    def speed_averages():
        speed_reads.append(True)
        return ()

    def estimate(duration, **_):
        estimated.append(duration)
        return duration, False

    monkeypatch.setattr(queue_utils, "compute_speed_averages", speed_averages)
    monkeypatch.setattr(queue_utils, "estimate_job_seconds", estimate)
    monkeypatch.setattr(
        queue_utils.tg_gate,
        "get_cached_user",
        AsyncMock(return_value=SimpleNamespace(first_name="Fixture")),
    )
    projected = []
    retained_counts = []
    original_totals = queue_utils.estimate_queue_totals

    def capture_totals(*args, **kwargs):
        result = original_totals(*args, **kwargs)
        retained_counts.append(len(kwargs["_estimated_jobs"]))
        return result

    monkeypatch.setattr(queue_utils, "estimate_queue_totals", capture_totals)

    def clock(seconds, **_):
        projected.append(seconds)
        return f"clock-{seconds}"

    monkeypatch.setattr(queue_utils, "project_finish_clock_with_window", clock)
    message, _ = await queue_utils.get_queue_msg(page=page)
    expected = [i * 100 for i in range(start, stop + 1)]
    assert projected == [92500] + expected
    # The whole-queue header already estimated every job, so the page's
    # cumulative times should reuse them rather than estimate a second time.
    assert len(estimated) == len(jobs)
    assert len(speed_reads) == 1
    expected_retained = stop if stop < len(jobs) // 2 else len(jobs)
    assert retained_counts == [expected_retained]
    assert "clock-92500" in message
    for eta in expected:
        assert f"clock-{eta}" in message
