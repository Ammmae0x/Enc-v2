"""Don't apply an uncalibrated H.26x CRF curve to measured AV1 presets."""
import shlex
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.utils import adaptive_brain, autosub_utils, convex_hull, job_timeline, preprocess_studio
from bot.utils.preset_utils import BUILTIN_PRESETS
from bot.web.server import create_app
from bot.workers.auto import transcode_encode_policy
from tests.dashboard_client import dashboard_post


@pytest.mark.parametrize("codec", ["av1", "libsvtav1", "libaom-av1", "librav1e", "av1_nvenc"])
@pytest.mark.parametrize("mode", ["recommend", "auto"])
def test_av1_unmodeled_adaptive_does_not_compute_h26x_crf_prediction(monkeypatch, codec, mode):
    fail = Mock(side_effect=AssertionError("uncalibrated model must not run"))
    monkeypatch.setattr(convex_hull, "evaluate_hull_candidates", fail)
    monkeypatch.setattr(adaptive_brain, "load_historical_priors", fail)
    decision = adaptive_brain.decide(
        name="neutral.mkv", input_bytes=120_000_000, duration_seconds=300,
        height=1080, codec=codec, preset="av1_railway720_fast", mode=mode,
    )
    assert decision is None
    assert "not calibrated" in adaptive_brain.unmodeled_codec_reason(codec)
    fail.assert_not_called()


def test_prior_h26x_model_would_use_crf26_not_measured_av1_crf38():
    point, _ = convex_hull.evaluate_hull_candidates(
        src_height=1080, src_width=1920, src_kbps=4000,
        codec="libsvtav1", content_class="general",
    )
    # The diagnostic demonstrates the legacy numeric mismatch; don't
    # feed this value into the real AV1 preset.
    assert point.crf == 26


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow", [False, True])
async def test_real_worker_keeps_av1_preset_when_adaptive_auto_is_on(monkeypatch, workflow):
    cmd = shlex.split(BUILTIN_PRESETS["av1_railway720_fast"]["command"].format("in.mkv", "out.mkv"))
    decisions = {"adaptive_decision": {"mode": "auto", "recommended_crf": 26}, "adaptive_applied": True}
    if workflow:
        decisions["workflow_adaptive_mode"] = "auto"
    ctx = SimpleNamespace(
        _id="neutral", queue_id=(1, 2), name="neutral.mkv", _job_preset_name="av1_railway720_fast",
        _src_meta=None, dl="in.mkv", out="out.mkv", decisions=decisions, policies={},
        smart_remuxed=False, _qmeta_job=None,
    )
    monkeypatch.setattr(adaptive_brain, "is_enabled", lambda: not workflow)
    monkeypatch.setattr(adaptive_brain, "get_mode", lambda: "auto")
    not_called = Mock(side_effect=AssertionError("unmodeled codec must not reach predictor"))
    monkeypatch.setattr(adaptive_brain, "decide", not_called)
    monkeypatch.setattr(job_timeline, "is_enabled", lambda: True)
    timeline = Mock()
    monkeypatch.setattr(job_timeline, "record_event", timeline)
    monkeypatch.setattr(preprocess_studio, "is_enabled", lambda: False)
    monkeypatch.setattr(autosub_utils, "resolve_effective_auto_sub_mode", lambda *_: "off")
    new = await transcode_encode_policy._apply_media_os_encode_hooks(ctx, cmd, False, False)
    assert new == cmd and new[new.index("-crf") + 1] == "38"
    assert ctx.decisions["adaptive_applied"] is False
    assert "adaptive_decision" not in ctx.decisions
    assert "not calibrated" in ctx.decisions["adaptive_skip_reason"]
    assert any(call.args[1] == "adaptive_decision" and call.kwargs["meta"]["applied"] is False
               for call in timeline.call_args_list)
    not_called.assert_not_called()


@pytest.mark.asyncio
async def test_adaptive_api_explains_unavailable_av1_model():
    secret = "neutral-adaptive-test"
    async with TestClient(TestServer(create_app(secret))) as client:
        res = await dashboard_post(
            client, "/api/adaptive/decide",
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            json={"codec": "libsvtav1", "mode": "recommend", "height": 1080,
                  "input_bytes": 120_000_000, "duration_seconds": 300},
        )
        body = await res.json()
        assert res.status == 200 and body["ok"]
        assert body["decision"] is None
        assert "retain the selected preset" in body["reason"]
