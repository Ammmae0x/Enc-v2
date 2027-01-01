"""Adaptive CRF and post-encode fallback must retain requested media edits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import target_size
from bot.workers.auto import transcode_encode_exec as worker


def _ctx(policies=None, decisions=None, meta=None, cmd=None, **attrs):
    values = {
        "policies": policies or {}, "decisions": decisions or {}, "_qmeta_job": meta or {},
        "nani": cmd or "ffmpeg -i source.mkv -c:v libx265 -crf 26 out.mkv",
        "resume": SimpleNamespace(delivered=set()),
    }
    values.update(attrs)
    return SimpleNamespace(**values)


@pytest.mark.parametrize("ctx,protected", [
    (_ctx(), False),
    (_ctx(cmd="ffmpeg -i source.mkv -an out.mkv"), True),
    (_ctx(cmd="ffmpeg -i source.mkv -sn out.mkv"), True),
    (_ctx(decisions={"auto_sub_attempt": {"mode": "soft", "status": "planned"}}), True),
    (_ctx(policies={"studio_auto_sub_mode": "soft"}), True),
    (_ctx(decisions={"audio_selected": True}), True),
    (_ctx(meta={"audio_map": []}), True),
    (_ctx(watermark_note="applied"), True),
    (_ctx(hdr_note="applied"), True),
    (_ctx(resume=SimpleNamespace(delivered={"telegram"})), True),
    (_ctx(decisions={"source_substitution_blocked": True}), True),
    (_ctx(cmd="ffmpeg -i source.mkv -filter:a:0 loudnorm out.mkv"), True),
    (_ctx(cmd="ffmpeg -i source.mkv -t 4 out.mkv"), True),
    (_ctx(cmd="ffmpeg -i source.mkv -c:v libx265 -crf 26 out.mkv"), False),
])
def test_size_guard_protects_explicit_edits(ctx, protected, monkeypatch):
    monkeypatch.setattr(worker.tc._bot, "larger_output_policy", "upload_original", raising=False)
    assert worker._size_guard_preserves_transformations(ctx) is protected
    for policy in ("legacy", "upload_original", "prefer_smaller_remux", "warn_only", "keep_encoded"):
        ctx.policies["size_guard_policy"] = policy
        effective = "upload_original" if policy == "legacy" else policy
        expected = "warn" if protected and effective in ("upload_original", "prefer_smaller_remux") else effective
        assert worker._size_guard_policy(ctx) == expected


def test_actual_command_protects_edits_not_in_original_template():
    ctx = _ctx(policies={"size_guard_policy": "upload_original"})
    assert worker._size_guard_policy(ctx) == "upload_original"
    command = ["ffmpeg", "-i", "source.mkv", "-an", "-c:v", "libx265", "-crf", "26", "out.mkv"]
    assert worker._size_guard_policy(ctx, command) == "warn"


@pytest.mark.parametrize("settings,expected", [
    ({}, "skip_original"),
    ({"studio_auto_sub_mode": "soft"}, "nudge"),
    ({"size_guard_policy": "keep_encoded"}, "nudge"),
    ({"size_guard_policy": "warn_only"}, "nudge"),
])
async def test_preflight_does_not_skip_requested_transform(monkeypatch, tmp_path, settings, expected):
    monkeypatch.setattr(worker.tc._bot, "larger_output_policy", "upload_original", raising=False)
    probes = AsyncMock(return_value=600_000)
    monkeypatch.setattr(target_size, "_run_probe_slices", probes)
    ctx = _ctx(policies=settings)
    result = await target_size.evaluate_adaptive_crf(
        "source.mkv", ctx.nani, 10_000_000, 240, str(tmp_path),
        mode="nudge_or_skip", larger_output_policy=worker._size_guard_policy(ctx, ctx.nani),
        meta={"duration": 240, "has_video": True, "has_audio": False},
    )
    assert result["action"] == expected
    probes.assert_awaited_once()
