"""Unit tests for Railway CPU/OOM smoothing, SIGKILL classification, ionice/nice wrapping, cgroup capping, and wzgram forward_origin."""

from __future__ import annotations

import logging
import shlex
import warnings
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pyrogram
import pytest

from bot.config import Config, _bot, conf, is_railway_environment
from bot.utils import autorule_utils, local_db_utils
from bot.workers.auto import transcode
from bot.workers.encoders import encode as encode_mod

LSMASH_STDERR = (
    "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'in.mp4':\n"
    "  Stream #0:1(eng): Audio: aac (LC)\n"
    "    Metadata:\n"
    "      handler_name    : L-SMASH Audio Handler\n"
)


# ======================================================================
# 1. OOM / SIGKILL Classification, Fallback Suppression, & gc.collect()
# ======================================================================


def test_sigkill_rc_classifies_as_oom_even_with_lsmash_stderr():
    """rc=-9 / 137 always classify as OOM_KILLED unless user/watchdog/shutdown killed."""
    for rc in (-9, 137):
        assert encode_mod.detect_oom_failure(rc, LSMASH_STDERR) is True
        err_type, err_detail = encode_mod._classify_stderr(LSMASH_STDERR, returncode=rc)
        assert err_type == "OOM_KILLED"
        assert str(rc) in err_detail
        cat, transient = transcode.classify_failure_category(err_detail, err_type=err_type)
        assert cat == "OOM"
        assert transient is True

    # Bool guard and non-OOM non-SIGKILL failure remain untouched
    assert encode_mod.detect_oom_failure(True, LSMASH_STDERR) is False
    assert encode_mod.detect_oom_failure(1, LSMASH_STDERR) is False
    assert encode_mod._classify_stderr(LSMASH_STDERR, returncode=1)[0] == "UNKNOWN"


def test_sigkill_does_not_classify_as_oom_when_cancelled_watchdog_or_shutdown():
    """User cancel, stall watchdog kill, and shutdown abort override rc=-9 / 137 OOM classification."""
    err_cancel, _ = encode_mod._classify_stderr(LSMASH_STDERR, returncode=-9, is_cancelled=True)
    assert err_cancel == "CANCELLED"

    err_wd, _ = encode_mod._classify_stderr(LSMASH_STDERR, returncode=137, killed_by_watchdog=True)
    assert err_wd == "STALL"

    err_skip, _ = encode_mod._classify_stderr(LSMASH_STDERR, returncode=-9, stall_action="skip")
    assert err_skip == "STALL"

    err_retry, _ = encode_mod._classify_stderr(LSMASH_STDERR, returncode=-9, stall_action="retry")
    assert err_retry == "STALL"

    err_shut, _ = encode_mod._classify_stderr(LSMASH_STDERR, returncode=-9, shutting_down=True)
    assert err_shut == "SHUTDOWN"


@pytest.mark.asyncio
async def test_execute_encode_with_fallback_oom_lsmash_and_suppression():
    """execute_encode_with_fallback retries once on rc=-9 with L-SMASH stderr, and skips on watchdog/cancel/shutdown."""
    calls: list[object] = []

    def _make_oom_then_ok(*_args, **_kwargs):
        idx = len(calls)
        enc = MagicMock()
        enc.is_cancelled = False
        enc._killed_by_watchdog = False
        enc._stall_action = None
        enc.process = MagicMock(returncode=-9 if idx == 0 else 0)
        enc.get_stderr_text = MagicMock(return_value=LSMASH_STDERR if idx == 0 else "")
        enc.start = AsyncMock(side_effect=lambda c: calls.append(c))
        enc.callback = AsyncMock(return_value=None)
        enc.await_completion = AsyncMock(return_value=(b"", b""))
        return enc

    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mkv"]
    with (
        patch.object(transcode, "encoder", side_effect=_make_oom_then_ok),
        patch.object(transcode, "s_remove"),
        patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock(return_value=None)),
    ):
        enc_res, _, _, final_cmd, _ = await transcode.execute_encode_with_fallback(
            cmd=cmd,
            dl="in.mkv",
            out="out.mkv",
            enc_id="-1001:10",
            sender=None,
            sender_id=1,
            msg_t=MagicMock(),
            op=None,
            input_duration=60.0,
            stime=0.0,
        )
    assert len(calls) == 2
    assert getattr(enc_res, "_oom_fallback_used", False) is True
    assert "-threads" in final_cmd

    # Watchdog skip / cancel / shutdown must NOT trigger OOM retry
    for mode in ("stall_skip", "watchdog", "cancelled", "shutdown"):
        sup_calls: list[object] = []

        def _make_suppressed(*_args, _mode=mode, **_kwargs):
            enc = MagicMock()
            enc.is_cancelled = _mode == "cancelled"
            enc._killed_by_watchdog = _mode == "watchdog"
            enc._stall_action = "skip" if _mode == "stall_skip" else None
            enc.process = MagicMock(returncode=-9)
            enc.get_stderr_text = MagicMock(return_value=LSMASH_STDERR)
            enc.start = AsyncMock(side_effect=lambda c: sup_calls.append(c))
            enc.callback = AsyncMock(return_value=None)
            enc.await_completion = AsyncMock(return_value=(b"", b""))
            return enc

        orig_shut = _bot.shutting_down
        try:
            _bot.shutting_down = mode == "shutdown"
            with (
                patch.object(transcode, "encoder", side_effect=_make_suppressed),
                patch.object(transcode, "s_remove"),
                patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock(return_value=None)),
            ):
                enc_sup, _, _, _, _ = await transcode.execute_encode_with_fallback(
                    cmd=cmd,
                    dl="in.mkv",
                    out="out.mkv",
                    enc_id="-1001:11",
                    sender=None,
                    sender_id=1,
                    msg_t=MagicMock(),
                    op=None,
                    input_duration=60.0,
                    stime=0.0,
                )
            assert len(sup_calls) == 1, f"{mode} should suppress OOM retry"
            assert getattr(enc_sup, "_oom_fallback_used", False) is False
        finally:
            _bot.shutting_down = orig_shut


@pytest.mark.asyncio
async def test_transcode_thing_records_oom_killed_and_runs_gc_collect_in_finally(tmp_path, monkeypatch):
    """transcode.thing() classifies rc=-9 L-SMASH failure as OOM_KILLED and runs gc.collect() in finally:."""
    monkeypatch.setattr(local_db_utils, "local_hdb", str(tmp_path / ".encode_history.pkl"))
    orig_q = dict(_bot.queue)
    orig_qm = _bot.quiet_mode
    orig_cd = getattr(_bot, "inter_job_cooldown_sec", 0.0)
    try:
        owner_id = int(conf.OWNER.split()[0])
        _bot.quiet_mode = True
        _bot.inter_job_cooldown_sec = 0.0
        in_file = tmp_path / "ep01.mkv"
        out_file = tmp_path / "ep01_out.mkv"
        in_file.write_bytes(b"A" * 2048)

        _bot.queue.clear()
        _bot.queue[(-1001, 55)] = [
            "ep01.mkv",
            (owner_id, MagicMock(id=55, media=True, empty=False)),
            ("v1", "norm", ("tg", "None"), None, (False, None)),
        ]
        dl_obj = MagicMock(
            path=str(in_file),
            is_cancelled=False,
            download_error=None,
            dl_info=False,
            start=AsyncMock(return_value=str(in_file)),
            un_register=MagicMock(),
            clean_download=AsyncMock(),
        )
        failed_enc = MagicMock(
            process=MagicMock(returncode=-9),
            is_cancelled=False,
            _killed_by_watchdog=False,
            _stall_action=None,
            get_stderr_text=MagicMock(return_value=LSMASH_STDERR),
        )
        gc_spy = MagicMock()
        recorded_failures: list[tuple] = []

        def _rec_fail(*args, **kwargs):
            recorded_failures.append((args, kwargs))

        with ExitStack() as stack:
            for p in (
                patch.object(transcode.gc, "collect", gc_spy),
                patch.object(transcode, "_record_failed_job", side_effect=_rec_fail),
                patch.object(transcode.asyncio, "sleep", AsyncMock()),
                patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
                patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
                patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
                patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
                patch.object(transcode, "edit_message", AsyncMock()),
                patch.object(transcode, "downloader", return_value=dl_obj),
                patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
                patch.object(transcode, "parse", AsyncMock(return_value=("ep01_out.mkv", "Ep01"))),
                patch.object(transcode, "safe_join_under", side_effect=[str(in_file), str(out_file)]),
                patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Ep01", "01", "1", None))),
                patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} {}", None, None))),
                patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
                patch.object(transcode, "get_file_duration", AsyncMock(return_value=60.0)),
                patch.object(
                    transcode,
                    "execute_encode_with_fallback",
                    AsyncMock(return_value=(failed_enc, b"", b"", ["ffmpeg"], False)),
                ),
                patch.object(transcode, "report_encode_status", AsyncMock()),
                patch.object(transcode, "save2db", AsyncMock()),
            ):
                stack.enter_context(p)
            await transcode.thing()

        assert gc_spy.call_count >= 1
        assert len(recorded_failures) == 1
        assert recorded_failures[0][1]["err_type"] == "OOM_KILLED"
    finally:
        transcode.einfo.reset()
        transcode.ejob.reset(force=True)
        _bot.queue.clear()
        _bot.queue.update(orig_q)
        _bot.quiet_mode = orig_qm
        _bot.inter_job_cooldown_sec = orig_cd


# ======================================================================
# 2. Railway Cooldown Default, FFMPEG_NICE=15 + ionice, & cgroup Capping
# ======================================================================


def test_inter_job_cooldown_railway_aware_defaults_and_override(monkeypatch):
    """INTER_JOB_COOLDOWN_SEC defaults to 15.0 on Railway, 0.0 off-Railway, and respects explicit env."""
    for k in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID", "INTER_JOB_COOLDOWN_SEC", "FFMPEG_NICE"):
        monkeypatch.delenv(k, raising=False)

    assert is_railway_environment() is False
    c_off = Config()
    assert c_off.IS_RAILWAY is False
    assert c_off.INTER_JOB_COOLDOWN_SEC == 0.0
    assert c_off.FFMPEG_NICE == 15

    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    assert is_railway_environment() is True
    c_env = Config()
    assert c_env.IS_RAILWAY is True
    assert c_env.INTER_JOB_COOLDOWN_SEC == 15.0

    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.setenv("RAILWAY_PROJECT_ID", "proj-123")
    assert is_railway_environment() is True
    c_proj = Config()
    assert c_proj.IS_RAILWAY is True
    assert c_proj.INTER_JOB_COOLDOWN_SEC == 15.0

    monkeypatch.setenv("INTER_JOB_COOLDOWN_SEC", "0")
    assert Config().INTER_JOB_COOLDOWN_SEC == 0.0

    monkeypatch.delenv("RAILWAY_PROJECT_ID", raising=False)
    monkeypatch.setenv("INTER_JOB_COOLDOWN_SEC", "45")
    assert Config().INTER_JOB_COOLDOWN_SEC == 45.0


@pytest.mark.asyncio
async def test_ffmpeg_nice_15_ionice_wrapping_and_encoder_start(monkeypatch):
    """FFMPEG_NICE=15 + ionice -c 2 -n 7 wrap commands on Linux and stay compatible with _find_ffmpeg_token_index."""
    monkeypatch.setattr(encode_mod.os, "name", "posix")
    monkeypatch.setattr(encode_mod.sys, "platform", "linux")
    monkeypatch.setattr(encode_mod.shutil, "which", lambda exe: f"/usr/bin/{exe}" if exe in ("nice", "ionice") else None)
    monkeypatch.setattr(_bot, "ffmpeg_nice", 15, raising=False)

    base_argv = ["ffmpeg", "-y", "-i", "in.mkv", "out.mkv"]
    wrapped_argv = encode_mod.apply_ffmpeg_ionice_args(encode_mod.apply_ffmpeg_nice_args(base_argv))
    assert wrapped_argv[:6] == ["ionice", "-c", "2", "-n", "7", "nice"]
    assert wrapped_argv[6:8] == ["-n", "15"]
    assert encode_mod._find_ffmpeg_token_index(wrapped_argv) == 8

    # Idempotent if ionice already appears in wrapper chain
    assert encode_mod.apply_ffmpeg_ionice_args(wrapped_argv) == wrapped_argv

    base_cmd = "ffmpeg -y -i in.mkv out.mkv"
    wrapped_cmd = encode_mod.apply_ffmpeg_ionice_command(encode_mod.apply_ffmpeg_nice_command(base_cmd))
    assert wrapped_cmd.startswith("ionice -c 2 -n 7 nice -n 15 ffmpeg ")
    assert encode_mod._find_ffmpeg_token_index(shlex.split(wrapped_cmd, posix=True)) == 8
    assert encode_mod.apply_ffmpeg_ionice_command(wrapped_cmd) == wrapped_cmd

    # Missing ionice falls back cleanly to nice-only
    monkeypatch.setattr(encode_mod.shutil, "which", lambda exe: "/usr/bin/nice" if exe == "nice" else None)
    assert encode_mod.apply_ffmpeg_ionice_args(["nice", "-n", "15", *base_argv]) == ["nice", "-n", "15", *base_argv]
    assert encode_mod.apply_ffmpeg_ionice_command("nice -n 15 " + base_cmd) == "nice -n 15 " + base_cmd

    # Encoder.start() integration for both list argv and string command
    monkeypatch.setattr(encode_mod.shutil, "which", lambda exe: f"/usr/bin/{exe}" if exe in ("nice", "ionice") else None)
    monkeypatch.setattr(encode_mod, "register_encoder", lambda *_a, **_kw: None)

    def _make_fake_proc():
        proc = MagicMock()
        proc.pid = 4242
        proc.returncode = 0
        proc.stdout = MagicMock(read=AsyncMock(return_value=b""))
        proc.stderr = MagicMock(read=AsyncMock(return_value=b""))
        proc.wait = AsyncMock(return_value=0)
        return proc

    exec_mock = AsyncMock(side_effect=lambda *_a, **_kw: _make_fake_proc())
    shell_mock = AsyncMock(side_effect=lambda *_a, **_kw: _make_fake_proc())
    monkeypatch.setattr(encode_mod.asyncio, "create_subprocess_exec", exec_mock)
    monkeypatch.setattr(encode_mod.asyncio, "create_subprocess_shell", shell_mock)

    enc_list = encode_mod.Encoder("ionice_list")
    await enc_list.start(["ffmpeg", "-i", "in.mkv", "out.mkv"])
    await enc_list._stdout_task
    await enc_list._stderr_task
    await enc_list._watchdog_task
    launched_argv = list(exec_mock.await_args.args)
    assert launched_argv[:8] == ["ionice", "-c", "2", "-n", "7", "nice", "-n", "15"]
    assert encode_mod._find_ffmpeg_token_index(launched_argv) == 8

    enc_str = encode_mod.Encoder("ionice_str")
    await enc_str.start("ffmpeg -i in.mkv out.mkv")
    await enc_str._stdout_task
    await enc_str._stderr_task
    await enc_str._watchdog_task
    launched_cmd = shell_mock.await_args.args[0]
    assert launched_cmd.startswith("ionice -c 2 -n 7 nice -n 15 ffmpeg ")
    assert encode_mod._find_ffmpeg_token_index(shlex.split(launched_cmd, posix=True)) == 8


def test_apply_cgroup_tune_caps_pools_and_threads_to_max_1_vcpus():
    """apply_cgroup_tune caps oversized/zero -threads, x265 pools, and svtav1 lp to max(1, floor(vcpus))."""
    cmd_oversized = [
        "ffmpeg", "-i", "in.mkv",
        "-c:v", "libx265", "-threads", "12",
        "-x265-params", "aq-mode=3:pools=8:frame-threads=2",
        "out.mkv",
    ]
    tuned, note = encode_mod.apply_cgroup_tune(
        cmd_oversized,
        src_height=1080,
        cgroup_mem_bytes=8 * 1024**3,
        cgroup_vcpus=2.0,
    )
    assert tuned[tuned.index("-threads") + 1] == "2"
    x265_p = tuned[tuned.index("-x265-params") + 1]
    assert "pools=2" in x265_p
    assert "aq-mode=3" in x265_p
    assert note is not None and "threads=2" in note and "x265:pools=2" in note

    # Fractional vCPUs < 1.0 floor to max(1, 0) == 1
    tuned_1, _ = encode_mod.apply_cgroup_tune(
        ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-threads", "0", "-x265-params", "pools=0", "out.mkv"],
        src_height=1080,
        cgroup_mem_bytes=1 * 1024**3,
        cgroup_vcpus=0.5,
    )
    assert tuned_1[tuned_1.index("-threads") + 1] == "1"
    assert "pools=1" in tuned_1[tuned_1.index("-x265-params") + 1]

    # Smaller explicit values (1 <= val <= vcpus) are preserved
    tuned_keep, _ = encode_mod.apply_cgroup_tune(
        ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-threads", "1", "-x265-params", "pools=2", "out.mkv"],
        src_height=1080,
        cgroup_mem_bytes=8 * 1024**3,
        cgroup_vcpus=4.0,
    )
    assert tuned_keep[tuned_keep.index("-threads") + 1] == "1"
    assert "pools=2" in tuned_keep[tuned_keep.index("-x265-params") + 1]

    # SVT-AV1 lp is also capped to vcpus
    tuned_svt, _ = encode_mod.apply_cgroup_tune(
        ["ffmpeg", "-i", "in.mkv", "-c:v", "libsvtav1", "-svtav1-params", "lp=8:preset=6", "out.mkv"],
        src_height=1080,
        cgroup_mem_bytes=8 * 1024**3,
        cgroup_vcpus=3.0,
    )
    assert "lp=3" in tuned_svt[tuned_svt.index("-svtav1-params") + 1]


@pytest.mark.parametrize("as_string", [False, True])
@pytest.mark.parametrize(("input_threads", "output_threads", "expected_input", "expected_output"), [
    ("1", None, "1", "2"),
    ("0", None, "2", "2"),
    ("8", None, "2", "2"),
    ("1", "1", "1", "1"),
    ("8", "8", "2", "2"),
])
def test_cgroup_tune_bounds_input_and_output_threads_separately(
    as_string, input_threads, output_threads, expected_input, expected_output,
):
    # FFmpeg applies -threads before -i to the decoder only. That must not
    # suppress the separate encoder bound on a small Railway container.
    argv = ["ffmpeg", "-threads", input_threads, "-i", "input clip.mkv", "-c:v", "libx264"]
    if output_threads is not None:
        argv += ["-threads", output_threads]
    argv += ["output clip.mkv"]
    command = shlex.join(argv) if as_string else argv
    tuned, _note = encode_mod.apply_cgroup_tune(
        command, cgroup_mem_bytes=1024**3, cgroup_vcpus=8.0,
    )
    if as_string:
        tuned = shlex.split(tuned)
    input_end = tuned.index("-i") + 2
    input_options, output_options = tuned[:input_end], tuned[input_end:]
    assert input_options[input_options.index("-threads") + 1] == expected_input
    assert output_options.count("-threads") == 1
    assert output_options[output_options.index("-threads") + 1] == expected_output
    assert tuned[-1] == "output clip.mkv"


@pytest.mark.parametrize(("explicit", "expected"), [("1", "1"), ("8", "2"), ("0", "2")])
def test_cgroup_tune_preserves_specific_output_thread_precedence(explicit, expected):
    argv = ["ffmpeg", "-threads", "1", "-i", "in.mkv", "-c:v", "libx264",
            "-threads:v:0", explicit, "out.mkv"]
    tuned, _ = encode_mod.apply_cgroup_tune(argv, cgroup_mem_bytes=1024**3, cgroup_vcpus=8.0)
    output = tuned[tuned.index("-i") + 2:]
    # Generic fallback must precede the stream-specific override, never
    # override a smaller user-requested video thread count at the end.
    assert output.index("-threads") < output.index("-threads:v:0")
    assert output[output.index("-threads") + 1] == "2"
    assert output[output.index("-threads:v:0") + 1] == expected


def test_cgroup_tune_caps_specific_decoder_threads_without_losing_encoder_cap():
    argv = ["ffmpeg", "-threads:v", "10", "-i", "in.mkv", "-c:v", "libx264", "out.mkv"]
    tuned, _ = encode_mod.apply_cgroup_tune(argv, cgroup_mem_bytes=1024**3, cgroup_vcpus=8.0)
    assert tuned[tuned.index("-threads:v") + 1] == "2"
    output = tuned[tuned.index("-i") + 2:]
    assert output[output.index("-threads") + 1] == "2"


# ======================================================================
# 3. extract_forward_chat_id() avoids deprecated forward_from_chat
# ======================================================================


def test_extract_forward_chat_id_prefers_forward_origin_without_touching_deprecated_property(caplog):
    """extract_forward_chat_id uses forward_origin without touching wzgram's deprecated forward_from_chat property."""

    class _WzStyleMessage:
        def __init__(self, forward_origin):
            self.forward_origin = forward_origin
            self.deprecated_accessed = 0

        @property
        def forward_from_chat(self):
            self.deprecated_accessed += 1
            warnings.warn(
                "`message.forward_from_chat` property is deprecated",
                DeprecationWarning,
                stacklevel=2,
            )
            logging.getLogger("wzgram").warning(
                "`message.forward_from_chat` property is deprecated"
            )
            return SimpleNamespace(id=-100999)

    with warnings.catch_warnings(record=True) as caught, caplog.at_level(logging.WARNING):
        warnings.simplefilter("always")

        msg_chat = _WzStyleMessage(SimpleNamespace(chat=SimpleNamespace(id=-100123), sender_chat=None))
        assert autorule_utils.extract_forward_chat_id(msg_chat) == -100123
        assert msg_chat.deprecated_accessed == 0

        msg_sender = _WzStyleMessage(SimpleNamespace(chat=None, sender_chat=SimpleNamespace(id=-100456)))
        assert autorule_utils.extract_forward_chat_id(msg_sender) == -100456
        assert msg_sender.deprecated_accessed == 0

        # Even when forward_origin is None on a wzgram-style Message, deprecated property is NOT touched
        msg_none = _WzStyleMessage(None)
        assert autorule_utils.extract_forward_chat_id(msg_none) is None
        assert msg_none.deprecated_accessed == 0

        # Real wzgram/pyrogram Message instance must also produce zero deprecation logs/warnings
        real_msg = pyrogram.types.Message(
            id=1,
            forward_origin=SimpleNamespace(chat=SimpleNamespace(id=-100777), sender_chat=None),
        )
        assert autorule_utils.extract_forward_chat_id(real_msg) == -100777
        real_empty = pyrogram.types.Message(id=2)
        assert autorule_utils.extract_forward_chat_id(real_empty) is None

    assert caught == []
    assert not any("forward_from_chat" in rec.message for rec in caplog.records)

    # Non-property legacy objects still fall back to forward_from_chat
    legacy_msg = SimpleNamespace(forward_from_chat=SimpleNamespace(id=-100888))
    assert autorule_utils.extract_forward_chat_id(legacy_msg) == -100888
