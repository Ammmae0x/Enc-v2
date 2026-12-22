"""Cache-ready dashboard telemetry stays separate from active transfer progress."""
from bot.config import _bot
from bot.web import api, progress
from bot.workers.downloaders import dl_helpers


async def test_only_verified_queued_ready_files_are_reported(monkeypatch, tmp_path):
    ready, missing, changed, unrelated, promoting = [(1, i) for i in range(5)]
    manager = dl_helpers.PrefetchManager()
    monkeypatch.setattr(manager, "max_items", lambda: 10)
    monkeypatch.setattr(dl_helpers, "prefetch_manager", manager)
    monkeypatch.setattr(_bot, "queue", {
        ready: ["Ready.mkv"], missing: ["Gone.mkv"],
        changed: ["Changed.mkv"], promoting: ["Promoting.mkv"],
    })
    monkeypatch.setattr(_bot, "queue_meta", {})
    monkeypatch.setattr(api.job_control, "active", None)
    monkeypatch.setattr(api, "get_all_active_encoders", list)
    monkeypatch.setattr(progress, "_samples", {})
    for qid, payload, declared in [
        (ready, b"verified", 8), (missing, None, 8), (changed, b"short", 8),
        (unrelated, b"unrelated", 9), (promoting, b"promote!", 8),
    ]:
        path = tmp_path / f"{qid[1]}.ready"
        if payload is not None:
            path.write_bytes(payload)
        manager.register_ready(qid, str(path), str(tmp_path / f"{qid[1]}.mkv"), declared)
    manager._promoting[promoting] = object()

    view = api.overview()
    assert view["prefetch_ready"] == {"count": 1, "bytes": 8}
    assert view["stages"]["download"] is None  # ready cache is not a running transfer
    snap = await api.snapshot("/api/queue", {})
    rows = {row["name"]: row for row in snap["items"]}
    assert rows["Ready.mkv"]["cached_bytes"] == 8
    assert all(rows[name]["cached_bytes"] is None for name in ["Gone.mkv", "Changed.mkv", "Promoting.mkv"])
    assert str(tmp_path) not in str(view) and str(tmp_path) not in str(snap)
    assert len(manager.ready) == 5, "a dashboard read must not mutate readiness or delete files"
    (tmp_path / f"{ready[1]}.ready").unlink()
    assert api.overview()["prefetch_ready"] == {"count": 0, "bytes": 0}
