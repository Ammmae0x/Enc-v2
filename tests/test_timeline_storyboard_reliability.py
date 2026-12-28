"""Synthetic dashboard report failures must be recoverable and explicit."""
import asyncio
import json
import math
import threading

from aiohttp.test_utils import TestClient, TestServer

from bot.config import _bot
from bot.utils import job_timeline, storyboard
from bot.web.server import create_app

AUTH = {"Authorization": "Bearer synthetic-report-test"}


def _invalid_constant(value):
    raise ValueError(value)


async def test_timeline_json_keeps_valid_rows_when_old_metrics_are_nonfinite(monkeypatch):
    job_timeline.reset_memory()
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    raw = [
        {"job_id": "fixture", "meta": {"crf": float("nan"), "history_id": "abcdef"},
         "events": [{"stage": "encoded", "avg_fps": float("inf"), "duration_ms": 1000}]},
        {"job_id": "good", "meta": {}, "events": [{"stage": "queued", "ts": 1}]},
    ]
    monkeypatch.setattr("bot.utils.media_report_store.read_media_store", lambda *_: (True, raw))
    try:
        async with TestClient(TestServer(create_app("synthetic-report-test"))) as client:
            response = await client.get("/api/timelines", headers=AUTH)
            assert response.status == 200
            payload = json.loads(await response.text(), parse_constant=_invalid_constant)
            rows = {row["job_id"]: row for row in payload["items"]}
            assert rows["fixture"]["meta"]["crf"] is None
            assert rows["fixture"]["events"][0]["avg_fps"] is None
            assert rows["fixture"]["events"][0]["duration_ms"] == 1000
            assert rows["good"]["events"][0]["ts"] == 1
            assert math.isnan(raw[0]["meta"]["crf"])
    finally:
        job_timeline.reset_memory()


async def test_timeline_distinguishes_storage_unavailable_from_missing_job(monkeypatch):
    job_timeline.reset_memory()
    monkeypatch.setattr(_bot, "job_timeline_enabled", True, raising=False)
    failing = True

    def read(*_):
        if failing:
            raise OSError("fixture read failure")
        return True, [{"job_id": "fixture", "events": [], "meta": {}}]

    monkeypatch.setattr("bot.utils.media_report_store.read_media_store", read)
    try:
        async with TestClient(TestServer(create_app("synthetic-report-test"))) as client:
            first = await client.get("/api/timelines?job_id=fixture", headers=AUTH)
            assert (await first.json())["available"] is False
            failing = False
            found = await client.get("/api/timelines?job_id=fixture", headers=AUTH)
            assert (await found.json())["items"][0]["job_id"] == "fixture"
            missing = await client.get("/api/timelines?job_id=missing", headers=AUTH)
            assert (await missing.json())["available"] is True
    finally:
        job_timeline.reset_memory()


async def test_concurrent_storyboard_requests_render_known_id_once(monkeypatch):
    storyboard.reset_memory()
    monkeypatch.setattr(_bot, "storyboard_enabled", True, raising=False)
    monkeypatch.setattr("bot.utils.history_utils.dashboard_history_snapshot",
                        lambda: {"records": [{"history_id": "abcdef"}]})
    calls = []
    started = threading.Event()
    release = threading.Event()
    valid_jpeg = storyboard.generate_placeholder_strip("neutral fixture")

    def slow_render(hid):
        calls.append(hid)
        started.set()
        assert release.wait(5)
        return valid_jpeg

    monkeypatch.setattr(storyboard, "generate_placeholder_strip", slow_render)
    try:
        async with TestClient(TestServer(create_app("synthetic-report-test"))) as client:
            tasks = [asyncio.create_task(client.get("/api/history/storyboard/abcdef", headers=AUTH))
                     for _ in range(6)]
            try:
                assert await asyncio.to_thread(started.wait, 3)
                await asyncio.sleep(.15)
            finally:
                release.set()
            responses = await asyncio.gather(*tasks)
            for response in responses:
                assert response.status == 200 and await response.read() == valid_jpeg
            assert calls == ["abcdef"]
    finally:
        release.set()
        storyboard.reset_memory()


def test_storyboard_preserves_strip_that_arrives_while_placeholder_is_rendering(monkeypatch):
    storyboard.reset_memory()
    real = storyboard.generate_placeholder_strip("neutral cached fixture")
    fallback = storyboard.generate_placeholder_strip("different neutral fixture")

    def render(hid):
        assert storyboard.cache_strip(hid, real)
        return fallback

    monkeypatch.setattr(storyboard, "generate_placeholder_strip", render)
    try:
        assert storyboard.get_or_render_strip("abcdef", is_known=lambda _: True) == real
        assert storyboard.get_cached_strip("abcdef") == real
    finally:
        storyboard.reset_memory()
