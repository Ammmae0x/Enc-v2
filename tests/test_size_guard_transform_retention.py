"""Adaptive CRF and post-encode fallback must retain requested media edits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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


@pytest.mark.parametrize("stage", ["ENCODED", "MUXED", "UPLOADED_TG", "UPLOADED_TURBO"])
def test_legacy_resumed_output_is_not_replaced_without_edit_provenance(tmp_path, stage):
    source = tmp_path / "source.mkv"
    output = tmp_path / "encoded.mkv"
    source.write_bytes(b"s" * 128)
    output.write_bytes(b"o" * 256)
    ctx = _ctx(
        policies={"size_guard_policy": "upload_original"},
        resume=SimpleNamespace(stage=stage, output=str(output), delivered=set()),
    )
    assert worker._size_guard_policy(ctx) == "warn"
    result = worker.tc.evaluate_larger_output_policy(
        source.stat().st_size, output.stat().st_size, policy=worker._size_guard_policy(ctx),
        dl_path=str(source), out_path=str(output),
    )
    assert result["triggered"] and not result["use_original"]
    ctx.policies["size_guard_policy"] = "prefer_smaller_remux"
    assert worker._size_guard_policy(ctx) == "warn"
    ctx.policies["size_guard_policy"] = "keep_encoded"
    assert worker._size_guard_policy(ctx) == "keep_encoded"


def test_download_only_checkpoint_does_not_change_explicit_fallback():
    ctx = _ctx(
        policies={"size_guard_policy": "upload_original"},
        resume=SimpleNamespace(stage="DOWNLOADED", output=None, delivered=set()),
    )
    assert worker._size_guard_policy(ctx) == "upload_original"


def test_checkpoint_recheck_refreshes_identity_and_receipts():
    old = {"stage": "ENCODED", "out_path": "old.mkv", "uploaded_targets": ["turbo"]}
    latest = {"stage": "MUXED", "out_path": "new.mkv", "uploaded_targets": ["Telegram", ""]}
    ctx = _ctx(resume=SimpleNamespace(stage="ENCODED", output="old.mkv", delivered={"turbo"}), _ckpt=old)
    worker._refresh_resume_checkpoint(ctx, latest)
    assert ctx._ckpt is latest
    assert ctx.resume.stage == "MUXED"
    assert ctx.resume.output == "new.mkv"
    assert ctx.resume.delivered == {"telegram"}


@pytest.mark.parametrize("flags,profile,expected", [
    (["-vf", "crop=160:90"], {}, True),
    (["-vf=drawbox=x=0:y=0:w=50:h=50:color=black:t=fill"], {}, True),
    (["-vf:0", "subtitles=private.srt"], {}, True),
    (["-vf", "hflip"], {}, True),
    (["-vf", "scale=320:180;drawbox=x=0:y=0:w=10:h=10"], {}, True),
    (["-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4"], {}, False),
    (["-map", "0:v:0", "-map", "0:a:1"], {}, True),
    (["-map", "0:v:0", "-map", "0:2"], {}, True),
    (["-map", "0:v:0"], {"audio_streams": [{}]}, True),
    (["-map", "0:v:0"], {"audio_streams": []}, False),
    (["-map", "0:V:0?", "-map", "0:a?"], {"video_streams": [{}], "audio_streams": [{}]}, False),
    (["-map", "0:V:0?", "-map", "0:a?"], {"subtitle_streams": [{}]}, True),
    (["-map", "0:V:0?", "-map", "0:a?"], {"video_streams": [{}, {}]}, True),
    (["-map", "0:v", "-map", "0:v:0", "-map", "0:a?"], {}, True),
    (["-map", "0"], {"audio_streams": [{}, {}]}, False),
    ([], {"audio_streams": [{}, {}]}, True),
    ([], {"streams": [{"codec_type": "attachment"}]}, True),
])
def test_custom_video_filters_and_stream_selection_are_not_substituted(flags, profile, expected):
    ctx = _ctx(
        policies={"size_guard_policy": "upload_original"},
        cmd="ffmpeg -i source.mkv -c:v libx265 -crf 26 out.mkv",
        _src_meta=profile,
    )
    command = ["ffmpeg", "-i", "source.mkv", *flags, "-c:v", "libx265", "-crf", "26", "out.mkv"]
    assert worker._size_guard_policy(ctx, command) == ("warn" if expected else "upload_original")


@pytest.mark.parametrize("flags,decisions,expected", [
    (["-map_metadata", "-1"], {}, False),
    (["-map_chapters=-1"], {}, False),
    (["-metadata", "comment="], {}, False),
    (["-vf", "yadif"], {}, False),
    ([], {"av1_trial_choice": "av1"}, False),
    ([], {"av1_trial_choice": "hevc"}, False),
    (["-vf", "scale=320:180,hqdn3d=1:1:2:2"], {}, True),
    ([], {}, True),
])
async def test_projected_original_requires_finalized_media_policy(tmp_path, monkeypatch, flags, decisions, expected):
    source = tmp_path / "source.mkv"
    encoded = tmp_path / "encoded.mkv"
    source.write_bytes(b"source fixture")
    encoded.write_bytes(b"larger fixture")
    ctx = _ctx(
        policies={"size_guard_policy": "upload_original"}, decisions=decisions,
        dl=str(source), out=str(encoded), name="fixture", _set=1,
        _pass_idx=0, _tpl_hash="fixture", queue_id=(1, 2), kept_original_path=False,
    )
    monkeypatch.setattr(worker.tc.einfo, "current", None, raising=False)
    monkeypatch.setattr(worker.tc, "mux_file", str(tmp_path / "missing-mux"), raising=False)
    finalized = ["ffmpeg", "-i", str(source), *flags, "-c:v", "libx265", "-crf", "26", str(encoded)]
    recorder = Mock()
    committed = await worker._commit_adaptive_original(ctx, finalized, "projected bloat", recorder)
    assert committed is expected
    assert ctx.kept_original_path is expected
    assert ctx.out == str(source if expected else encoded)
    assert encoded.read_bytes() == b"larger fixture"
    if expected:
        recorder.assert_called_once()
        assert recorder.call_args.args == ((1, 2), "ENCODED")
        assert recorder.call_args.kwargs["out_path"] == str(source)
    else:
        recorder.assert_not_called()


async def test_no_preflight_reuse_proposal_never_commits():
    recorder = Mock()
    assert not await worker._commit_adaptive_original(_ctx(), [], None, recorder)
    recorder.assert_not_called()


async def test_pending_mux_recipe_prevents_preflight_source_reuse(tmp_path, monkeypatch):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"source")
    mux = tmp_path / "pending-mux"
    mux.write_text("-c copy", encoding="utf-8")
    ctx = _ctx(policies={"size_guard_policy": "upload_original"}, dl=str(source), out="encoded.mkv")
    monkeypatch.setattr(worker.tc, "mux_file", str(mux), raising=False)
    recorder = Mock()
    assert not await worker._commit_adaptive_original(ctx, ctx.nani, "projected bloat", recorder)
    assert ctx.out == "encoded.mkv"
    recorder.assert_not_called()
