"""Stage 4 tests: Compatibility facade re-exports and monkeypatch resolution for encode, media_tools, and manage."""

from __future__ import annotations

from unittest.mock import AsyncMock

from bot.workers.encoders import encode, encode_cmd, encode_fallback, encode_progress
from bot.workers.handlers import (
    manage,
    manage_diag,
    manage_lifecycle,
    manage_rss,
    media_streams,
    media_tools,
    media_trim,
    media_visuals,
)


def test_encode_facade_reexports_and_patch_seam(monkeypatch):
    # Submodule symbols re-exported verbatim on encode facade
    for sym, mod in [
        ("sanitize_ffmpeg_template", encode_cmd),
        ("prepare_ffmpeg_args", encode_cmd),
        ("prepare_ffmpeg_command", encode_cmd),
        ("build_oom_hevc_command", encode_cmd),
        ("build_low_memory_command", encode_cmd),
        ("apply_cgroup_tune", encode_cmd),
        ("apply_ffmpeg_nice_args", encode_cmd),
        ("apply_ffmpeg_ionice_args", encode_cmd),
        ("_cmd_tokens", encode_cmd),
        ("_find_ffmpeg_output_pos", encode_cmd),
        ("_find_ffmpeg_token_index", encode_cmd),
        ("_classify_stderr", encode_fallback),
        ("detect_hw_encoder_failure", encode_fallback),
        ("rewrite_hw_to_sw_command", encode_fallback),
        ("maybe_prepare_smart_remux", encode_fallback),
        ("detect_oom_failure", encode_fallback),
        ("evaluate_output_bloat", encode_fallback),
        ("FFmpegProgressState", encode_progress),
        ("FFmpegProgressParser", encode_progress),
        ("StderrProgressParser", encode_progress),
        ("_buttons_signature", encode_progress),
    ]:
        assert getattr(encode, sym) is getattr(mod, sym), f"encode.{sym} mismatch"

    # Facade monkeypatch seam: patching encode.os.name / encode.shutil.which affects encode_cmd helpers
    monkeypatch.setattr(encode.os, "name", "posix")
    monkeypatch.setattr(encode.shutil, "which", lambda exe: "/usr/bin/nice" if exe == "nice" else None)
    assert encode.apply_ffmpeg_nice_args(["ffmpeg", "-version"], nice_level=10) == [
        "nice",
        "-n",
        "10",
        "ffmpeg",
        "-version",
    ]


def test_media_tools_facade_reexports():
    for sym, mod in [
        ("sample_cmd", media_trim),
        ("crftest_cmd", media_trim),
        ("apply_crftest_callback", media_trim),
        ("dismiss_crftest_callback", media_trim),
        ("estimator_action_callback", media_trim),
        ("trim_cmd", media_trim),
        ("split_cmd", media_trim),
        ("tracks_cmd", media_streams),
        ("tracks_callback", media_streams),
        ("norm_cmd", media_streams),
        ("hardsub_cmd", media_streams),
        ("sheet_cmd", media_visuals),
        ("diff_cmd", media_visuals),
        ("compare_cmd", media_visuals),
        ("qplan_cmd", media_visuals),
        ("abtest_cmd", media_visuals),
        ("flex_callback", media_visuals),
        ("parse_abtest", media_visuals),
        ("comparison_buttons", media_visuals),
        ("_send_chart_photo", media_visuals),
    ]:
        assert getattr(media_tools, sym) is getattr(mod, sym), f"media_tools.{sym} mismatch"

    # Core facade helpers remain available on media_tools
    for core in (
        "_acquire_media_source",
        "_resolve_pyro_message",
        "history_cmd",
        "disk_cmd",
        "quiet_cmd",
        "failed_cmd",
        "window_cmd",
        "digest_cmd",
        "_ESTIMATOR_SESSIONS",
        "_ab_choices",
    ):
        assert hasattr(media_tools, core)


async def test_manage_facade_reexports_and_patch_seam(monkeypatch):
    for sym, mod in [
        ("nuke", manage_lifecycle),
        ("restart", manage_lifecycle),
        ("update2", manage_lifecycle),
        ("clean", manage_lifecycle),
        ("clean_all_aria2", manage_lifecycle),
        ("clean_all_qb", manage_lifecycle),
        ("pause", manage_lifecycle),
        ("fc_forward", manage_lifecycle),
        ("allowgroupenc", manage_lifecycle),
        ("custom_rename", manage_diag),
        ("set_mux_args", manage_diag),
        ("get_mux_args", manage_diag),
        ("change", manage_diag),
        ("check", manage_diag),
        ("reffmpeg", manage_diag),
        ("reffmpeg2", manage_diag),
        ("version2", manage_diag),
        ("preset_cmd", manage_diag),
        ("preset_callback", manage_diag),
        ("spoiler_cmd", manage_diag),
        ("watermark_cmd", manage_diag),
        ("testcmd_cmd", manage_diag),
        ("rss_handler", manage_rss),
        ("rss_list", manage_rss),
        ("rss_get", manage_rss),
        ("rss_editor", manage_rss),
        ("del_rss", manage_rss),
        ("rss_sub", manage_rss),
    ]:
        assert getattr(manage, sym) is getattr(mod, sym), f"manage.{sym} mismatch"

    # Patching manage.user_is_owner takes effect inside manage_rss.rss_list via facade lookup
    called = False

    def deny(_uid):
        nonlocal called
        called = True
        return False

    monkeypatch.setattr(manage, "user_is_owner", deny)
    fake_ev = type("Ev", (), {"sender_id": 42, "reply": AsyncMock()})()
    await manage.rss_list(fake_ev, "", None)
    assert called is True
    fake_ev.reply.assert_not_awaited()
