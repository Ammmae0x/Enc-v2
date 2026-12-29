"""Measured decoder choices preserve compression and lower CPU/RAM."""
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import encode_ram_state
from bot.workers.encoders.encode_cmd import apply_cgroup_tune


FILTER = "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"


@pytest.fixture(autouse=True)
def no_cooldown(monkeypatch):
    monkeypatch.setattr(encode_ram_state, "_cooldown_until", 0)


@pytest.fixture()
def local_source(tmp_path):
    # Command-transform tests do not decode or acquire this file.
    path = tmp_path / "neutral.mkv"
    path.write_bytes(b"command-transform fixture")
    return str(path)


def _memory():
    limit = 1024**3
    return {
        "source": "cgroup_v2", "explicit_limit": True,
        "effective_limit_bytes": limit, "available_bytes": 700 * 1024**2,
        "pct": 30, "stat": {"anon": limit // 4, "file": limit // 10},
        "psi": {"some": {"avg10": 0.1}, "full": {"avg10": 0}},
    }


def _args(source, *, vf=FILTER, decoder=(), extra=(), codec="libx265", pix="yuv420p10le"):
    return ["ffmpeg", *decoder, "-i", source, *extra, "-vf", vf,
            "-c:v", codec, "-preset", "fast", "-crf", "26", "-pix_fmt", pix,
            "-x265-params", "aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0",
            "output.mkv"]


def _kwargs():
    return dict(src_width=3840, src_height=2160, src_codec="h264", src_fps=24.0,
                pix_fmt="yuv420p", bit_depth=8, cgroup_vcpus=2, memory=_memory())


@pytest.mark.parametrize("fps", [24.0, 25.0, 29.97, 30.0])
@pytest.mark.parametrize("codec", ["h264", "hevc"])
def test_measured_uhd_path_changes_only_injected_decoder_thread(local_source, fps, codec):
    kwargs = dict(_kwargs(), src_fps=fps, src_codec=codec)
    command = _args(local_source)
    result, note = apply_cgroup_tune(command, **kwargs)
    before, after = result[:result.index("-i")], result[result.index("-i") + 2:]
    assert before[before.index("-threads:v") + 1] == "1"
    assert after[after.index("-threads") + 1] == "2"
    assert after[after.index("-filter_threads") + 1] == "1"
    assert "pools=1:frame-threads=1:rc-lookahead=12" in after[after.index("-x265-params") + 1]
    assert "decoder_threads=1" in note
    # Compare every other token to the exact same governor on an unknown source.
    old, _ = apply_cgroup_tune(command, **dict(kwargs, src_codec=""))
    expected = list(old)
    expected[expected.index("-threads:v") + 1] = "1"
    assert result == expected


@pytest.mark.parametrize("override", [
    {"src_codec": ""}, {"src_codec": "av1"}, {"src_fps": 0},
    {"src_fps": 60}, {"src_fps": True}, {"bit_depth": 0}, {"src_fps": float("nan")}, {"src_fps": None},
    {"pix_fmt": "yuv420p10le", "bit_depth": 10},
    {"src_codec": "hevc", "pix_fmt": "yuv420p10le", "bit_depth": 10},
    {"src_codec": "hevc", "src_fps": 60}, {"src_codec": "hevc", "cgroup_vcpus": 4},
    {"src_width": 4096}, {"src_height": 2304}, {"cgroup_vcpus": 4},
])
def test_unknown_or_unmeasured_source_keeps_conservative_decoder(local_source, override):
    result, _ = apply_cgroup_tune(_args(local_source), **dict(_kwargs(), **override))
    assert result[result.index("-threads:v") + 1] == "2"


@pytest.mark.parametrize("options", [
    {"vf": "scale=-2:1080:flags=lanczos,hqdn3d=1.2:1.2:4:4"},
    {"vf": "scale=-2:720:flags=bicubic,hqdn3d=1.2:1.2:4:4"},
    {"vf": FILTER + ",fps=30"},
    {"vf": "scale=-2:720:flags=lanczos"},
    {"extra": ["-s", "1920x1080"]},
    {"decoder": ["-threads:v", "2"]},
    {"decoder": ["-hwaccel", "auto"]},
    {"decoder": ["-c", "h264"]},
    {"decoder": ["-thread_type", "slice"]},
    {"codec": "libx264", "pix": "yuv420p"},
    {"pix": "yuv420p"},
])
@pytest.mark.parametrize("codec", ["h264", "hevc"])
def test_unmeasured_filters_or_explicit_decoder_keep_original_behavior(local_source, options, codec):
    result, _ = apply_cgroup_tune(_args(local_source, **options), **dict(_kwargs(), src_codec=codec))
    assert result[result.index("-threads:v") + 1] == "2"



@pytest.mark.parametrize("src_codec", ["h264", "hevc"])
async def test_final_encoder_policy_propagates_confirmed_source_metadata(monkeypatch, local_source, src_codec):
    from bot.utils import video_intel
    from bot.workers.auto import transcode_encode_policy as policy

    cmd = _args(local_source)
    ctx = SimpleNamespace(
        decisions={}, policies={}, smart_remuxed=False, target_size_note=None,
        hdr_note=None, watermark_note=None, hardsub_note=None, dl=local_source,
        out="output.mkv", name="neutral.mkv",
        _src_meta={"width": 3840, "height": 2160, "vcodec": src_codec,
                   "fps": 24.0, "pix_fmt": "yuv420p", "bit_depth": 8},
    )
    # Restore the temporary facade before the global runtime fixture resets
    # its attributes; no live configuration or optional analysis is needed.
    with monkeypatch.context() as patch:
        patch.setattr(video_intel, "prepare", AsyncMock(return_value=cmd))
        patch.setattr(policy, "_apply_media_os_encode_hooks", AsyncMock(side_effect=lambda ctx, args, *_: args))
        patch.setattr(policy.tc, "_bot", SimpleNamespace(auto_cgroup_tune=True, clean_metadata=False))
        patch.setattr(policy.tc, "apply_cgroup_tune",
                      partial(apply_cgroup_tune, cgroup_vcpus=2, memory=_memory()))
        result = await policy._finalize_media_policy(ctx, cmd, False, False)
    assert result[result.index("-threads:v") + 1] == "1"
    assert ctx.decisions["ram_effective_threads"] == 2
    assert "pools=1:frame-threads=1:rc-lookahead=12" in result[result.index("-x265-params") + 1]


@pytest.mark.parametrize("fps", [24.0, 25.0, 29.97, 30.0])
def test_measured_hd_h264_changes_only_automatic_decoder(local_source, fps):
    kwargs = dict(_kwargs(), src_width=1920, src_height=1080, src_fps=fps)
    command = _args(local_source)
    result, note = apply_cgroup_tune(command, **kwargs)
    baseline, _ = apply_cgroup_tune(command, **dict(kwargs, src_codec=""))
    expected = list(baseline)
    expected[expected.index("-threads:v") + 1] = "1"
    assert result == expected
    assert "decoder_threads=1" in note
    assert "tier=BALANCED" in note
    assert "pools=2:frame-threads=1:rc-lookahead=12" in result[result.index("-x265-params") + 1]


@pytest.mark.parametrize("override", [
    {"src_codec": "hevc"},
    {"src_codec": "av1"},
    {"src_codec": None},
    {"src_fps": 60.0},
    {"src_fps": None},
    {"pix_fmt": "yuv420p10le", "bit_depth": 10},
    {"src_width": 1440},
    {"src_height": 1200},
    {"cgroup_vcpus": 4},
    {"cgroup_mem_bytes": 2 * 1024**3},
    {"memory": dict(_memory(), available_bytes=200 * 1024**2)},
    {"out_width": 1280, "out_height": 720},  # BOOST, not measured BALANCED.
])
def test_hd_unmeasured_source_or_tier_keeps_decoder(local_source, override):
    kwargs = dict(_kwargs(), src_width=1920, src_height=1080) | override
    result, _ = apply_cgroup_tune(_args(local_source), **kwargs)
    assert result[result.index("-threads:v") + 1] == "2"


@pytest.mark.parametrize("command_change", [
    ("-preset", "medium"),
    ("-crf", "28"),
    ("-x265-params", "pools=1:rc-lookahead=12"),
    ("-vf", "scale=-2:720:flags=bicubic,hqdn3d=1.2:1.2:4:4"),
])
def test_hd_unmeasured_encode_settings_keep_decoder(local_source, command_change):
    kwargs = dict(_kwargs(), src_width=1920, src_height=1080)
    command = _args(local_source)
    flag, value = command_change
    command[command.index(flag) + 1] = value
    result, _ = apply_cgroup_tune(command, **kwargs)
    assert result[result.index("-threads:v") + 1] == "2"


@pytest.mark.parametrize("options", [
    {"decoder": ["-threads:v", "2"]},
    {"decoder": ["-thread_type", "slice"]},
    {"decoder": ["-hwaccel", "auto"]},
    {"extra": ["-s", "1920x1080"]},
])
def test_hd_explicit_decoder_or_output_preserved(local_source, options):
    kwargs = dict(_kwargs(), src_width=1920, src_height=1080)
    result, _ = apply_cgroup_tune(_args(local_source, **options), **kwargs)
    assert result[result.index("-threads:v") + 1] == "2"
