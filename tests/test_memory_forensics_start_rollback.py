"""A failed on-demand trace start must not leave costly tracing running."""

import tracemalloc
from unittest.mock import Mock

import pytest

from bot.utils import memory_forensics as forensics


@pytest.mark.parametrize("failure", ["snapshot", "timer-construction", "timer-start"])
def test_tracemalloc_failed_start_releases_all_trace_state(monkeypatch, failure):
    forensics.stop_tracemalloc()
    timer = Mock()
    try:
        with monkeypatch.context() as patch:
            if failure == "snapshot":
                patch.setattr(tracemalloc, "take_snapshot", Mock(side_effect=MemoryError("snapshot")))
                error = MemoryError
            elif failure == "timer-construction":
                patch.setattr(forensics.threading, "Timer", Mock(side_effect=RuntimeError("timer")))
                error = RuntimeError
            else:
                timer.start.side_effect = RuntimeError("can't start new thread")
                patch.setattr(forensics.threading, "Timer", Mock(return_value=timer))
                error = RuntimeError

            with pytest.raises(error):
                forensics.start_tracemalloc(ttl_s=60)

            assert not tracemalloc.is_tracing()
            assert forensics._tm_baseline is None
            assert forensics._tm_started_at is None
            assert forensics._tm_deadline_mono is None
            assert forensics._tm_timer is None
            if failure == "timer-start":
                timer.cancel.assert_called_once()
        # Recovery must work after the transient failure clears.
        assert forensics.start_tracemalloc(ttl_s=60)["tracing"] is True
        assert forensics.snapshot_tracemalloc(top=1)["ok"] is True
    finally:
        forensics.stop_tracemalloc()
