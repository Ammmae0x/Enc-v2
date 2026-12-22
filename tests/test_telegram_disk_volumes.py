"""The /disk report should explain separately mounted media storage."""
from types import SimpleNamespace

from bot.utils import os_utils
from bot.workers.handlers import media_tools


def test_telegram_disk_shows_each_distinct_media_volume(monkeypatch):
    gib = 1024**3
    devices = {".": 1, "downloads": 2, "downloads/.prefetch": 2, "encode": 3}
    usage = {".": (100, 60, 40), "downloads": (10, 2, 8), "encode": (10, 9.75, .25)}
    calls = []

    def stat(path):
        if path not in devices:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_dev=devices[path])

    def disk_usage(path):
        calls.append(path)
        total, used, free = usage[path]
        return SimpleNamespace(total=int(total*gib), used=int(used*gib), free=int(free*gib))

    monkeypatch.setattr(os_utils, "os", SimpleNamespace(stat=stat))
    monkeypatch.setattr(os_utils, "shutil", SimpleNamespace(disk_usage=disk_usage))
    monkeypatch.setattr(media_tools, "get_disk_guard_status", lambda: {
        "total_bytes": 100*gib, "used_bytes": 60*gib, "free_bytes": 40*gib,
        "used_pct": 60., "free_gb": 40., "min_free_gb": 2., "ok": True,
        "folders": {},
    })
    monkeypatch.setattr(media_tools, "_dir_size_bytes", lambda _: 0)
    monkeypatch.setattr(media_tools, "_has_active_encode", lambda: False)

    text, _ = media_tools._build_disk_view()
    assert "Workspace Guard:" in text
    assert "Separate storage volumes" in text
    assert "Downloads / Prefetch" in text
    assert "Encode" in text and "0.25 GiB free" in text
    assert calls == ["downloads", "encode"]
