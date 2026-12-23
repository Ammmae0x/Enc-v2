"""Regression tests for configurable history retention, daily_history rollup, lifetime metadata, and CSV export."""

from __future__ import annotations

import csv
import io
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import Config, _bot
from bot.utils import history_utils
from bot.utils.time_utils import get_display_tz
from bot.web import api, ops
from bot.web.server import create_app

SECRET = "history-export-test-token"
AUTH = {"Authorization": "Bearer " + SECRET}


@pytest.fixture
async def client():
    async with TestClient(TestServer(create_app(SECRET))) as c:
        yield c


def test_max_history_records_default_and_env_clamping(monkeypatch):
    assert history_utils.DEFAULT_MAX_HISTORY_RECORDS == 2000
    assert history_utils.MAX_HISTORY_RECORDS == 2000
    assert history_utils.get_max_history_records() == 2000

    cases = [
        (None, 2000),
        ("", 2000),
        ("   ", 2000),
        ("invalid", 2000),
        ("2000.5", 2000),
        (True, 2000),
        ("-50", 200),
        ("0", 200),
        ("199", 200),
        ("200", 200),
        ("3500", 3500),
        ("10000", 10000),
        ("25000", 10000),
    ]
    for raw, expected in cases:
        assert history_utils.resolve_max_history_records(raw) == expected, f"raw={raw!r}"

    for env_val, expected in (
        ("50", 200),
        ("4096", 4096),
        ("99999", 10000),
        ("not-a-number", 2000),
    ):
        monkeypatch.setenv("MAX_HISTORY_RECORDS", env_val)
        assert Config().MAX_HISTORY_RECORDS == expected

    monkeypatch.delenv("MAX_HISTORY_RECORDS", raising=False)
    assert Config().MAX_HISTORY_RECORDS == 2000


async def test_retention_above_200_and_daily_history_rollover(monkeypatch):
    orig_hist = _bot.encode_history
    saved_snapshots: list[dict] = []

    async def fake_save(snap, store):
        assert store == "history"
        saved_snapshots.append(snap)
        return True

    monkeypatch.setattr(history_utils, "save2db2", fake_save)
    try:
        # 1. Default cap (2000) retains >200 records instead of slicing at 200.
        await history_utils.clear_encode_history()
        tz = get_display_tz()
        today_dt = datetime.now(tz).replace(hour=12, minute=0, second=0, microsecond=0)
        monkeypatch.setattr(history_utils.time, "time", lambda: today_dt.timestamp())
        for i in range(250):
            await history_utils.record_encode_history(
                name=f"clip_{i}.mkv",
                input_bytes=1000,
                output_bytes=400,
                elapsed_s=1.0,
                preset="fast720",
                codec="libx264",
            )
        assert len(_bot.encode_history["records"]) == 250
        assert _bot.encode_history["total_jobs"] == 250
        today_key = today_dt.date().isoformat()
        assert _bot.encode_history["daily_history"][today_key] == {
            "jobs": 250,
            "input_bytes": 250_000,
            "output_bytes": 100_000,
        }
        assert _bot.encode_history["daily"]["jobs"] == 250

        # Snapshot passed to persistence must be structurally detached from live state.
        prev_snap = saved_snapshots[-1]
        prev_rec_len = len(prev_snap["records"])
        prev_day_jobs = prev_snap["daily_history"][today_key]["jobs"]
        await history_utils.record_encode_history(
            name="clip_detached.mkv",
            input_bytes=2000,
            output_bytes=1000,
            elapsed_s=1.0,
            file_unique_id="UID_DETACH",
        )
        assert len(prev_snap["records"]) == prev_rec_len
        assert prev_snap["daily_history"][today_key]["jobs"] == prev_day_jobs
        assert "UID_DETACH" not in prev_snap["seen_unique_ids"]

        # 2. When records roll past the retention cap across days, daily_history preserves accuracy.
        monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 200)
        await history_utils.clear_encode_history()
        day1_dt = today_dt - timedelta(days=2)
        day1_key = day1_dt.date().isoformat()

        monkeypatch.setattr(history_utils.time, "time", lambda: day1_dt.timestamp())
        for i in range(120):
            await history_utils.record_encode_history(
                name=f"d1_{i}.mkv",
                input_bytes=10_000,
                output_bytes=4_000,
                elapsed_s=1.0,
            )

        monkeypatch.setattr(history_utils.time, "time", lambda: today_dt.timestamp())
        for i in range(210):
            await history_utils.record_encode_history(
                name=f"d2_{i}.mkv",
                input_bytes=20_000,
                output_bytes=5_000,
                elapsed_s=1.0,
            )

        hist = _bot.encode_history
        assert len(hist["records"]) == 200
        assert hist["total_jobs"] == 330
        assert hist["daily_history"][day1_key] == {
            "jobs": 120,
            "input_bytes": 1_200_000,
            "output_bytes": 480_000,
        }
        assert hist["daily_history"][today_key] == {
            "jobs": 210,
            "input_bytes": 4_200_000,
            "output_bytes": 1_050_000,
        }

        series = ops.daily_series(
            hist["records"],
            hist.get("daily"),
            daily_history=hist.get("daily_history"),
            days=14,
        )
        by_date = {row["date"]: row for row in series}
        assert by_date[day1_key]["jobs"] == 120
        assert by_date[day1_key]["saved_bytes"] == 720_000
        assert by_date[today_key]["jobs"] == 210
        assert by_date[today_key]["saved_bytes"] == 3_150_000

        today_info = ops.today_summary(
            hist["records"], hist.get("daily"), daily_history=hist.get("daily_history")
        )
        assert today_info["jobs"] == 210
        assert today_info["saved_bytes"] == 3_150_000

        ov = api.overview()
        assert ov["today"]["jobs"] == 210
        assert ov["daily"][-1]["jobs"] == 210
        assert ov["daily"][-3]["jobs"] == 120
    finally:
        _bot.encode_history = orig_hist


def test_daily_history_90_day_pruning_and_legacy_backfill():
    orig_hist = _bot.encode_history
    try:
        tz = get_display_tz()
        ref_dt = datetime(2026, 12, 20, 12, 0, 0, tzinfo=tz)
        ref_ts = ref_dt.timestamp()
        d_today = ref_dt.date().isoformat()
        d_89 = (ref_dt.date() - timedelta(days=89)).isoformat()
        d_90 = (ref_dt.date() - timedelta(days=90)).isoformat()
        d_120 = (ref_dt.date() - timedelta(days=120)).isoformat()

        _bot.encode_history = {
            "total_jobs": 10,
            "records": [],
            "daily_history": {
                d_today: {"jobs": 2, "input_bytes": 1000, "output_bytes": 500},
                d_89: {"jobs": 3, "input_bytes": 3000, "output_bytes": 1000},
                d_90: {"jobs": 4, "input_bytes": 4000, "output_bytes": 1000},
                d_120: {"jobs": 5, "input_bytes": 5000, "output_bytes": 1000},
                "not-a-date": {"jobs": 9, "input_bytes": 9, "output_bytes": 1},
                d_89[:7]: "invalid",
            },
        }
        hist = history_utils.ensure_history_dict(now_ts=ref_ts)
        assert set(hist["daily_history"]) == {d_today, d_89}

        # Legacy snapshot without daily_history backfills from records + legacy daily totals.
        d_prev = (ref_dt.date() - timedelta(days=3)).isoformat()
        d_prev_ts = (ref_dt - timedelta(days=3)).timestamp()
        today_mid = ref_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        _bot.encode_history = {
            "total_jobs": 250,
            "total_input_bytes": 100_000,
            "total_output_bytes": 40_000,
            "daily": {
                "midnight": today_mid,
                "input_bytes": 50_000,
                "output_bytes": 20_000,
            },
            "records": [
                {"name": "old.mkv", "input_bytes": 10_000, "output_bytes": 4_000, "timestamp": d_prev_ts},
                {"name": "today.mkv", "input_bytes": 10_000, "output_bytes": 3_000, "timestamp": ref_ts - 60},
                {"name": "too_old.mkv", "input_bytes": 1_000, "output_bytes": 500, "timestamp": (ref_dt - timedelta(days=100)).timestamp()},
            ],
        }
        hist = history_utils.ensure_history_dict(now_ts=ref_ts)
        assert set(hist["daily_history"]) == {d_today, d_prev}
        assert hist["daily_history"][d_prev] == {"jobs": 1, "input_bytes": 10_000, "output_bytes": 4_000}
        assert hist["daily_history"][d_today]["input_bytes"] == 50_000
        assert hist["daily_history"][d_today]["output_bytes"] == 20_000
        assert hist["daily_history"][d_today]["jobs"] == 1

        # Empty daily_history dict (e.g. legacy snapshot merged via dict.update) still backfills.
        _bot.encode_history = {
            "total_jobs": 1,
            "daily_history": {},
            "records": [
                {"name": "today.mkv", "input_bytes": 8_000, "output_bytes": 2_000, "timestamp": ref_ts},
            ],
        }
        hist = history_utils.ensure_history_dict(now_ts=ref_ts)
        assert hist["daily_history"][d_today] == {"jobs": 1, "input_bytes": 8_000, "output_bytes": 2_000}
    finally:
        _bot.encode_history = orig_hist


async def test_history_snapshot_lifetime_summary_and_daily(client, monkeypatch):
    tz = get_display_tz()
    now_dt = datetime.now(tz).replace(hour=12, minute=0, second=0, microsecond=0)
    now_ts = now_dt.timestamp()
    rolled_day = (now_dt.date() - timedelta(days=5)).isoformat()

    records = []
    for i in range(60):
        is_hevc = i < 40
        records.append(
            {
                "name": f"ep_{i:02d}.mkv",
                "preset": "hevc720_railway" if is_hevc else "fast720",
                "codec": "libx265" if is_hevc else "libx264",
                "category": "anime" if is_hevc else "movie",
                "input_bytes": 1_000_000_000 if is_hevc else 2_000_000_000,
                "output_bytes": 400_000_000 if is_hevc else 1_200_000_000,
                "saved_pct": 60.0 if is_hevc else 40.0,
                "ssim": 0.97 if is_hevc else 0.95,
                "encode_seconds": 100.0,
                "media_seconds": 200.0,
                "remuxed": i == 0,
                "fallback": i == 1,
                "timestamp": now_ts - i * 10,
            }
        )

    monkeypatch.setattr(
        _bot,
        "encode_history",
        {
            "total_jobs": 2500,
            "total_input_bytes": 250_000_000_000,
            "total_output_bytes": 100_000_000_000,
            "total_elapsed_s": 50000.0,
            "records": records,
            "daily_history": {
                rolled_day: {
                    "jobs": 150,
                    "input_bytes": 15_000_000_000,
                    "output_bytes": 5_000_000_000,
                },
                now_dt.date().isoformat(): {
                    "jobs": 60,
                    "input_bytes": 80_000_000_000,
                    "output_bytes": 40_000_000_000,
                },
            },
        },
    )

    resp = await client.get("/api/history?preset=hevc720_railway", headers=AUTH)
    assert resp.status == 200
    data = await resp.json()
    assert data["total"] == 40
    assert len(data["items"]) == 40
    assert data["summary"]["total_jobs"] == 40
    assert data["summary"]["total_input_bytes"] == 40_000_000_000
    assert data["summary"]["total_output_bytes"] == 16_000_000_000
    assert data["summary"]["total_saved_bytes"] == 24_000_000_000
    assert data["summary"]["remux_count"] == 1
    assert data["summary"]["fallback_count"] == 1
    assert data["summary"]["avg_ssim"] == pytest.approx(0.97, abs=0.001)

    assert data["lifetime"] == {
        "total_jobs": 2500,
        "total_input_bytes": 250_000_000_000,
        "total_output_bytes": 100_000_000_000,
        "total_saved_bytes": 150_000_000_000,
        "retained_records": 60,
        "max_records": history_utils.get_max_history_records(),
    }

    by_date = {row["date"]: row for row in data["daily"]}
    assert by_date[rolled_day]["jobs"] == 150
    assert by_date[rolled_day]["saved_gb"] == pytest.approx(10.0, abs=0.01)
    assert by_date[now_dt.date().isoformat()]["jobs"] == 60

    # Minimal legacy dict without top-level totals still returns coherent lifetime stats.
    monkeypatch.setattr(_bot, "encode_history", {"records": records[:2]})
    legacy = await (await client.get("/api/history", headers=AUTH)).json()
    assert legacy["lifetime"]["total_jobs"] == 2
    assert legacy["lifetime"]["retained_records"] == 2
    assert legacy["lifetime"]["total_input_bytes"] == 2_000_000_000
    assert legacy["lifetime"]["total_output_bytes"] == 800_000_000
    assert legacy["lifetime"]["total_saved_bytes"] == 1_200_000_000


async def test_history_export_csv_all_filtered_rows_and_formula_safety(client, monkeypatch):
    now = time.time()
    dangerous_names = [
        "=SUM(1,2)",
        "+cmd|' /C calc'!A0",
        "-1+1",
        "@IMPORTXML()",
        "\tleading_tab.mkv",
        "\rleading_cr.mkv",
        'quote,"comma".mkv',
    ]
    records = []
    for i in range(120):
        name = dangerous_names[i] if i < len(dangerous_names) else f"Anime_EP_{i:03d}.mkv"
        records.append(
            {
                "name": name,
                "preset": "hevc720_railway",
                "codec": "libx265",
                "category": "anime",
                "input_bytes": 1_000_000 + i * 1000,
                "output_bytes": 1_052_000 if i == 0 else 500_000 + i * 500,
                "saved_pct": -5.2 if i == 0 else 50.0,
                "ssim": 0.96,
                "encode_seconds": 30.0,
                "media_seconds": 60.0,
                "remuxed": i % 2 == 0,
                "fallback": False,
                "timestamp": now - i,
            }
        )
    for i in range(15):
        records.append(
            {
                "name": f"Movie_{i:02d}.mkv",
                "preset": "fast720",
                "codec": "libx264",
                "category": "movie",
                "input_bytes": 5_000_000,
                "output_bytes": 2_500_000,
                "saved_pct": 50.0,
                "timestamp": now - i,
            }
        )
    monkeypatch.setattr(_bot, "encode_history", {"records": records})

    # Unauthenticated request is rejected.
    unauth = await client.get("/api/history/export")
    assert unauth.status == 401

    # Paginated JSON endpoint still serves 50 rows on page 1.
    page1 = await (
        await client.get("/api/history?preset=hevc720_railway&page=1", headers=AUTH)
    ).json()
    assert page1["total"] == 120
    assert len(page1["items"]) == 50

    # Export endpoint ignores page=1 and returns ALL 120 filtered rows sorted by size desc.
    exp = await client.get(
        "/api/history/export?preset=hevc720_railway&codec=libx265&category=anime&sort=size&page=1",
        headers=AUTH,
    )
    assert exp.status == 200
    assert exp.headers["Content-Type"].startswith("text/csv")
    assert exp.headers["Content-Disposition"].startswith('attachment; filename="enc-v2-history-')
    assert exp.headers["X-Export-Count"] == "120"
    assert exp.headers["X-Content-Type-Options"] == "nosniff"
    assert exp.headers["Cache-Control"] == "no-store"

    body = await exp.text()
    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == 120
    assert int(rows[0]["input_bytes"]) == 1_000_000 + 119 * 1000
    assert int(rows[-1]["input_bytes"]) == 1_000_000

    by_in = {int(r["input_bytes"]): r for r in rows}
    assert by_in[1_000_000]["name"] == "'=SUM(1,2)"
    assert by_in[1_000_000]["saved_pct"] == "-5.2"
    assert by_in[1_001_000]["name"] == "'+cmd|' /C calc'!A0"
    assert by_in[1_002_000]["name"] == "'-1+1"
    assert by_in[1_003_000]["name"] == "'@IMPORTXML()"
    assert by_in[1_004_000]["name"] == "'\tleading_tab.mkv"
    assert by_in[1_005_000]["name"] == "'\rleading_cr.mkv"
    assert by_in[1_006_000]["name"] == 'quote,"comma".mkv'
    assert by_in[1_000_000]["remuxed"] == "true"
    assert by_in[1_001_000]["remuxed"] == "false"

    # Search filter applies identically to export.
    q_exp = await client.get("/api/history/export?q=Anime_EP_11", headers=AUTH)
    assert q_exp.headers["X-Export-Count"] == "10"
    q_rows = list(csv.DictReader(io.StringIO(await q_exp.text())))
    assert len(q_rows) == 10


async def test_clear_encode_history_resets_daily_history(monkeypatch):
    monkeypatch.setattr(history_utils, "save2db2", AsyncMock(return_value=True))
    orig_hist = _bot.encode_history
    try:
        _bot.encode_history = {
            "total_jobs": 5,
            "daily_history": {"2026-12-20": {"jobs": 5, "input_bytes": 500, "output_bytes": 200}},
            "records": [{"name": "a.mkv", "input_bytes": 500, "output_bytes": 200, "timestamp": time.time()}],
        }
        await history_utils.clear_encode_history()
        assert _bot.encode_history["daily_history"] == {}
        assert _bot.encode_history["records"] == []
        assert _bot.encode_history["total_jobs"] == 0
    finally:
        _bot.encode_history = orig_hist


def test_legacy_history_backfills_before_applying_retention_limit(monkeypatch):
    tz = get_display_tz()
    now = datetime(2026, 12, 20, 12, tzinfo=tz)
    yesterday = now - timedelta(days=1)
    older = {
        "name": "large.mkv",
        "timestamp": yesterday.timestamp(),
        "input_bytes": 1000,
        "output_bytes": 100,
    }
    recent = {
        "name": "small.mkv",
        "timestamp": now.timestamp(),
        "input_bytes": 100,
        "output_bytes": 50,
    }
    monkeypatch.setattr(history_utils, "MAX_HISTORY_RECORDS", 1)
    monkeypatch.setattr(
        _bot,
        "encode_history",
        {
            "total_jobs": 2,
            "total_input_bytes": 1100,
            "total_output_bytes": 150,
            "records": [older, recent],
        },
    )

    for _ in range(2):
        history = history_utils.ensure_history_dict(now_ts=now.timestamp())
        assert history["records"] == [recent]
        assert history["daily_history"] == {
            yesterday.date().isoformat(): {"jobs": 1, "input_bytes": 1000, "output_bytes": 100},
            now.date().isoformat(): {"jobs": 1, "input_bytes": 100, "output_bytes": 50},
        }
        lifetime = history["lifetime_records"]
        assert lifetime["lifetime_jobs"] == 2
        assert lifetime["best_savings_pct"]["name"] == "large.mkv"
        assert lifetime["best_savings_bytes"]["value"] == 900
        assert lifetime["largest_input_bytes"]["value"] == 1000
