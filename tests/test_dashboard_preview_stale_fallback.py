"""A transient frame extraction failure must not blank a new Live viewer."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
import pytest

from bot.web import media


@pytest.fixture
def preview_fixture(monkeypatch, tmp_path):
    source = tmp_path / "fixture.mkv"
    source.write_bytes(b"synthetic")
    clock = SimpleNamespace(now=100.0, sec=1.9)
    enc = SimpleNamespace(
        dashboard_preview_id="attempt-a",
        _input_file=str(source),
        _progress_state=SimpleNamespace(get_processed_seconds=lambda: clock.sec),
    )
    monkeypatch.setattr(media, "get_all_active_encoders", lambda: [enc])
    monkeypatch.setattr(media, "preview_cache", None)
    monkeypatch.setattr(media, "frame_lock", asyncio.Lock())
    monkeypatch.setattr(media, "time", SimpleNamespace(monotonic=lambda: clock.now))
    frame = AsyncMock(return_value=b"jpeg-1")
    monkeypatch.setattr(media, "frame", frame)
    return source, clock, enc, frame


@pytest.mark.parametrize("error_type", [web.HTTPGatewayTimeout, web.HTTPNotFound])
async def test_new_viewer_receives_last_good_frame_then_recovers(preview_fixture, error_type):
    _, clock, enc, frame = preview_fixture
    req = SimpleNamespace(query={"preview_id": enc.dashboard_preview_id})
    first = await media.preview(req)
    assert first.body == b"jpeg-1"
    assert first.headers.get("X-Frame-Stale") is None
    clock.now += 10
    clock.sec = 3.5
    frame.side_effect = error_type()
    retry = await media.preview(req)
    assert retry.body == first.body
    assert retry.headers["X-Frame-Seconds"] == "1"
    assert retry.headers["X-Frame-Stale"] == "1"
    assert float(retry.headers["X-Frame-Age-Seconds"]) == pytest.approx(10)
    # Do not extend the cache lifetime, claim a newer timestamp or suppress retry.
    assert frame.await_count == 2
    clock.now += 4
    clock.sec = 4.3
    frame.side_effect = None
    frame.return_value = b"jpeg-4"
    recovered = await media.preview(req)
    assert recovered.body == b"jpeg-4"
    assert recovered.headers["X-Frame-Seconds"] == "4"
    assert recovered.headers.get("X-Frame-Stale") is None


@pytest.mark.parametrize("change", ["rewind", "expired", "replacement", "new_attempt"])
async def test_stale_fallback_never_reuses_wrong_or_expired_frame(preview_fixture, change):
    source, clock, enc, frame = preview_fixture
    req = SimpleNamespace(query={"preview_id": enc.dashboard_preview_id})
    await media.preview(req)
    clock.now += 10
    clock.sec = 3.5
    if change == "rewind":
        clock.sec = 0.0
    elif change == "expired":
        clock.now += 120
    elif change == "replacement":
        source.write_bytes(b"changed file")
    else:
        enc.dashboard_preview_id = "attempt-b"
        req.query["preview_id"] = "attempt-b"
    frame.side_effect = web.HTTPGatewayTimeout()
    with pytest.raises(web.HTTPGatewayTimeout):
        await media.preview(req)


async def test_source_replacement_during_failure_reports_conflict(preview_fixture):
    source, clock, enc, frame = preview_fixture
    req = SimpleNamespace(query={"preview_id": enc.dashboard_preview_id})
    await media.preview(req)
    clock.now += 10
    clock.sec = 3.5

    async def fail(*_):
        source.write_bytes(b"replacement")
        raise web.HTTPGatewayTimeout()

    frame.side_effect = fail
    with pytest.raises(web.HTTPConflict):
        await media.preview(req)


def test_renderer_labels_last_good_frame_without_claiming_freshness():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/live_preview_stale_frame_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )
