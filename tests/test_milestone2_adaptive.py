"""Tests for Milestone 2: Convex-hull selector and self-calibrating adaptive brain."""

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import conf
from bot.utils import adaptive_brain, convex_hull, intel_settings
from bot.web.server import create_app
from tests.dashboard_client import dashboard_post

SECRET = "m2-test-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}


def test_milestone2_defaults_safe_off():
    assert intel_settings.DEFAULTS["adaptive_per_title_mode"] == "off"
    assert intel_settings.validate("adaptive_per_title_mode", "recommend") == "recommend"
    assert intel_settings.validate("adaptive_per_title_mode", "auto") == "auto"
    assert intel_settings.validate("adaptive_min_ssim_floor", 0.94) == 0.94
    assert intel_settings.validate("adaptive_probe_slices", 3) == 3


def test_convex_hull_pareto_and_content_profiles():
    # Screencast resists downscaling stronger than film_grain
    chosen_screen, hull_screen = convex_hull.evaluate_hull_candidates(
        src_height=1080,
        src_kbps=4000,
        codec="libx264",
        content_class="screencast",
        ssim_floor=0.95,
    )
    assert any(p.on_hull for p in hull_screen)
    assert chosen_screen.est_ssim >= 0.95

    # Explicit measured Pareto frontier drops dominated points
    measured = [
        {"height": 720, "crf": 24, "kbps": 900, "ssim": 0.945},
        {"height": 1080, "crf": 28, "kbps": 1100, "ssim": 0.935},  # dominated
        {"height": 1080, "crf": 22, "kbps": 1800, "ssim": 0.968},
    ]
    chosen, hull = convex_hull.evaluate_hull_candidates(
        src_height=1080,
        content_class="anime",
        ssim_floor=0.94,
        measured_points=measured,
    )
    assert chosen.height == 720
    on_hull_kbps = [p.est_kbps for p in hull if p.on_hull]
    assert 1100.0 not in on_hull_kbps

    # HDR flag forces hdr_10bit class
    assert convex_hull.normalize_content_class("live_action", is_hdr=True) == "hdr_10bit"


def test_adaptive_brain_off_noop_priors_and_calibration_loop(monkeypatch):
    adaptive_brain.reset_memory()
    monkeypatch.setattr(conf, "adaptive_per_title_mode", "off", raising=False)
    assert (
        adaptive_brain.decide(
            name="movie.mkv",
            input_bytes=500 * 1024 * 1024,
            duration_seconds=3600,
            height=1080,
        )
        is None
    )

    records = [
        {
            "name": f"ep{i}.mkv",
            "codec": "libx265",
            "height": 1080,
            "category": "anime",
            "preset": "medium",
            "input_bytes": 400 * 1024 * 1024,
            "output_bytes": 120 * 1024 * 1024,
            "crf": 24,
        }
        for i in range(4)
    ]
    priors = adaptive_brain.load_historical_priors(records)
    key = adaptive_brain.bucket_key("libx265", "mkv", "1080p", "anime", "medium")
    assert priors[key]["count"] == 4
    assert priors[key]["avg_ratio"] == pytest.approx(0.3, abs=0.01)

    d1 = adaptive_brain.decide(
        name="ep99.mkv",
        input_bytes=400 * 1024 * 1024,
        duration_seconds=1440,
        height=1080,
        codec="libx265",
        preset="medium",
        content_class="anime",
        records=records,
        mode="recommend",
    )
    assert d1 is not None
    assert d1.recommended_crf > 0
    assert d1.predicted_output_mb > 0
    assert d1.confidence >= 0.6
    assert "prior_n=4" in d1.reason_summary

    # Calibration loop adjusts future prediction toward observed output
    delta = adaptive_brain.record_actual_outcome(d1, int(d1.predicted_output_mb * 1.4 * 1_048_576))
    assert delta["delta_mb"] > 0
    assert delta["updated_bias"] > 1.0

    d2 = adaptive_brain.decide(
        name="ep100.mkv",
        input_bytes=400 * 1024 * 1024,
        duration_seconds=1440,
        height=1080,
        codec="libx265",
        preset="medium",
        content_class="anime",
        records=records,
        mode="auto",
    )
    assert d2 is not None
    assert d2.predicted_output_mb > d1.predicted_output_mb
    snap = adaptive_brain.calibration_snapshot()
    assert snap["total_samples"] == 1
    assert snap["accuracy_pct"] is not None
    adaptive_brain.reset_memory()


@pytest.mark.asyncio
async def test_adaptive_api_endpoints():
    adaptive_brain.reset_memory()
    async with TestClient(TestServer(create_app(SECRET))) as client:
        snap = await (await client.get("/api/adaptive", headers=AUTH)).json()
        assert snap["mode"] == "off" and snap["enabled"] is False
        res = await dashboard_post(client,
            "/api/adaptive/decide",
            headers={**AUTH, "Content-Type": "application/json"},
            json={
                "name": "show_s01e01.mkv",
                "input_bytes": 600_000_000,
                "duration_seconds": 1440,
                "height": 1080,
                "codec": "libx265",
                "content_class": "anime",
                "mode": "recommend",
            },
        )
        assert res.status == 200
        body = await res.json()
        assert body["ok"] is True
        assert body["decision"]["content_class"] == "anime"
        assert body["decision"]["hull_points"]
