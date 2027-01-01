"""Integration regressions for source selection, late fallback and trial hold."""
from contextlib import asynccontextmanager
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.utils import telemetry
from bot.utils.av1_trial import (
    TRIAL_CADENCE_NAME,
    TRIAL_CADENCE_TEMPLATE,
    TRIAL_FLOOR,
    TRIAL_LOW_WORKERS_NAME,
    TRIAL_LOW_WORKERS_TEMPLATE,
    TRIAL_NAME,
    TRIAL_TEMPLATE,
)
from bot.utils.preset_utils import BUILTIN_PRESETS
from bot.workers.auto import transcode_encode_exec as execution
from bot.workers.downloaders import dl_helpers


HD = {"width": 1920, "height": 1080, "vcodec": "h264", "pix_fmt": "yuv420p",
      "bit_depth": 8, "fps": 30.0, "rotation": 0, "is_hdr": False}


def ctx(name=TRIAL_NAME, template=TRIAL_TEMPLATE):
    return SimpleNamespace(_job_preset_name=name, nani=template, _pre_cmd=template,
                           decisions={}, _qmeta_job={}, resume_without_message=False,
                           dl="neutral.mkv", queue_id="q", is_batch=False)


def argv():
    return shlex.split(TRIAL_TEMPLATE.format("neutral.mkv", "out.mkv"))


@pytest.mark.asyncio
@pytest.mark.parametrize("source,ladder,eligible,detail", [(HD, False, True, None),
    (dict(HD, vcodec="hevc"), False, False, "codec"),
    (dict(HD, r_frame_rate="60/1", avg_frame_rate="30/1"), False, False, "nominal_frame_rate"),
    (dict(HD, video_streams=[{"codec_type": "video", "field_order": "tb"}]), False, False, "field_order"),
    (None, False, False, "profile_unavailable"), (HD, True, False, "ladder")])
async def test_source_selection_before_encode(source, ladder, eligible, detail, monkeypatch):
    info = Mock()
    monkeypatch.setattr(execution.tc.LOGS, "info", info)
    job = ctx()
    job._pre_cmd = None
    job._qmeta_job = {"ladder": [720, 480]} if ladder else {}
    probe = AsyncMock(return_value=source)
    await execution._select_vmaf_trial_template(job, probe)
    assert job.decisions["av1_trial_choice"] == ("av1" if eligible else "hevc")
    assert job.nani == (TRIAL_TEMPLATE if eligible else BUILTIN_PRESETS["hevc720_railway"]["command"])
    assert job._pre_cmd == (None if eligible else job.nani)
    if ladder:
        probe.assert_not_awaited()
    if eligible:
        info.assert_not_called()
    elif detail == "nominal_frame_rate":
        info.assert_called_once_with(
            "[av1_trial] Using HEVC reference; source is not qualified for the SVT trial"
            " | reason=%s | average_rate_class=%s | nominal_rate_class=%s",
            detail, "fps30", "fps60",
        )
    else:
        info.assert_called_once_with("[av1_trial] Using HEVC reference; source is not qualified for the SVT trial | reason=%s", detail)


@pytest.mark.asyncio
async def test_custom_preset_is_not_reinterpreted():
    modified = TRIAL_TEMPLATE.replace("43", "42")
    job = ctx(template=modified)
    probe = AsyncMock(side_effect=AssertionError("not a trial"))
    await execution._select_vmaf_trial_template(job, probe)
    assert job.nani == modified and "av1_trial_choice" not in job.decisions
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_final_recipe_guard_and_governor(monkeypatch):
    job = ctx()
    job.decisions["av1_trial_choice"] = "av1"
    governor = Mock(side_effect=lambda cmd, **kwargs: (cmd, None))
    monkeypatch.setattr(execution.tc, "apply_cgroup_tune", governor)
    exact = argv()
    assert await execution._ensure_vmaf_trial_command(job, exact, HD) == exact
    governor.assert_not_called()
    changed = argv()
    changed[-2:-2] = ["-g", "120"]
    result = await execution._ensure_vmaf_trial_command(job, changed, HD)
    assert result[result.index("-c:v") + 1] == "libx265"
    assert result[result.index("-g") + 1] == "120"
    assert job.decisions["av1_trial_choice"] == "hevc"
    governor.assert_called_once()


@pytest.mark.asyncio
async def test_unknown_final_recipe_never_launches(monkeypatch):
    job = ctx()
    job.decisions["av1_trial_choice"] = "av1"
    deferred = AsyncMock()
    monkeypatch.setattr(execution, "_defer_measured_av1", deferred)
    changed = argv()
    changed[-2:-2] = ["-map", "0:V:0"]
    assert await execution._ensure_vmaf_trial_command(job, changed, HD) is None
    deferred.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,template", [(TRIAL_NAME, TRIAL_TEMPLATE),
    (TRIAL_LOW_WORKERS_NAME, TRIAL_LOW_WORKERS_TEMPLATE)])
async def test_trial_prefetch_hold_even_with_initial_headroom(monkeypatch, name, template):
    job = ctx(name=name, template=template)
    command = shlex.split(template.format("neutral.mkv", "out.mkv"))
    job.decisions["av1_trial_choice"] = "av1"
    samples = []
    def memory(**kwargs):
        samples.append(kwargs)
        return {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
                "effective_limit_bytes": 1024**3, "available_bytes": TRIAL_FLOOR + 1024**2}
    held = []
    @asynccontextmanager
    async def hold(qid):
        held.append(qid)
        try:
            yield
        finally:
            held.pop()
    monkeypatch.setattr(telemetry, "read_container_memory", memory)
    monkeypatch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
    monkeypatch.setattr(dl_helpers, "hold_background_prefetch", hold)
    info = Mock()
    monkeypatch.setattr(execution.tc.LOGS, "info", info)
    async with execution._admit_measured_av1(job, command, HD) as admitted:
        assert admitted == command and held == ["q"]
        assert job.decisions["av1_trial_memory"] == {
            "available_bytes": TRIAL_FLOOR + 1024**2,
            "required_bytes": TRIAL_FLOOR,
            "prefetch_held": True,
        }
    assert not held and len(samples) == 2
    info.assert_called_once_with(
        "[av1_trial] Admitted | available_mib=%d required_mib=%d prefetch=held",
        577, 576,
    )

@pytest.mark.asyncio
@pytest.mark.parametrize("name,eligible", [(TRIAL_NAME, True), (TRIAL_NAME, False), ("hevc720_railway", False)])
async def test_early_selection_before_decisions_initialized(name, eligible):
    job = ctx(name=name)
    job.decisions = None
    probe = AsyncMock(return_value=HD if eligible else None)
    choice = await execution._select_vmaf_trial_template(job, probe)
    assert job.decisions is None
    if name != TRIAL_NAME:
        assert choice == {}
        probe.assert_not_awaited()
    else:
        assert choice["av1_trial_choice"] == ("av1" if eligible else "hevc")
        assert job.nani == (TRIAL_TEMPLATE if eligible else BUILTIN_PRESETS["hevc720_railway"]["command"])


@pytest.mark.asyncio
@pytest.mark.parametrize("name,template", [(TRIAL_NAME, TRIAL_TEMPLATE),
    (TRIAL_LOW_WORKERS_NAME, TRIAL_LOW_WORKERS_TEMPLATE)])
async def test_trial_low_headroom_clears_stale_admission(monkeypatch, name, template):
    job = ctx(name=name, template=template)
    command = shlex.split(template.format("neutral.mkv", "out.mkv"))
    job.decisions.update(av1_trial_choice="av1", av1_trial_memory={"available_bytes": TRIAL_FLOOR})
    calls = []

    def memory(**kwargs):
        calls.append(kwargs)
        return {"source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
                "effective_limit_bytes": 1024**3,
                "available_bytes": TRIAL_FLOOR + 1 if len(calls) == 1 else TRIAL_FLOOR - 1}

    @asynccontextmanager
    async def hold(_qid):
        yield

    deferred = AsyncMock()
    monkeypatch.setattr(execution, "_defer_measured_av1", deferred)
    monkeypatch.setattr(telemetry, "read_container_memory", memory)
    monkeypatch.setattr(execution.tc, "_bot", SimpleNamespace(shutting_down=False, auto_cgroup_tune=True))
    monkeypatch.setattr(dl_helpers, "hold_background_prefetch", hold)
    info = Mock()
    monkeypatch.setattr(execution.tc.LOGS, "info", info)
    async with execution._admit_measured_av1(job, command, HD) as admitted:
        assert admitted is None and "av1_trial_memory" not in job.decisions
    deferred.assert_awaited_once_with(job, TRIAL_FLOOR - 1, TRIAL_FLOOR)
    info.assert_not_called()

def test_real_profile_parser_preserves_raw_interlaced_field_order():
    from bot.utils.av1_trial import source_qualifies, trial_source_rejection_detail
    from bot.utils.media_profile import parse_ffprobe_payload

    for order in ("tb", "progressive"):
        payload = {
            "format": {"duration": "4.0"},
            "streams": [{
                "codec_type": "video", "index": 0, "codec_name": "h264",
                "width": 1920, "height": 1080, "pix_fmt": "yuv420p",
                "avg_frame_rate": "30/1", "r_frame_rate": "30/1",
                "field_order": order, "disposition": {"attached_pic": 0},
            }],
        }
        profile = parse_ffprobe_payload(payload, "neutral.mkv")
        assert profile["video_streams"][0]["field_order"] == order
        assert source_qualifies(profile) == (order == "progressive")
        if order == "tb":
            assert trial_source_rejection_detail(profile) == "field_order"


@pytest.mark.asyncio
@pytest.mark.parametrize("source,ladder,eligible", [(HD, False, True),
    (dict(HD, r_frame_rate="60/1", avg_frame_rate="30/1"), False, False),
    (dict(HD, video_streams=[{"field_order": "tb"}]), False, False),
    (dict(HD, vcodec="hevc"), False, False), (HD, True, False)])
async def test_low_workers_variant_source_selection(source, ladder, eligible):
    assert BUILTIN_PRESETS[TRIAL_LOW_WORKERS_NAME]["command"] == TRIAL_LOW_WORKERS_TEMPLATE
    assert BUILTIN_PRESETS[TRIAL_NAME]["command"] == TRIAL_TEMPLATE
    job = ctx(name=TRIAL_LOW_WORKERS_NAME, template=TRIAL_LOW_WORKERS_TEMPLATE)
    job._qmeta_job = {"ladder": [720, 480]} if ladder else {}
    await execution._select_vmaf_trial_template(job, AsyncMock(return_value=source))
    assert job.decisions["av1_trial_choice"] == ("av1" if eligible else "hevc")
    assert job.nani == (TRIAL_LOW_WORKERS_TEMPLATE if eligible else BUILTIN_PRESETS["hevc720_railway"]["command"])


@pytest.mark.asyncio
async def test_low_workers_variant_final_guard(monkeypatch):
    job = ctx(name=TRIAL_LOW_WORKERS_NAME, template=TRIAL_LOW_WORKERS_TEMPLATE)
    job.decisions["av1_trial_choice"] = "av1"
    exact = shlex.split(TRIAL_LOW_WORKERS_TEMPLATE.format("neutral.mkv", "out.mkv"))
    governor = Mock(side_effect=lambda cmd, **kwargs: (cmd, None))
    monkeypatch.setattr(execution.tc, "apply_cgroup_tune", governor)
    assert await execution._ensure_vmaf_trial_command(job, exact, HD) == exact
    governor.assert_not_called()
    changed = exact.copy()
    changed[changed.index("-filter_threads") + 1] = "2"
    result = await execution._ensure_vmaf_trial_command(job, changed, HD)
    assert result[result.index("-c:v") + 1] == "libx265"
    assert job.decisions["av1_trial_choice"] == "hevc"
    governor.assert_called_once()


def test_low_workers_variant_survives_balanced_cgroup_bounds(monkeypatch):
    from bot.utils import encode_ram_governor
    from bot.utils.av1_admission import measured_scaled_av1_floor
    from bot.workers.encoders.encode_cmd import apply_cgroup_tune

    monkeypatch.setattr(encode_ram_governor, "cooldown", lambda: False)
    mib = 1024**2
    memory = {
        "source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
        "effective_limit_bytes": 1024 * mib, "available_bytes": 600 * mib,
        "pct": 41.0, "stat": {"anon": 300 * mib, "file": 80 * mib},
        "psi": {"some": {"avg10": 0.0}, "full": {"avg10": 0.0}},
    }

    def tuned(template):
        command = shlex.split(template.format("neutral.mkv", "out.mkv"))
        result, _ = apply_cgroup_tune(
            command, src_width=1920, src_height=1080, src_codec="h264",
            src_fps=30.0, pix_fmt="yuv420p", bit_depth=8, memory=memory,
            cgroup_mem_bytes=1024 * mib, cgroup_vcpus=2.0,
        )
        return result

    low = tuned(TRIAL_LOW_WORKERS_TEMPLATE)
    assert low[low.index("-threads:v") + 1] == "1"
    assert low[low.index("-filter_threads") + 1] == "1"
    assert measured_scaled_av1_floor(low, HD) == TRIAL_FLOOR

    # At this budget the original command is constrained to a mixed pair;
    # do not newly qualify that unmeasured combination.
    original = tuned(TRIAL_TEMPLATE)
    assert original[original.index("-threads:v") + 1] == "2"
    assert original[original.index("-filter_threads") + 1] == "1"
    assert measured_scaled_av1_floor(original, HD) is None


@pytest.mark.asyncio
async def test_cadence_variant_uses_scoped_profile_or_reference(monkeypatch):
    profile = dict(HD, format={"format_name": "matroska,webm"},
                   video_streams=[{"time_base": "1/1000", "field_order": "progressive"}],
                   r_frame_rate="30/1", avg_frame_rate="30/1")
    assert BUILTIN_PRESETS[TRIAL_CADENCE_NAME]["command"] == TRIAL_CADENCE_TEMPLATE
    job = ctx(name=TRIAL_CADENCE_NAME, template=TRIAL_CADENCE_TEMPLATE)
    assert await execution._select_vmaf_trial_template(job, AsyncMock(return_value=profile)) == {"av1_trial_choice": "av1"}
    assert job.nani == TRIAL_CADENCE_TEMPLATE
    exact = shlex.split(TRIAL_CADENCE_TEMPLATE.format("neutral.mkv", "out.mkv"))
    assert await execution._ensure_vmaf_trial_command(job, exact, profile) == exact
    logger = Mock()
    monkeypatch.setattr(execution.tc.LOGS, "info", logger)
    job = ctx(name=TRIAL_CADENCE_NAME, template=TRIAL_CADENCE_TEMPLATE)
    decision = await execution._select_vmaf_trial_template(job, AsyncMock(return_value=HD))
    assert decision["av1_trial_choice"] == "hevc"
    assert logger.call_args.args[-1] == "cadence_scope"


@pytest.mark.asyncio
async def test_geometry_rejection_reports_only_coarse_class(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(execution.tc.LOGS, "info", logger)
    job = ctx()
    source = dict(HD, width=1280, height=720, fps=30.0, r_frame_rate="60000/1001", path="private-source-path")
    decision = await execution._select_vmaf_trial_template(job, AsyncMock(return_value=source))
    assert decision == {"av1_trial_choice": "hevc", "av1_trial_fallback": "source_not_qualified",
                        "av1_trial_rejection": "geometry"}
    assert job.decisions == decision
    args = logger.call_args.args
    assert args[-5:] == ("geometry", "landscape_720_or_less", "up_to_720", "nominal_above_30", "h264_8bit")
    assert "private-source" not in str(args)
    assert "1280" not in str(args) and "60000/1001" not in str(args)


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "expected"), [
    (dict(HD, fps=25.0, r_frame_rate="25/1"), ("frame_rate", "fps25", "fps25")),
    (dict(HD, fps=24_000 / 1001, r_frame_rate="24000/1001"), ("frame_rate", "fps23_976", "fps23_976")),
    (dict(HD, fps=60.0, r_frame_rate="60/1"), ("frame_rate", "fps60", "fps60")),
    (dict(HD, fps=30.0, r_frame_rate="60000/1001"), ("nominal_frame_rate", "fps30", "fps59_94")),
    (dict(HD, fps=float("nan"), r_frame_rate="private-marker"), ("frame_rate", "unknown", "unknown")),
])
async def test_rate_rejection_reports_safe_research_buckets(monkeypatch, source, expected):
    logger = Mock()
    monkeypatch.setattr(execution.tc.LOGS, "info", logger)
    job = ctx()
    decision = await execution._select_vmaf_trial_template(job, AsyncMock(return_value=source))
    assert decision["av1_trial_choice"] == "hevc"
    assert logger.call_args.args[-3:] == expected
    assert "private-marker" not in str(logger.call_args)
    assert "/" not in str(logger.call_args.args[-2:])
