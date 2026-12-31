"""Unit and integration tests for smart-encoding guards & settings (G1-G4)."""

from __future__ import annotations

import logging
import os
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import _bot, conf
from bot.utils import media_profile, video_filters
from bot.utils.ui_utils import get_button_data_str
from bot.workers.auto import transcode as transcode_mod
from bot.workers.handlers import settings as settings_mod
from bot.workers.uploaders import coordinator as coord_mod

# ---------------------------------------------------------------------------
# G1: Corrupt VFR / absurd FPS OOM guard
# ---------------------------------------------------------------------------


def test_g1_media_profile_and_corrupt_vfr_detection():
    payload_corrupt = {
        "format": {"duration": "12.0"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1920,
                "height": 1080,
                "r_frame_rate": "90000/7",
                "avg_frame_rate": "0/0",
            }
        ],
    }
    prof = media_profile.parse_ffprobe_payload(payload_corrupt, "broken.mov")
    assert prof["avg_frame_rate"] == "0/0"
    assert prof["r_frame_rate"] == "90000/7"

    trig, r_fps, avg_fps = video_filters.detect_corrupt_vfr_fps(prof)
    assert trig is True
    assert r_fps == pytest.approx(12857.143, abs=0.01)
    assert avg_fps == 0.0

    # High r_fps / avg_fps ratio (>= 4x and r_fps > 60) triggers even under 120fps
    trig_ratio, rr, ar = video_filters.detect_corrupt_vfr_fps(
        {"r_frame_rate": "120000/1001", "avg_frame_rate": "24000/1001"}
    )
    assert trig_ratio is True
    assert rr == pytest.approx(119.88, abs=0.05)
    assert ar == pytest.approx(23.976, abs=0.05)

    # Normal 23.976fps and 60fps clips must NOT trigger
    for r_str, a_str in (("24000/1001", "24000/1001"), ("60/1", "60/1"), ("30/1", "2997/100")):
        ok_trig, _, _ = video_filters.detect_corrupt_vfr_fps({"r_frame_rate": r_str, "avg_frame_rate": a_str})
        assert ok_trig is False


def test_g1_apply_vfr_oom_guard_injection_and_skips(caplog):
    corrupt_zero_avg = {"r_frame_rate": "12857.142", "avg_frame_rate": "0/0"}
    corrupt_good_avg = {"r_frame_rate": "90000/7", "avg_frame_rate": "24000/1001"}
    normal_info = {"r_frame_rate": "24000/1001", "avg_frame_rate": "24000/1001"}

    # List command with existing -vf scale + broken avg_fps -> injects fps=fps=60 and -fps_mode vfr before output
    cmd_list = ["ffmpeg", "-i", "in.mov", "-c:v", "libx265", "-vf", "scale=-2:720", "out.mkv", "-y"]
    with caplog.at_level(logging.WARNING):
        out_cmd, note = video_filters.apply_vfr_oom_guard(cmd_list, corrupt_zero_avg)
    assert note is not None and "VFR guard" in note
    assert isinstance(out_cmd, list)
    assert "-fps_mode" in out_cmd and out_cmd[out_cmd.index("-fps_mode") + 1] == "vfr"
    assert out_cmd.index("-fps_mode") < out_cmd.index("out.mkv")
    assert out_cmd[out_cmd.index("-vf") + 1] == "fps=fps=60,scale=-2:720"
    assert "[vfr_guard] Detected anomalous FPS" in caplog.text

    # String command with valid avg_fps=23.976 -> adds -fps_mode vfr WITHOUT capping to 60fps
    cmd_str = 'ffmpeg -i "in.mkv" -c:v libx264 "out.mkv" -y'
    out_str, note2 = video_filters.apply_vfr_oom_guard(cmd_str, corrupt_good_avg)
    assert note2 is not None and "60fps cap" not in note2
    assert "-fps_mode vfr" in out_str
    assert "fps=fps=60" not in out_str

    # Normal clip stays completely untouched
    same_cmd, same_note = video_filters.apply_vfr_oom_guard(cmd_list, normal_info)
    assert same_note is None and same_cmd == cmd_list

    # Explicit user -fps_mode / -vsync / -r and stream-copy are respected
    for user_cmd in (
        ["ffmpeg", "-i", "in.mov", "-c:v", "libx265", "-fps_mode", "cfr", "out.mkv"],
        ["ffmpeg", "-i", "in.mov", "-c:v", "libx265", "-vsync", "1", "out.mkv"],
        ["ffmpeg", "-i", "in.mov", "-c:v", "libx265", "-r", "30", "out.mkv"],
        ["ffmpeg", "-i", "in.mov", "-c:v", "copy", "out.mkv"],
    ):
        res_cmd, res_note = video_filters.apply_vfr_oom_guard(user_cmd, corrupt_zero_avg)
        assert res_note is None and res_cmd == user_cmd


# ---------------------------------------------------------------------------
# G2: Output-larger-than-input guard & /settings cycle persistence
# ---------------------------------------------------------------------------


def test_g2_evaluate_larger_output_policy_behaviors(tmp_path):
    dl_file = tmp_path / "source.mp4"
    dl_file.write_bytes(b"A" * 1000)
    out_file = tmp_path / "encoded.mkv"
    out_file.write_bytes(b"B" * 1250)

    # Smaller output does not trigger
    ok = transcode_mod.evaluate_larger_output_policy(1000, 750, policy="warn", dl_path=str(dl_file), out_path=str(out_file))
    assert ok == {"triggered": False, "action": "none", "delta_pct": 0.0, "note": None, "use_original": False}

    # Warn policy
    res_warn = transcode_mod.evaluate_larger_output_policy(
        1000, 1250, policy="warn", dl_path=str(dl_file), out_path=str(out_file)
    )
    assert res_warn["triggered"] is True
    assert res_warn["action"] == "warn"
    assert res_warn["use_original"] is False
    assert "Output larger than source (+25.0%)" in res_warn["note"]

    # Upload original policy with valid source within TG ceiling
    res_orig = transcode_mod.evaluate_larger_output_policy(
        1000, 1250, policy="upload_original", dl_path=str(dl_file), out_path=str(out_file), max_upload_bytes=5000
    )
    assert res_orig["triggered"] is True
    assert res_orig["action"] == "upload_original"
    assert res_orig["use_original"] is True
    assert "Kept original" in res_orig["note"] and "+25.0%" in res_orig["note"]

    # Exceeds TG upload limit -> safely falls back to warn without switching path
    res_too_big = transcode_mod.evaluate_larger_output_policy(
        1000, 1250, policy="upload_original", dl_path=str(dl_file), out_path=str(out_file), max_upload_bytes=500
    )
    assert res_too_big["action"] == "warn" and res_too_big["use_original"] is False

    # Missing source file -> falls back to warn
    res_missing = transcode_mod.evaluate_larger_output_policy(
        1000, 1250, policy="upload_original", dl_path=str(tmp_path / "gone.mp4"), out_path=str(out_file)
    )
    assert res_missing["action"] == "warn" and res_missing["use_original"] is False

    # Off policy
    res_off = transcode_mod.evaluate_larger_output_policy(
        1000, 1250, policy="off", dl_path=str(dl_file), out_path=str(out_file)
    )
    assert res_off["triggered"] is True and res_off["action"] == "off" and res_off["note"] is None


def test_g2_settings_panel_cycle_and_persistence_roundtrip(tmp_path, monkeypatch):
    sfile = str(tmp_path / ".settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", sfile)
    orig = settings_mod.snapshot_runtime_settings()
    try:
        _bot.larger_output_policy = "warn"
        conf.LARGER_OUTPUT_POLICY = "warn"

        html, btns = settings_mod.render_settings_panel("guards")
        assert "Larger Output Policy" in html
        flat_cb = [get_button_data_str(b) for row in btns for b in row]
        assert "cfg_stp_largerout_guards" in flat_cb

        # Cycle: warn -> upload_original -> off -> warn
        t1, _, _ = settings_mod.handle_settings_callback_action("cfg_stp_largerout_guards", settings_path=sfile)
        assert _bot.larger_output_policy == "upload_original"
        assert "Upload Original" in t1

        # Simulate restart from saved .settings.json
        _bot.larger_output_policy = "warn"
        conf.LARGER_OUTPUT_POLICY = "warn"
        settings_mod.init_settings_on_startup(path=sfile)
        assert _bot.larger_output_policy == "upload_original"
        assert conf.LARGER_OUTPUT_POLICY == "upload_original"

        # Cycle twice more -> off -> warn
        settings_mod.handle_settings_callback_action("cfg_stp_largerout_guards", settings_path=sfile)
        assert _bot.larger_output_policy == "off"
        settings_mod.handle_settings_callback_action("cfg_stp_largerout_guards", settings_path=sfile)
        assert _bot.larger_output_policy == "warn"

        # Snapshot + apply roundtrip
        snap = settings_mod.snapshot_runtime_settings()
        snap["larger_output_policy"] = "upload_original"
        applied, ignored = settings_mod.apply_settings_dict(snap)
        assert "larger_output_policy" in applied and "larger_output_policy" not in ignored
        assert _bot.larger_output_policy == "upload_original"
    finally:
        settings_mod.apply_settings_dict(orig)


@pytest.mark.parametrize(
    "job_meta,note,attempt,expected",
    [
        ({}, None, None, False),
        ({"web_subtitle": "uploaded.srt"}, None, None, True),
        ({}, "Auto-Sub (EN soft)", None, True),
        ({}, "Auto-Sub (EN hard)", None, True),
        ({}, None, {"mode": "soft", "status": "planned"}, True),
        ({}, None, {"mode": "hard", "status": "planned"}, True),
        ({}, None, {"mode": "soft", "status": "not_generated"}, False),
        ({}, None, {"mode": "soft", "status": "command_unchanged"}, False),
        ({}, None, {"mode": "soft", "status": "error"}, False),
        ({}, None, {"mode": "off", "status": "planned"}, False),
        ({}, None, "invalid checkpoint", False),
    ],
)
def test_g2_preserves_generated_or_uploaded_subtitles(job_meta, note, attempt, expected):
    from bot.workers.auto.transcode_encode_exec import _preserve_generated_or_uploaded_subtitle

    ctx = SimpleNamespace(
        _qmeta_job=job_meta, autosub_note=note, decisions={"auto_sub_attempt": attempt},
    )
    assert _preserve_generated_or_uploaded_subtitle(ctx) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uploaded,auto_sub_status,requested_policy",
    [
        (False, None, "upload_original"),
        (True, None, "upload_original"),
        (False, "planned", "upload_original"),
        (False, "not_generated", "upload_original"),
        (True, None, "prefer_smaller_remux"),
        (False, "planned", "prefer_smaller_remux"),
    ],
)
async def test_g2_transcode_upload_original_swaps_upload_and_removes_bloated_out(
    tmp_path, monkeypatch, uploaded, auto_sub_status, requested_policy,
):
    if uploaded:
        from bot.utils import web_subs

        monkeypatch.chdir(tmp_path)
        path = "temp/web_subs/" + "c" * 32 + ".srt"
        web_subs.store(path, b"1\n00:00:00,000 --> 00:00:00,900\nUploaded\n")
        _bot.queue_meta[7, 77] = {"web_subtitle": path, "subtitle_mode": "softsub"}
    if auto_sub_status:
        from bot.workers.auto import transcode_encode_exec

        original_finalize = transcode_encode_exec._finalize_media_policy

        async def _finalize_with_autosub_result(ctx, *args):
            cmd = await original_finalize(ctx, *args)
            # Simulate the state recorded by a completed Auto-Sub command plan.
            # FFmpeg output is mocked by the encoder fixture below.
            ctx.decisions["auto_sub_attempt"] = {"mode": "soft", "status": auto_sub_status}
            if auto_sub_status == "planned":
                ctx.autosub_note = "Auto-Sub (EN soft)"
            return cmd

        monkeypatch.setattr(transcode_encode_exec, "_finalize_media_policy", _finalize_with_autosub_result)
    dl_dir = tmp_path / "downloads"
    enc_dir = tmp_path / "encode"
    dl_dir.mkdir()
    enc_dir.mkdir()

    src_file = dl_dir / "source.mp4"
    src_file.write_bytes(b"S" * 1000)
    out_file = enc_dir / "bloated.mkv"

    monkeypatch.setattr(conf, "PIPELINE_OVERLAP", False)
    _bot.bloat_guard = False
    _bot.larger_output_policy = requested_policy
    _bot.paused.clear()
    _bot.queue.clear()
    _bot.queue[(7, 77)] = ["source.mp4", (123456789, MagicMock(id=77, media=True, empty=False)), ("v1", "norm", ("tg", "None"), None, (False, None))]

    dl_obj = MagicMock(
        path=str(src_file),
        is_cancelled=False,
        download_error=None,
        dl_info=False,
        start=AsyncMock(return_value=str(src_file)),
        un_register=MagicMock(),
        clean_download=AsyncMock(),
    )

    class _BloatedEncoder:
        def __init__(self, *_a, **_kw):
            self.process = SimpleNamespace(returncode=0)
            self.is_cancelled = False
            self._killed_by_watchdog = False
            self._stall_action = None
            self._progress_state = None
            self._oom_fallback_used = False

        async def start(self, *_a, **_kw):
            out_file.write_bytes(b"E" * 1500)

        async def await_completion(self):
            return b"", b""

    size_policy = MagicMock(wraps=transcode_mod.evaluate_larger_output_policy)
    remux = AsyncMock(side_effect=AssertionError("Subtitle-bearing output must not be replaced"))
    upload_calls: list[dict] = []

    async def _fake_upload(**kw):
        upload_calls.append(kw)
        return coord_mod.UploadStageResult(
            telegram=coord_mod.UploadResult(
                destination="telegram",
                success=True,
                state="DONE",
                message=SimpleNamespace(id=770, reply=AsyncMock()),
            )
        )

    def _safe_join(base, fn):
        return str(src_file) if base == "downloads" else str(out_file)

    ff_tmpl = tmp_path / "ffmpeg_g2.txt"
    ff_tmpl.write_text('ffmpeg -i "{}" -c:v libx265 "{}" -y\n', encoding="utf-8")

    with patch("bot.utils.bot_utils.ffmpeg_file", str(ff_tmpl)), patch.object(transcode_mod, "ffmpeg_file", str(ff_tmpl)):
        transcode_mod.ejob.reset(force=True)
        with ExitStack() as stack:
            for p in (
                patch.object(transcode_mod, "evaluate_larger_output_policy", size_policy),
                patch("bot.workers.auto.transcode_delivery.try_smaller_remux", remux),
                patch.object(transcode_mod, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode_mod.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode_mod.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode_mod.tg_gate, "safe_edit_message", AsyncMock()),
                patch.object(transcode_mod.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode_mod, "edit_message", AsyncMock()),
                patch.object(transcode_mod, "reply_message", AsyncMock()),
                patch.object(transcode_mod, "downloader", return_value=dl_obj),
                patch.object(transcode_mod, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode_mod, "parse", AsyncMock(return_value=("bloated.mkv", "source"))),
                patch.object(transcode_mod, "safe_join_under", side_effect=_safe_join),
                patch.object(transcode_mod, "dynamicthumb", AsyncMock(return_value=("source", None, None, None))),
                patch.object(transcode_mod, "another", AsyncMock(return_value=('ffmpeg -i "{}" -c:v libx265 "{}" -y', None, None))),
                patch.object(transcode_mod, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode_mod, "get_file_duration", AsyncMock(return_value=60.0)),
                patch.object(transcode_mod, "validate_output_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode_mod, "probe_media_details", AsyncMock(return_value={"width": 1280, "height": 720, "duration": 60.0})),
                patch.object(transcode_mod, "encoder", _BloatedEncoder),
                patch.object(transcode_mod, "file_exists", side_effect=lambda p: bool(p) and p != transcode_mod.mux_file and os.path.exists(p)),
                patch.object(transcode_mod, "custcap", AsyncMock(return_value="Base Caption")),
                patch.object(transcode_mod, "upload_to_all", _fake_upload),
                patch.object(transcode_mod, "forward_", AsyncMock()),
                patch.object(transcode_mod, "info", AsyncMock(return_value=None)),
                patch.object(transcode_mod, "save2db", AsyncMock()),
                patch.object(transcode_mod.asyncio, "sleep", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode_mod.thing()

    assert len(upload_calls) == 1
    preserves_subtitles = uploaded or auto_sub_status == "planned"
    assert size_policy.call_args.kwargs["policy"] == ("warn" if preserves_subtitles else requested_policy)
    remux.assert_not_awaited()
    assert upload_calls[0]["filepath"] == str(out_file if preserves_subtitles else src_file)
    assert ("♻️ Kept original" in upload_calls[0]["caption"]) == (not preserves_subtitles)
    assert not out_file.exists()


# ---------------------------------------------------------------------------
# G3: Pre-encode container/codec compatibility guard
# ---------------------------------------------------------------------------


def test_g3_ensure_compatible_output_container_rewrites_and_preserves_valid(caplog):
    for ext in (".mov", ".avi", ".flv", ".wmv", ".3gp"):
        out_p = f"encode/clip{ext}"
        cmd_opus = ["ffmpeg", "-i", f"downloads/raw{ext}", "-c:v", "libx265", "-c:a", "libopus", out_p, "-y"]
        with caplog.at_level(logging.WARNING):
            new_cmd, new_out, note = video_filters.ensure_compatible_output_container(cmd_opus, out_p)
        assert new_out == "encode/clip.mkv"
        assert new_cmd[-2] == "encode/clip.mkv"
        assert new_cmd[-1] == "-y"
        assert new_cmd[2] == f"downloads/raw{ext}"
        assert note == f"{ext}→.mkv"
        assert "[container_guard] Switched incompatible container" in caplog.text

        # String command with -c:s copy triggers too
        str_cmd = f'ffmpeg -i "in{ext}" -c:v libx264 -c:a aac -c:s copy "encode/sub{ext}" -y'
        new_scmd, new_sout, snote = video_filters.ensure_compatible_output_container(str_cmd, f"encode/sub{ext}")
        assert new_sout == "encode/sub.mkv"
        assert "encode/sub.mkv" in new_scmd
        assert snote == f"{ext}→.mkv"

    # Valid .mp4 + aac and .mkv + libopus are untouched
    mp4_cmd = ["ffmpeg", "-i", "in.mov", "-c:v", "libx264", "-c:a", "aac", "encode/ok.mp4", "-y"]
    c1, o1, n1 = video_filters.ensure_compatible_output_container(mp4_cmd, "encode/ok.mp4")
    assert c1 == mp4_cmd and o1 == "encode/ok.mp4" and n1 is None

    mkv_cmd = ["ffmpeg", "-i", "in.mov", "-c:v", "libx265", "-c:a", "libopus", "encode/ok.mkv", "-y"]
    c2, o2, n2 = video_filters.ensure_compatible_output_container(mkv_cmd, "encode/ok.mkv")
    assert c2 == mkv_cmd and o2 == "encode/ok.mkv" and n2 is None


@pytest.mark.parametrize("bad_fps", ["inf", "1e309/2", "120/inf", "nan", "30/0", "-30"])
def test_vfr_guard_ignores_invalid_rate_but_can_use_other_rate(bad_fps):
    normal = {"r_frame_rate": bad_fps, "avg_frame_rate": "24/1"}
    assert video_filters.detect_corrupt_vfr_fps(normal) == (False, 0.0, 24.0)
    anomalous = {"r_frame_rate": "90000/1", "avg_frame_rate": bad_fps}
    assert video_filters.detect_corrupt_vfr_fps(anomalous) == (True, 90000.0, 0.0)


def test_vfr_guard_distinguishes_input_rate_from_output_rate():
    cmd = ["ffmpeg", "-r", "24", "-i", "first.mkv", "-r", "30", "-i", "second.mkv",
           "-c:v", "libx265", "out.mkv"]
    profile = {"r_frame_rate": "90000/1", "avg_frame_rate": "0/0"}
    guarded, note = video_filters.apply_vfr_oom_guard(cmd, profile)
    assert guarded[:9] == cmd[:9]
    assert guarded[-5:] == ["-vf", "fps=fps=60", "-fps_mode", "vfr", "out.mkv"]
    assert "60fps cap" in note
    explicit = cmd[:-1] + ["-r:v:0", "60", cmd[-1]]
    assert video_filters.apply_vfr_oom_guard(explicit, profile) == (explicit, None)
    global_vsync = cmd[:1] + ["-vsync", "1"] + cmd[1:]
    assert video_filters.apply_vfr_oom_guard(global_vsync, profile) == (global_vsync, None)
