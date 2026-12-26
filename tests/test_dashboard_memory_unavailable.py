"""A transient memory read failure must not hide other dashboard status."""
import psutil
import pytest

from bot.web import api


@pytest.mark.parametrize("error", [OSError("temporary read error"), psutil.AccessDenied()])
def test_dashboard_memory_read_failure_and_recovery(monkeypatch, error):
    calls = 0
    expected = {"pct": 97, "used_bytes": 97, "limit_bytes": 100,
                "free_bytes": 3, "source": "cgroup_v2"}

    def read():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error
        return expected

    monkeypatch.setattr(api, "read_container_memory", read)
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.job_control, "active", None)

    snapshot = api.overview()
    assert {"queue_length", "disk", "stages"} <= snapshot.keys()
    assert snapshot["memory"] == {
        "pct": None, "used_bytes": None, "limit_bytes": None,
        "free_bytes": None, "source": "unavailable",
    }
    assert api.overview()["memory"] == expected
    assert calls == 2
