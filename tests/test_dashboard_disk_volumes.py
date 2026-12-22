"""Show distinct media filesystems without double-counting shared mounts."""
from types import SimpleNamespace

from bot.web import api


def test_dashboard_exposes_distinct_media_volumes(monkeypatch):
    # The app filesystem has 40 GiB free; downloads/prefetch and encoding
    # share a separate 2 GiB-free filesystem, and temp has its own mount.
    devices = {".": 1, "downloads": 2, "downloads/.prefetch": 2, "encode": 2, "temp": 3}
    gib = 1024**3
    usage = {
        ".": (100, 60, 40),
        "downloads": (10, 8, 2),
        "downloads/.prefetch": (10, 8, 2),
        "encode": (10, 8, 2),
        "temp": (20, 5, 15),
    }
    calls = []

    def stat(path):
        if path not in devices:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_dev=devices[path])

    def disk_usage(path):
        calls.append(path)
        total, used, free = usage[path]
        return SimpleNamespace(total=total*gib, used=used*gib, free=free*gib)

    monkeypatch.setattr(api, "os", SimpleNamespace(stat=stat))
    monkeypatch.setattr(api, "shutil", SimpleNamespace(disk_usage=disk_usage))
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.job_control, "active", None)

    disk = api.overview()["disk"]
    assert disk["free_bytes"] == 40*gib
    assert disk["volumes"] == [
        {"name": "Downloads / Prefetch / Encode", "used_bytes": 8*gib,
         "limit_bytes": 10*gib, "free_bytes": 2*gib, "pct": 80.0},
        {"name": "Temp", "used_bytes": 5*gib, "limit_bytes": 20*gib,
         "free_bytes": 15*gib, "pct": 25.0},
    ]
    assert calls == [".", "downloads", "temp"]


def test_dashboard_shared_workspace_volume_is_not_duplicated(monkeypatch):
    calls = []
    def disk_usage(path):
        calls.append(path)
        return SimpleNamespace(total=10, used=5, free=5)

    monkeypatch.setattr(api, "os", SimpleNamespace(stat=lambda _: SimpleNamespace(st_dev=1)))
    monkeypatch.setattr(api, "shutil", SimpleNamespace(disk_usage=disk_usage))
    monkeypatch.setattr(api, "get_all_active_encoders", lambda: ())
    monkeypatch.setattr(api.job_control, "active", None)

    disk = api.overview()["disk"]
    assert disk["free_bytes"] == 5
    assert disk["volumes"] == []
    assert calls == ["."]
