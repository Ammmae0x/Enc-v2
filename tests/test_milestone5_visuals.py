"""Tests for Milestone 5: Storyboard strips, auto-tags, Wrapped PNG report, and strict CSP UI."""

from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from bot.config import _bot
from bot.utils import intel_settings, storyboard, wrapped_report
from bot.web.server import create_app

SECRET = "m5-test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def test_milestone5_defaults_safe_off():
    assert intel_settings.DEFAULTS["storyboard_enabled"] is False
    assert intel_settings.DEFAULTS["wrapped_report_enabled"] is False


def test_storyboard_auto_tags_and_strip_cache():
    storyboard.reset_memory()
    rec = {
        "name": "movie_4k_hdr.mkv",
        "input_bytes": 1_000_000_000,
        "output_bytes": 300_000_000,
        "height": 2160,
        "hdr": True,
        "media_seconds": 100,
        "encode_seconds": 300,
        "remuxed": True,
        "adaptive_mode": "auto",
    }
    auto = storyboard.compute_auto_tags(rec)
    assert set(auto) == {"#huge-saving", "#hdr", "#4k", "#slow", "#remuxed", "#adaptive"}

    with patch("bot.utils.local_db_utils._commit", return_value=True):
        manual = storyboard.set_manual_tags("hist_abc", ["Favorites", "#keep"])
        assert manual == ["#favorites", "#keep"]
    combined = storyboard.tags_for_record("hist_abc", rec)
    assert "#favorites" in combined and "#huge-saving" in combined

    frames = [Image.new("RGB", (64, 36), (10 * i, 40, 80)) for i in range(4)]
    jpeg = storyboard.compose_strip_jpeg(frames, tile_w=120, tile_h=68)
    assert jpeg.startswith(b"\xff\xd8")
    storyboard.cache_strip("hist_abc", jpeg)
    assert storyboard.get_cached_strip("hist_abc") == jpeg
    storyboard.reset_memory()


def test_wrapped_stats_and_png_card():
    records = [
        {
            "name": "ep01.mkv",
            "codec": "libx265",
            "preset": "hevc_bal",
            "input_bytes": 1_000_000_000,
            "output_bytes": 400_000_000,
            "media_seconds": 1200,
            "encode_seconds": 600,
            "timestamp": 1_700_000_000,
        }
    ]
    stats = wrapped_report.build_wrapped_stats("weekly", records=records, now_ts=1_700_000_100)
    assert stats["jobs_count"] == 1
    assert stats["saved_pct"] == pytest.approx(60.0, abs=0.1)
    assert stats["best_preset"]["name"] == "hevc_bal"
    assert stats["avg_speed_x"] == 2.0

    png = wrapped_report.render_wrapped_card_png(stats)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_wrapped_and_storyboard_api_endpoints(monkeypatch):
    monkeypatch.setattr(_bot, "storyboard_enabled", False, raising=False)
    async with TestClient(TestServer(create_app(SECRET))) as client:
        # Storyboard returns 404 when disabled (zero overhead)
        assert (await client.get("/api/history/storyboard/abcd1234", headers=AUTH)).status == 404

        monkeypatch.setattr(_bot, "storyboard_enabled", True, raising=False)
        sb_res = await client.get("/api/history/storyboard/abcd1234", headers=AUTH)
        assert sb_res.status == 200 and sb_res.content_type == "image/jpeg"

        w_json = await (await client.get("/api/wrapped?period=monthly", headers=AUTH)).json()
        assert w_json["period"] == "monthly"
        w_png = await client.get("/api/wrapped.png?period=weekly", headers=AUTH)
        assert w_png.status == 200 and w_png.content_type == "image/png"
        assert (await w_png.read()).startswith(b"\x89PNG")

        tags_res = await (await client.get("/api/history/tags", headers=AUTH)).json()
        assert tags_res["ok"] is True


def test_wrapped_ignores_unusable_samples_and_reports_actual_growth():
    now = 1_800_000_000.0
    common = {"timestamp": now - 10, "codec": "hevc", "preset": "standard"}
    rows = [
        {**common, "name": "growth", "input_bytes": 100 * 1024**2,
         "output_bytes": 150 * 1024**2, "media_seconds": 100, "encode_seconds": 50},
        {**common, "name": "reduction", "input_bytes": 100 * 1024**2,
         "output_bytes": 70 * 1024**2, "media_seconds": 100, "encode_seconds": 1, "remuxed": True},
        {**common, "name": "unknown", "input_bytes": "N/A", "output_bytes": 10,
         "media_seconds": "invalid", "encode_seconds": "inf"},
        {**common, "timestamp": None, "input_bytes": 200 * 1024**2, "output_bytes": 1},
        {**common, "timestamp": now + 1, "input_bytes": 200 * 1024**2, "output_bytes": 1},
        {**common, "timestamp": now - 8 * 86400, "input_bytes": 200 * 1024**2, "output_bytes": 1},
        {**common, "status": "failed", "input_bytes": 200 * 1024**2, "output_bytes": 1},
    ]
    stats = wrapped_report.build_wrapped_stats("weekly", records=rows, now_ts=now)
    assert stats["jobs_count"] == 3
    assert stats["measured_size_jobs"] == 2
    assert stats["saved_pct"] == -10.0
    assert stats["saved_gb"] < 0
    assert stats["avg_speed_x"] == 2.0
    assert stats["top_saving"]["name"] == "reduction"
    assert wrapped_report.render_wrapped_card_png(stats).startswith(b"\x89PNG")


def test_wrapped_unknown_sizes_do_not_invent_a_saving_percentage():
    now = 1_800_000_000.0
    stats = wrapped_report.build_wrapped_stats(
        "weekly", records=[{"timestamp": now, "input_bytes": 100, "output_bytes": None}], now_ts=now,
    )
    assert stats["jobs_count"] == 1
    assert stats["measured_size_jobs"] == 0
    assert stats["saved_pct"] is None
    assert stats["saved_gb"] is None
    assert stats["top_saving"] is None
    assert wrapped_report.render_wrapped_card_png(stats).startswith(b"\x89PNG")


def test_wrapped_growth_label_uses_bytes_even_when_percentage_rounds_to_zero():
    now = 1_800_000_000.0
    stats = wrapped_report.build_wrapped_stats("weekly", records=[
        {"timestamp": now, "input_bytes": 1_000_000_000, "output_bytes": 1_000_000_001},
    ], now_ts=now)
    assert stats["saved_bytes"] == -1
    assert stats["saved_pct"] == 0.0
    assert wrapped_report._storage_label(stats)[0] == "STORAGE GROWTH"
    assert stats["top_saving"] is None


def test_history_reports_wrapped_opt_in_live_setting(monkeypatch):
    from bot.config import _bot
    from bot.web import ops

    monkeypatch.setattr(ops.history_utils, "dashboard_history_snapshot", lambda: {"records": []})
    monkeypatch.setattr(_bot, "wrapped_report_enabled", False, raising=False)
    assert ops.history_snapshot({}, ("name",))["wrapped_report_enabled"] is False
    monkeypatch.setattr(_bot, "wrapped_report_enabled", True, raising=False)
    assert ops.history_snapshot({}, ("name",))["wrapped_report_enabled"] is True


async def test_wrapped_web_image_can_hide_filename_without_mutating_stats(monkeypatch):
    stats = {"period": "weekly", "top_saving": {"name": "Synthetic clip", "saved_bytes": 5}}
    monkeypatch.setattr(wrapped_report, "build_wrapped_stats", lambda _period: stats)
    captured = []

    def render(report):
        captured.append(report)
        return b"synthetic image"

    monkeypatch.setattr(wrapped_report, "render_wrapped_card_png", render)
    async with TestClient(TestServer(create_app(SECRET))) as client:
        assert (await client.get("/api/wrapped.png?hide_filename=1", headers=AUTH)).status == 200
        assert (await client.get("/api/wrapped.png", headers=AUTH)).status == 200

    assert captured[0]["top_saving"]["name"] == "File name hidden"
    assert captured[0]["top_saving"]["saved_bytes"] == 5
    assert captured[1]["top_saving"]["name"] == "Synthetic clip"
    assert stats["top_saving"]["name"] == "Synthetic clip"


def test_storyboard_tiles_fit_portrait_and_wide_frames_without_stretching():
    from io import BytesIO
    from PIL import Image

    portrait = Image.new("RGB", (40, 80), (245, 10, 10))
    wide = Image.new("RGB", (160, 40), (10, 240, 10))
    frame = Image.open(BytesIO(storyboard.compose_strip_jpeg([portrait, wide], tile_w=160, tile_h=90)))
    assert frame.size == (320, 90)
    # The center of each tile shows its input; padding preserves full geometry.
    assert frame.getpixel((80, 45))[0] > 200
    assert max(frame.getpixel((8, 45))) < 65
    assert frame.getpixel((240, 45))[1] > 200
    assert max(frame.getpixel((240, 8))) < 65
