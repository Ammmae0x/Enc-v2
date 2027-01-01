"""Expose actual source-scoped AV1 fallback reasons, not preset inference."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import av1_trial
from bot.web import api as web_api
from bot.web import api_overview
from bot.workers.auto import transcode_encode_exec


def _active(decisions, *, matching=True):
    encoder = SimpleNamespace(enc_id="attempt")
    job = SimpleNamespace(_id="attempt" if matching else "other",
                          encode=encoder if matching else object(), decisions=decisions)
    return encoder, SimpleNamespace(stage="encode", job=job)


@pytest.mark.parametrize("reason,expected", [
    ("frame_rate", "frame_rate"), ("codec", "codec"), ("cadence_scope", "cadence_scope"),
    ("https://private.example/secret", None), (["frame_rate"], None), (None, None),
])
def test_fallback_projection_is_fixed_and_attempt_bound(reason, expected):
    enc, owner = _active({"av1_trial_choice": "hevc", "av1_trial_fallback": "source_not_qualified",
                          "av1_trial_rejection": reason})
    result = api_overview._av1_fallback_summary(enc, owner, "libx265")
    assert result == ({"fallback": "source_not_qualified", "reason": expected}
                      if expected else {"fallback": "source_not_qualified"})
    assert api_overview._av1_fallback_summary(enc, owner, "libsvtav1") is None
    assert api_overview._av1_fallback_summary(enc, owner, None) is None
    other, unrelated = _active(owner.job.decisions, matching=False)
    assert api_overview._av1_fallback_summary(other, unrelated, "libx265") is None
    owner.job._id = "stale-attempt"
    assert api_overview._av1_fallback_summary(enc, owner, "libx265") is None
    owner.job._id = "attempt"
    owner.stage = "download"
    assert api_overview._av1_fallback_summary(enc, owner, "libx265") is None


def test_late_and_non_trial_projection():
    for fallback in ("ladder", "late_recipe_not_qualified"):
        enc, owner = _active({"av1_trial_choice": "hevc", "av1_trial_fallback": fallback,
                              "av1_trial_rejection": "frame_rate"})
        assert api_overview._av1_fallback_summary(enc, owner, "libx265") == {"fallback": fallback}
    for decisions in ({}, {"av1_trial_choice": "av1", "av1_trial_fallback": "source_not_qualified"},
                      {"av1_trial_choice": "hevc", "av1_trial_fallback": "other"}):
        enc, owner = _active(decisions)
        assert api_overview._av1_fallback_summary(enc, owner, "libx265") is None


@pytest.mark.asyncio
async def test_selection_retains_fixed_source_reason_and_clears_stale(monkeypatch):
    ctx = SimpleNamespace(_job_preset_name=av1_trial.TRIAL_NAME, nani=av1_trial.TRIAL_TEMPLATE,
                          resume_without_message=False, _qmeta_job={}, decisions={}, dl="source.mp4")
    profile = {"width":1920, "height":1080, "vcodec":"h264", "pix_fmt":"yuv420p",
               "fps":24000/1001, "r_frame_rate":"24000/1001", "avg_frame_rate":"24000/1001"}
    monkeypatch.setattr(av1_trial, "source_qualifies", lambda *_: False)
    choice = await transcode_encode_exec._select_vmaf_trial_template(ctx, AsyncMock(return_value=profile))
    assert choice == {"av1_trial_choice":"hevc", "av1_trial_fallback":"source_not_qualified",
                      "av1_trial_rejection":"frame_rate"}
    assert ctx.decisions == choice and "libx265" in ctx.nani
    ctx.nani = av1_trial.TRIAL_TEMPLATE
    monkeypatch.setattr(av1_trial, "source_qualifies", lambda *_: True)
    choice = await transcode_encode_exec._select_vmaf_trial_template(ctx, AsyncMock(return_value=profile))
    assert choice == ctx.decisions == {"av1_trial_choice":"av1"}
    ctx.nani = "other command"
    ctx.decisions.update(av1_trial_fallback="source_not_qualified", av1_trial_rejection="frame_rate")
    assert await transcode_encode_exec._select_vmaf_trial_template(ctx, AsyncMock()) == {}
    assert ctx.decisions == {}


@pytest.mark.parametrize("scan,expected", [
    ({"status":"unavailable","mode":"thorough","reason":"incomplete","samples":0,"planned":16},
     {"status":"unavailable","mode":"thorough","reason":"incomplete","samples":0,"planned":16}),
    ({"status":"unavailable","mode":"balanced","reason":"incomplete","samples":0,"planned":16},
     {"status":"unavailable","mode":"balanced","reason":"incomplete"}),
    ({"status":"unavailable","mode":"thorough","reason":"no_frames","samples":0,"planned":16},
     {"status":"unavailable","mode":"thorough","reason":"no_frames"}),
    ({"status":"flagged","mode":"thorough","samples":0,"planned":16}, {"status":"flagged","mode":"thorough"}),
])
def test_only_valid_unscored_incomplete_coverage_is_projected(scan, expected):
    enc, current = _active({"nsfw_scan":scan})
    assert web_api._nsfw_scan_summary(enc, current) == expected
