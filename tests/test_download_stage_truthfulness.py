"""Worker diagnostics must distinguish attempted resolution from actual transfer."""
from types import SimpleNamespace

import pytest

from bot.utils import ytdlp_utils, ytdlp_worker


class _ReturningWorker:
    def __init__(self, _opts):
        self.recorded_meta = {}
        self.recorded_formats = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def download(self, _urls):
        return 2


@pytest.fixture
def worker_clock(monkeypatch):
    telemetry = {
        "dl_start_ts": None,
        "resolve_done_ts": None,
        "dl_end_ts": None,
        "extractor": "",
        "last_error": "",
    }
    monkeypatch.setattr(ytdlp_worker, "_worker_telemetry", telemetry)
    ticks = iter((10.0, 12.5))
    monkeypatch.setattr(ytdlp_worker, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    return telemetry


@pytest.mark.parametrize("resolved", [False, True])
def test_nonzero_worker_return_preserves_observed_stage(monkeypatch, worker_clock, resolved):
    events = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda kind, payload: events.append((kind, payload)))

    class Worker(_ReturningWorker):
        def download(self, urls):
            if resolved:
                worker_clock["resolve_done_ts"] = 10.5
            return super().download(urls)

    with pytest.raises(SystemExit):
        ytdlp_worker._run_download(Worker, {"url": "https://example.test/video"})
    kind, payload = events[-1]
    assert kind == "error"
    assert payload["stage"] == ("download" if resolved else "resolve")
    expected = {"resolve_ms": 500.0, "download_ms": 2000.0} if resolved else {"resolve_ms": 2500.0}
    assert payload["stage_timings"] == expected


def test_resolve_exception_does_not_invent_transfer_duration(monkeypatch):
    monkeypatch.setattr(ytdlp_worker, "_worker_telemetry", {
        "dl_start_ts": 10.0, "resolve_done_ts": None, "dl_end_ts": 12.5,
    })
    assert ytdlp_worker._build_worker_stage_timings() == {"resolve_ms": 2500.0}


def test_authorized_nonzero_return_preserves_minimal_error(monkeypatch, worker_clock):
    events = []
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda kind, payload: events.append((kind, payload)))
    with pytest.raises(SystemExit):
        ytdlp_worker._run_download(
            _ReturningWorker, {"url": "https://example.test/video"}, auth_guard=object(),
        )
    assert events == [("error", {"code": "failed", "message": "failed"})]


def test_authorized_success_does_not_emit_detailed_stage_timings(monkeypatch, worker_clock, tmp_path):
    events = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda kind, payload: events.append((kind, payload)))
    (tmp_path / "media.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)

    class Worker(_ReturningWorker):
        def download(self, _urls):
            worker_clock["resolve_done_ts"] = 11.0
            return 0

    ytdlp_worker._run_download(Worker, {"url": "https://example.test/video"}, auth_guard=object())
    assert events[-1][0] == "result"
    assert "stage_timings" not in events[-1][1]


def test_worker_optional_timings_cannot_replace_real_error_with_overflow():
    err = ytdlp_utils._public_worker_error(
        {"category": "rate_limited", "summary": "Rate limited"},
        {"http_status": 429, "stage_timings": {
            "resolve_ms": 12.5, "download_ms": 10**400, "merge_ms": -(10**400),
            "verify_ms": float("inf"), "preflight_ms": True,
        }},
    )
    assert err.http_status == 429
    assert err.stage_timings == {"resolve_ms": 12.5, "download_ms": 86_400_000.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("timings,expected", [
    ({}, "resolve_ms=none download_ms=none"),
    ({"resolve_ms": 0, "download_ms": 1000}, "resolve_ms=0 download_ms=1000"),
])
async def test_success_log_distinguishes_unmeasured_and_zero(monkeypatch, tmp_path, timings, expected):
    from pathlib import Path
    from unittest.mock import AsyncMock, patch

    monkeypatch.setattr(ytdlp_utils, "validate", AsyncMock(return_value=("https://example.test/video", "best")))
    monkeypatch.setattr(ytdlp_utils, "_guard", AsyncMock())
    monkeypatch.setattr(ytdlp_utils, "inspect_local_media", AsyncMock(return_value={"height": 720, "width": 1280}))

    async def spawn_worker(folder, _payload):
        (Path(folder) / "media.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)

    async def authorize(_proc, *, on_progress, on_result, on_error):
        on_result({"files": [{"path": "media.mp4"}], "stage_timings": timings})
        return 0

    monkeypatch.setattr(ytdlp_utils, "_spawn_worker", spawn_worker)
    monkeypatch.setattr(ytdlp_utils, "_authorize", authorize)
    with patch.object(ytdlp_utils.LOGS, "info") as info:
        assert await ytdlp_utils.download("https://example.test/video", tmp_path / "out.mp4")
    logs = [c.args[0] % c.args[1:] for c in info.call_args_list if "download ok" in c.args[0]]
    assert len(logs) == 1
    assert expected in logs[0]
    assert "attempt_ms=" in logs[0]


def test_sequential_download_attempts_do_not_reuse_stage_or_extractor(monkeypatch):
    events = []
    telemetry = {}
    ticks = iter((10.0, 12.5, 20.0, 23.0))
    monkeypatch.setattr(ytdlp_worker, "_worker_telemetry", telemetry)
    monkeypatch.setattr(ytdlp_worker, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(ytdlp_worker, "emit_event", lambda kind, payload: events.append((kind, payload)))

    class ResolvedWorker(_ReturningWorker):
        def download(self, urls):
            telemetry.update(resolve_done_ts=10.5, extractor="first", last_error="stale error")
            return super().download(urls)

    config = {"url": "https://example.test/video"}
    with pytest.raises(SystemExit):
        ytdlp_worker._run_download(ResolvedWorker, config)
    with pytest.raises(SystemExit):
        ytdlp_worker._run_download(_ReturningWorker, config)
    first, second = (payload for kind, payload in events if kind == "error")
    assert first["stage"] == "download"
    assert first["extractor"] == "first"
    assert first["stage_timings"] == {"resolve_ms": 500.0, "download_ms": 2000.0}
    assert second["stage"] == "resolve"
    assert "extractor" not in second
    assert second["stage_timings"] == {"resolve_ms": 3000.0}
    assert telemetry["last_error"] == ""
