"""Bundle 2 regression & integration tests: Cache/TG Gate (T2/T4) and Pipeline/Queue (T3)."""

from __future__ import annotations

import ast
import asyncio
import os
import re
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pyrogram.errors as pyro_errors
import pytest

from bot.config import _bot, conf
from bot.utils import (
    bot_commands,
    bot_utils,
    journal_utils,
    msg_utils,
    os_utils,
    queue_query,
)
from bot.utils.tg_gate import TelegramGate, TelegramMediaGate, tg_gate
from bot.workers.auto import pipeline as pipeline_mod
from bot.workers.auto import transcode
from bot.workers.downloaders import dl_helpers
from bot.workers.handlers import media_tools as media_tools_mod
from bot.workers.handlers import queue as queue_handler_mod
from bot.workers.uploaders import coordinator as coordinator_mod
from bot.workers.uploaders.coordinator import UploadResult, UploadStageResult

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_owner_event():
    owner_id = int(str(conf.OWNER).split()[0])
    ev = MagicMock()
    ev.sender_id = owner_id
    ev.chat_id = owner_id
    ev.is_private = True
    ev.is_reply = False
    ev.reply = AsyncMock()
    ev.delete = AsyncMock()
    return ev


def _make_queue_entry(name: str, msg_id: int | str = 101):
    owner_id = int(str(conf.OWNER).split()[0])
    return [
        name,
        (owner_id, MagicMock(id=msg_id, media=True, empty=False)),
        ("v1", "norm", ("tg", "None"), None, (False, None)),
    ]


# ======================================================================
# F5: get_cached() vs wzgram-style pre-truncated .temp (>120s)
# ======================================================================


@pytest.mark.asyncio
async def test_f5_get_cached_in_flight_pretruncated_temp_with_heartbeat_and_mtime_does_not_stall(
    tmp_path, monkeypatch
):
    """F5: Pre-truncated .temp with constant st_size >120s does NOT stall-abort when mtime/heartbeat advances."""
    dl_dir = tmp_path / "downloads"
    pf_dir = dl_dir / ".prefetch"
    pf_dir.mkdir(parents=True)
    dl_path = dl_dir / "episode_01.mkv"
    stage_path = pf_dir / "stage_ep01.mkv"
    temp_path = Path(f"{stage_path}.temp")
    temp_path.write_bytes(b"\x00" * 4096)  # pre-allocated fixed size

    qid = (-1001, 501)
    ticks = {"n": 0}
    task_done = asyncio.Event()

    async def _simulated_in_flight_dl():
        await task_done.wait()
        payload = b"REAL_VIDEO_DATA" * 128
        stage_path.write_bytes(payload)
        dl_helpers.prefetch_manager.register_ready(qid, str(stage_path), str(dl_path), len(payload))

    in_flight_task = asyncio.create_task(_simulated_in_flight_dl())
    dl_helpers.prefetch_manager.in_flight[qid] = in_flight_task
    dl_helpers.prefetch_manager.stage_paths[qid] = str(stage_path)

    real_wait_for = asyncio.wait_for

    async def _fast_wait_for(aw, timeout=None):
        ticks["n"] += 1
        # Simulate 10 x 15s = 150s (>120s, >8 checks) with frozen st_size=4096
        if ticks["n"] <= 10:
            # Advance mtime and download heartbeat (wzgram chunk writes)
            st = temp_path.stat()
            os.utime(temp_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            dl_helpers.record_download_heartbeat(qid, str(stage_path))
            # Drain shielded coroutine cleanly before raising TimeoutError
            if hasattr(aw, "close"):
                aw.close()
            raise TimeoutError()
        task_done.set()
        return await real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(msg_utils.asyncio, "wait_for", _fast_wait_for)
    monkeypatch.setattr(msg_utils.asyncio, "sleep", AsyncMock())

    with patch.object(msg_utils, "edit_message", AsyncMock()):
        ok = await msg_utils.get_cached(str(dl_path), None, 123, None, None, queue_id=qid)

    assert ok is True
    assert ticks["n"] >= 10
    assert dl_path.is_file() and dl_path.stat().st_size > 0
    if not in_flight_task.done():
        await in_flight_task


@pytest.mark.asyncio
async def test_f5_get_cached_legacy_pretruncated_temp_advancing_heartbeat_does_not_stall(
    tmp_path, monkeypatch
):
    """F5: Legacy dl.temp with constant st_size >120s does NOT stall-abort when heartbeat/mtime advances."""
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    dl_path = dl_dir / "legacy_ep.mkv"
    temp_path = Path(f"{dl_path}.temp")
    temp_path.write_bytes(b"\x00" * 8192)

    qid = (-1001, 502)
    stop_ev = asyncio.Event()
    cache_task = asyncio.create_task(stop_ev.wait())
    dl_helpers._cache_task = cache_task
    dl_helpers._cache_target_qid = qid
    dl_helpers._cache_stage_path = str(dl_path)

    ticks = {"n": 0}
    real_wait_for = asyncio.wait_for

    async def _fast_wait_for(aw, timeout=None):
        ticks["n"] += 1
        if ticks["n"] <= 10:
            dl_helpers.record_download_heartbeat(qid, str(dl_path))
            st = temp_path.stat()
            os.utime(temp_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            if hasattr(aw, "close"):
                aw.close()
            raise TimeoutError()
        dl_path.write_bytes(b"DONE_VIDEO" * 64)
        temp_path.unlink(missing_ok=True)
        stop_ev.set()
        return await real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(msg_utils.asyncio, "wait_for", _fast_wait_for)
    monkeypatch.setattr(msg_utils.asyncio, "sleep", AsyncMock())

    with patch.object(msg_utils, "edit_message", AsyncMock()):
        ok = await msg_utils.get_cached(str(dl_path), None, 123, None, None, queue_id=qid)

    assert ok is True
    assert ticks["n"] >= 10
    assert dl_path.is_file()
    if not cache_task.done():
        stop_ev.set()
        await cache_task


@pytest.mark.asyncio
async def test_f5_get_cached_truly_stalled_temp_still_aborts_after_8_checks(tmp_path, monkeypatch):
    """F5 negative check: Truly frozen .temp (no size/mtime/chunk/heartbeat progress) still aborts after 8 checks."""
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    dl_path = dl_dir / "stalled_ep.mkv"
    temp_path = Path(f"{dl_path}.temp")
    temp_path.write_bytes(b"\x00" * 4096)

    stop_ev = asyncio.Event()
    cache_task = asyncio.create_task(stop_ev.wait())
    dl_helpers._cache_task = cache_task
    dl_helpers._cache_target_qid = None
    dl_helpers._cache_stage_path = None

    async def _fast_timeout(aw, timeout=None):
        if hasattr(aw, "close"):
            aw.close()
        raise TimeoutError()

    monkeypatch.setattr(msg_utils.asyncio, "wait_for", _fast_timeout)
    monkeypatch.setattr(msg_utils.asyncio, "sleep", AsyncMock())

    with patch.object(msg_utils, "edit_message", AsyncMock()):
        ok = await msg_utils.get_cached(str(dl_path), None, 123, None, None)

    assert ok is False
    assert not temp_path.exists()
    stop_ev.set()
    await cache_task


# ======================================================================
# F3 + F8 + F29 + F30: Disambiguation, Checkpoint Resume, Prefetch & Cache
# ======================================================================


def test_f3_disambiguate_protected_out_path_avoids_other_job_ckpt_and_active_pipeline(tmp_path):
    """F3: Stage 2/3 out path collides with q1's ENCODED checkpoint or Stage 3 active path -> disambiguated for q2."""
    enc_dir = tmp_path / "encode"
    enc_dir.mkdir()
    shared_out = enc_dir / "Show - 01 [1080p].mkv"
    shared_out.write_bytes(b"q1_encoded_payload")

    q1 = (-1001, 601)
    q2 = (-1001, 602)
    _bot.queue.clear()
    _bot.queue[q1] = _make_queue_entry("Show - 01.mkv", 601)
    _bot.queue[q2] = _make_queue_entry("Show - 01.mkv", 602)

    journal_utils.record_checkpoint(
        q1,
        "ENCODED",
        pass_index=0,
        dl_path=str(tmp_path / "downloads" / "Show - 01.mkv"),
        out_path=str(shared_out),
    )

    # q1 itself does not collide with its own checkpoint
    assert transcode._disambiguate_protected_out_path(str(shared_out), queue_id=q1) == str(shared_out)

    # q2 collides with q1's preserved ENCODED checkpoint -> disambiguated path
    safe_q2 = transcode._disambiguate_protected_out_path(str(shared_out), queue_id=q2)
    assert safe_q2 != str(shared_out)
    assert safe_q2.endswith(".mkv")
    assert Path(safe_q2).parent == enc_dir
    assert shared_out.exists()

    # Also test collision against active Stage 3 upload_pipeline.active_paths()
    other_out = enc_dir / "Movie_S3.mkv"
    other_out.write_bytes(b"stage3_uploading")
    fake_pipe = SimpleNamespace(active_paths=lambda: {os.path.normcase(os.path.realpath(str(other_out)))})
    safe_s3 = transcode._disambiguate_protected_out_path(
        str(other_out), queue_id=(-1001, 603), upload_pipeline=fake_pipe
    )
    assert safe_s3 != str(other_out)
    assert safe_s3.endswith(".mkv")


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["normal", "missing_source_bloat", "present_source_bloat", "receipt_bound_bloat", "pending_receipt", "journal_delivered", "replaced_source_bloat", "replaced_source_small"])
async def test_f8_single_pass_pipeline_overlap_false_retry_preserves_ckpt_and_resumes_without_dl(
    tmp_path, monkeypatch, scenario
):
    """An upload retry reuses the artifact without bypassing or reapplying the size guard incorrectly."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "downloads").mkdir()
    (tmp_path / "encode").mkdir()
    (tmp_path / "ffmpeg.txt").write_text("ffmpeg -i {} -c:v libx265 {}\n", encoding="utf-8")

    conf.PIPELINE_OVERLAP = False
    _bot.quiet_mode = False
    monkeypatch.setattr(_bot, "bloat_guard", False)
    monkeypatch.setattr(_bot, "max_output_ratio", 0.98)
    q1 = (-1001, 701)
    _bot.queue.clear()
    _bot.queue[q1] = _make_queue_entry("retry_ep.mkv", 701)

    dl_file = tmp_path / "downloads" / "retry_ep.mkv"
    out_file = tmp_path / "encode" / "retry_ep_out.mkv"
    dl_file.write_bytes(b"SOURCE_INPUT" * 64)

    dl_obj = MagicMock(
        path=str(dl_file),
        is_cancelled=False,
        download_error=None,
        dl_info=False,
        start=AsyncMock(return_value=str(dl_file)),
        un_register=MagicMock(),
        clean_download=AsyncMock(),
    )

    encode_calls = 0

    class _MockEncoder:
        def __init__(self, *args, **kwargs):
            self.process = SimpleNamespace(returncode=0)
            self._killed_by_watchdog = False
            self._stall_action = None
            self.is_cancelled = False
            self._progress_state = None
            self._oom_fallback_used = False

        def get_stderr_text(self) -> str:
            return ""

        async def start(self, _cmd):
            nonlocal encode_calls
            encode_calls += 1
            out_file.write_bytes(b"ENCODED_OK" * (32 if scenario in {"normal", "replaced_source_small"} else 160))

        async def await_completion(self):
            return b"", b""

        async def callback(self, *args, **kwargs):
            return None

    m_validate = AsyncMock(return_value=(True, None))
    m_duration = AsyncMock(return_value=120.0)
    m_save2db = AsyncMock()
    m_msg_p = MagicMock(id=8801, chat=SimpleNamespace(id=-1001), reply=AsyncMock())

    # Attempt 1: upload fails retryably
    retryable_fail = UploadStageResult(
        telegram=UploadResult(
            destination="telegram",
            success=False,
            state="FAILED",
            error="Transient Socket Error",
            retryable=True,
        )
    )
    first_upload = AsyncMock(return_value=retryable_fail)
    with ExitStack() as stack:
        for p in (
            patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
            patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
            patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=m_msg_p)),
            patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock()),
            patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
            patch.object(transcode, "edit_message", AsyncMock()),
            patch.object(transcode, "reply_message", AsyncMock()),
            patch.object(transcode, "downloader", return_value=dl_obj),
            patch.object(transcode, "cache_dl", AsyncMock(return_value=False)),
            patch.object(transcode, "parse", AsyncMock(return_value=("retry_ep_out.mkv", "Retry Ep"))),
            patch.object(transcode, "safe_join_under", side_effect=[str(dl_file), str(out_file)]),
            patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Retry", "01", "1", None))),
            patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} -c:v libx265 {}", None, None))),
            patch.object(transcode, "validate_input_file", m_validate),
            patch.object(transcode, "get_file_duration", m_duration),
            patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "probe_media_details", AsyncMock(return_value={"width": 1280, "height": 720})),
            patch.object(transcode, "probe_media_profile", AsyncMock(return_value=None), create=True),
            patch.object(transcode, "encoder", _MockEncoder),
            patch.object(transcode, "file_exists", side_effect=lambda p: bool(p) and p != transcode.mux_file and os.path.exists(p)),
            patch.object(transcode, "upload_to_all", first_upload),
            patch.object(transcode, "save2db", m_save2db),
            patch.object(transcode, "save2db_queue_and_batches", m_save2db),
            patch.object(transcode.asyncio, "sleep", AsyncMock()),
        ):
            stack.enter_context(p)
        await transcode.thing()

    assert encode_calls == 1
    assert q1 in _bot.queue
    assert transcode._job_attempts.get(q1) == 1
    assert dl_file.exists(), "dl must be preserved after retryable upload failure"
    assert out_file.exists(), "out must be preserved with ENCODED checkpoint"
    dl_obj.clean_download.assert_not_awaited()
    ckpt_with_dl = journal_utils.load_valid_checkpoint(q1, pass_index=0)
    assert ckpt_with_dl is not None and ckpt_with_dl["stage"] == "ENCODED"

    retry = _bot.queue_meta[q1]["retry"]
    assert retry["scope"] == "dest:telegram"
    assert transcode.get_next_processable_job(_bot.queue) == (None, None)
    monkeypatch.setattr(transcode.time, "time", lambda: retry["eligible_at"] + 1)

    # Now delete dl on disk before resume to verify F8 no-dl resume skips validate_input_file/get_file_duration
    source_missing = scenario in {"normal", "missing_source_bloat"}
    if source_missing:
        dl_file.unlink()
    elif scenario == "replaced_source_bloat":
        dl_file.write_bytes(b"X" * 4096)
    elif scenario == "replaced_source_small":
        dl_file.write_bytes(b"X" * 128)
    if scenario != "normal":
        monkeypatch.setattr(_bot, "bloat_guard", True)
    if scenario in {"receipt_bound_bloat", "pending_receipt"}:
        first_args = first_upload.await_args.kwargs
        receipt = first_args["delivery_receipts"]
        key = receipt._key("telegram", first_args["chat_id"])
        _bot.queue_meta[q1]["delivery_receipts_v1"] = {
            key: {"pending": scenario == "pending_receipt", "selection": receipt.selection,
                  "destination": "telegram", "message_ids": [9900]}
        }
    if scenario == "journal_delivered":
        journal_utils.record_checkpoint(q1, "UPLOADED_TG", pass_index=0, uploaded_target="telegram")
    ckpt_no_dl = journal_utils.load_valid_checkpoint(q1, pass_index=0)
    assert ckpt_no_dl is not None
    assert ckpt_no_dl["stage"] == ("UPLOADED_TG" if scenario == "journal_delivered" else "ENCODED")
    assert bool(ckpt_no_dl.get("dl_missing")) is (source_missing or scenario.startswith("replaced_source"))
    assert ckpt_no_dl["dl_size"] == len(b"SOURCE_INPUT" * 64)

    m_validate.reset_mock()
    m_duration.reset_mock()
    sent_up_msg = MagicMock(id=9901, reply=AsyncMock(return_value=None))
    upload_ok = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, state="DONE", message=sent_up_msg)
    )
    async def settle_upload(**kwargs):
        if scenario == "receipt_bound_bloat":
            confirmed = kwargs["delivery_receipts"].confirmed("telegram", kwargs["chat_id"])
            assert confirmed["message_ids"] == [9900]
            assert out_file.exists()
        if scenario == "journal_delivered":
            assert kwargs["skip_targets"] == {"telegram"}
        return upload_ok

    upload_spy = AsyncMock(side_effect=settle_upload)
    with ExitStack() as stack:
        for p in (
            patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
            patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
            patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=m_msg_p)),
            patch.object(transcode.tg_gate, "safe_edit_message", AsyncMock()),
            patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
            patch.object(transcode, "edit_message", AsyncMock()),
            patch.object(transcode, "reply_message", AsyncMock()),
            patch.object(transcode, "downloader", side_effect=AssertionError("Should not re-download")),
            patch.object(transcode, "parse", AsyncMock(return_value=("retry_ep_out.mkv", "Retry Ep"))),
            patch.object(transcode, "safe_join_under", side_effect=[str(dl_file), str(out_file)]),
            patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("Retry", "01", "1", None))),
            patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} -c:v libx265 {}", None, None))),
            patch.object(transcode, "validate_input_file", m_validate),
            patch.object(transcode, "get_file_duration", m_duration),
            patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "probe_media_details", AsyncMock(return_value={"width": 1280, "height": 720})),
            patch.object(transcode, "encoder", side_effect=AssertionError("Should not re-encode ENCODED ckpt")),
            patch.object(transcode, "file_exists", side_effect=lambda p: bool(p) and p != transcode.mux_file and os.path.exists(p)),
            patch.object(transcode, "upload_to_all", upload_spy),
            patch.object(transcode, "forward_", AsyncMock()),
            patch.object(transcode, "info", AsyncMock(return_value=None)),
            patch.object(transcode, "save2db", m_save2db),
            patch.object(transcode, "save2db_queue_and_batches", m_save2db),
            patch.object(transcode.asyncio, "sleep", AsyncMock()),
        ):
            stack.enter_context(p)
        await transcode.thing()

    if source_missing:
        m_validate.assert_not_awaited()
        m_duration.assert_not_awaited()
    if scenario == "pending_receipt":
        upload_spy.assert_not_awaited()
        assert q1 in _bot.queue and out_file.exists()
        assert journal_utils.load_valid_checkpoint(q1) is not None
        assert not _bot.failed_jobs
        return
    if scenario in {"missing_source_bloat", "present_source_bloat", "replaced_source_bloat"}:
        upload_spy.assert_not_awaited()
        assert _bot.failed_jobs[-1]["err_type"] == "BLOAT_GUARD"
    else:
        upload_spy.assert_awaited_once()
        assert not any(row.get("err_type") == "BLOAT_GUARD" for row in _bot.failed_jobs)
    assert encode_calls == 1
    assert q1 not in _bot.queue
    assert journal_utils.load_valid_checkpoint(q1) is None


@pytest.mark.asyncio
async def test_f29_two_pass_used_prefetch_retains_dl_after_pass1(tmp_path, monkeypatch):
    """F29: 2-pass job using prefetched dl (used_prefetch=True, download=None) retains dl after Pass 1."""
    monkeypatch.chdir(tmp_path)
    dl_dir = tmp_path / "downloads"
    pf_dir = dl_dir / ".prefetch"
    enc_dir = tmp_path / "encode"
    dl_dir.mkdir()
    pf_dir.mkdir()
    enc_dir.mkdir()
    ff1 = tmp_path / "ffmpeg.txt"
    ff2 = tmp_path / "ffmpeg2.txt"
    ff1.write_text("ffmpeg -i {} -pass 1 {}\n", encoding="utf-8")
    ff2.write_text("ffmpeg -i {} -pass 2 {}\n", encoding="utf-8")
    monkeypatch.setattr(bot_utils, "ffmpeg_file", str(ff1))
    monkeypatch.setattr(bot_utils, "ffmpeg_file2", str(ff2))
    monkeypatch.setattr(transcode, "ffmpeg_file", str(ff1))
    transcode.ejob.reset(force=True)

    q1 = (-1001, 702)
    _bot.queue.clear()
    _bot.queue[q1] = _make_queue_entry("twopass_pf.mkv", 702)
    _bot.quiet_mode = True

    stage_file = pf_dir / "twopass_pf.mkv"
    pf_bytes = b"PREFETCHED_2PASS" * 64
    stage_file.write_bytes(pf_bytes)
    dl_file = dl_dir / "twopass_pf.mkv"
    out_file = enc_dir / "twopass_pf_out.mkv"
    dl_helpers.prefetch_manager.register_ready(q1, str(stage_file), str(dl_file), len(pf_bytes))

    class _Pass1Encoder:
        def __init__(self, *args, **kwargs):
            self.process = SimpleNamespace(returncode=0)
            self._killed_by_watchdog = False
            self._stall_action = None
            self.is_cancelled = False
            self._progress_state = None
            self._oom_fallback_used = False

        def get_stderr_text(self) -> str:
            return ""

        async def start(self, _cmd):
            out_file.write_bytes(b"PASS1_OUT" * 32)

        async def await_completion(self):
            return b"", b""

        async def callback(self, *args, **kwargs):
            return None

    sent_up_msg = MagicMock(id=9902, reply=AsyncMock(return_value=None))
    upload_ok = UploadStageResult(
        telegram=UploadResult(destination="telegram", success=True, state="DONE", message=sent_up_msg)
    )

    with ExitStack() as stack:
        for p in (
            patch.object(transcode, "get_disk_guard_status", return_value={"ok": True, "free_gb": 50.0}),
            patch.object(transcode.tg_gate, "get_cached_user", AsyncMock(return_value=SimpleNamespace(first_name="Owner"))),
            patch.object(transcode.tg_gate, "send_status_message", AsyncMock(return_value=None)),
            patch.object(transcode.tg_gate, "execute", AsyncMock(return_value=None)),
            patch.object(transcode, "edit_message", AsyncMock()),
            patch.object(transcode, "reply_message", AsyncMock()),
            patch.object(transcode, "parse", AsyncMock(return_value=("twopass_pf_out.mkv", "TwoPass"))),
            patch.object(transcode, "safe_join_under", side_effect=[str(dl_file), str(out_file)]),
            patch.object(transcode, "dynamicthumb", AsyncMock(return_value=("TwoPass", "01", "1", None))),
            patch.object(transcode, "another", AsyncMock(return_value=("ffmpeg -i {} -pass 1 {}", None, None))),
            patch.object(transcode, "validate_input_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "get_file_duration", AsyncMock(return_value=120.0)),
            patch.object(transcode, "validate_output_file", AsyncMock(return_value=(True, None))),
            patch.object(transcode, "probe_media_details", AsyncMock(return_value={"width": 1280, "height": 720})),
            patch.object(transcode, "encoder", _Pass1Encoder),
            patch.object(transcode, "file_exists", side_effect=lambda p: bool(p) and p != transcode.mux_file and os.path.exists(p)),
            patch.object(transcode, "upload_to_all", AsyncMock(return_value=upload_ok)),
            patch.object(transcode, "forward_", AsyncMock()),
            patch.object(transcode, "info", AsyncMock(return_value=None)),
            patch.object(transcode, "save2db", AsyncMock(return_value=True)),
            patch.object(transcode, "save2db_queue_and_batches", AsyncMock(return_value=True)),
            patch.object(transcode.asyncio, "sleep", AsyncMock()),
        ):
            stack.enter_context(p)
        await transcode.thing()

    assert transcode.ejob.pending() == str(ff2), "Pass 2 must still be pending after Pass 1"
    assert dl_file.exists(), "used_prefetch=True must retain promoted dl on disk for Pass 2"
    assert await dl_helpers.cache_dl(check=True, active_queue_id=q1) is True


@pytest.mark.asyncio
async def test_f30_cache_dl_check_ignores_stale_cache_target_qid_and_clears_on_exit(tmp_path):
    """F30: cache_dl(check=True) does not falsely trigger AlreadyDl on stale _cache_target_qid,
    and _run_download finally clears _cache_target_qid/_cache_run_token."""
    q_stale = (-1001, 801)
    q_ready = (-1001, 802)
    q_target = (-1001, 803)

    # Simulate _bot.cached=True due to q_ready in prefetch_manager.ready while stale _cache_target_qid lingers
    ready_file = tmp_path / "ready.mkv"
    ready_file.write_bytes(b"ok")
    _bot.cached = True
    dl_helpers._self_cached_qid = None
    dl_helpers._cache_task = None
    dl_helpers._cache_target_qid = q_target
    dl_helpers.prefetch_manager.register_ready(q_ready, str(ready_file), str(tmp_path / "ready_dl.mkv"), 2)

    assert await dl_helpers.cache_dl(check=True, active_queue_id=q_target) is False
    assert await dl_helpers.cache_dl(check=True, active_queue_id=q_ready) is True

    # Also verify _self_cached_qid owned by q_stale does not false-hit for q_target
    dl_helpers._self_cached_qid = q_stale
    assert await dl_helpers.cache_dl(check=True, active_queue_id=q_target) is False
    assert await dl_helpers.cache_dl(check=True, active_queue_id=q_stale) is True

    # Verify download2 _run_download finally resets _cache_target_qid & _cache_run_token
    dl_helpers.prefetch_manager.ready.clear()
    dl_helpers._self_cached_qid = None
    _bot.cached = False

    dl_out = tmp_path / "downloads" / "prefetched.mkv"
    dl_out.parent.mkdir(parents=True, exist_ok=True)
    mock_msg = MagicMock()

    async def _fake_dl_media(message, file_name, **_kwargs):
        Path(file_name).write_bytes(b"DATA")
        return file_name

    with patch.object(dl_helpers.pyro, "download_media", side_effect=_fake_dl_media):
        await dl_helpers.download2(
            str(dl_out),
            mock_msg,
            target_qid=q_target,
            stage_as_ready=False,
        )
        assert dl_helpers._cache_task is not None
        await dl_helpers._cache_task

    assert dl_helpers._cache_target_qid is None
    assert dl_helpers._cache_dl_path is None
    assert dl_helpers._cache_stage_path is None
    assert dl_helpers._cache_run_token is None


# ======================================================================
# F11–F15: /disk, /qundo, /queue -e, /qfilter, Quiet Mode cancel_token
# ======================================================================


@pytest.mark.asyncio
async def test_f11_disk_and_clean_inactive_workspace_protect_upload_pipeline_and_ss_dirs(
    tmp_path, monkeypatch
):
    """F11: /disk refuses cleanup while Stage 3 upload_pipeline.is_active; clean_inactive_workspace_dirs
    preserves active_paths() and downloads/ss_* dirs when active."""
    monkeypatch.chdir(tmp_path)
    dl_dir = tmp_path / "downloads"
    enc_dir = tmp_path / "encode"
    ss_dir = dl_dir / "ss_999"
    dl_dir.mkdir()
    enc_dir.mkdir()
    ss_dir.mkdir()
    (ss_dir / "frame_01.jpg").write_bytes(b"JPG")
    active_out = enc_dir / "uploading_now.mkv"
    active_out.write_bytes(b"UPLOADING")
    stale_dl = dl_dir / "stale_orphan.mkv"
    stale_dl.write_bytes(b"STALE")

    q_up = (-1001, 901)
    pipeline_mod.upload_pipeline._in_flight_qids.add(q_up)
    pipeline_mod.upload_pipeline._active_ctx = SimpleNamespace(
        queue_id=q_up,
        out=str(active_out),
        dl_to_clean=None,
        thumb_path=None,
    )

    assert media_tools_mod._has_active_encode() is True

    # /disk dsk_dl callback must block cleanup while Stage 3 is active
    owner_id = int(str(conf.OWNER).split()[0])
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=owner_id),
        data="dsk_dl",
        message=SimpleNamespace(chat=SimpleNamespace(id=owner_id), id=1),
    )
    m_alert = AsyncMock()
    with (
        patch.object(media_tools_mod, "safe_callback_answer", m_alert),
        patch.object(media_tools_mod, "clean_inactive_workspace_dirs") as m_clean,
    ):
        await media_tools_mod.disk_callback(None, query)

    m_alert.assert_awaited_once()
    assert "Cannot clean" in m_alert.call_args.args[1]
    m_clean.assert_not_called()

    # Direct clean_inactive_workspace_dirs call protects active_out + downloads/ss_*, removes stale_dl
    removed, _ = os_utils.clean_inactive_workspace_dirs(
        dirs=[str(dl_dir), str(enc_dir)], preserve_journal=True
    )
    assert removed >= 1
    assert active_out.exists()
    assert (ss_dir / "frame_01.jpg").exists()
    assert not stale_dl.exists()


@pytest.mark.asyncio
async def test_f12_qundo_excludes_jobs_completed_after_snapshot():
    """F12: /qundo must never resurrect jobs completed/skipped strictly after the undo snapshot."""
    q0 = (-1001, 1001)
    q_done = (-1001, 1002)
    q_bulk_removed = (-1001, 1003)
    _bot.queue.clear()
    _bot.queue[q0] = _make_queue_entry("active.mkv", 1001)
    _bot.queue[q_done] = _make_queue_entry("finished_later.mkv", 1002)
    _bot.queue[q_bulk_removed] = _make_queue_entry("removed_by_bulk.mkv", 1003)

    queue_query.save_queue_undo_snapshot(_bot.queue, _bot.queue_meta, label="bulk delete", deleted_keys={q_bulk_removed})

    # Simulate bulk mutation removing q_bulk_removed
    _bot.queue.pop(q_bulk_removed, None)
    # Simulate q_done finishing and being skipped after snapshot
    transcode.skip(q_done)
    assert q_done not in _bot.queue

    ev = _make_owner_event()
    with (
        patch.object(queue_handler_mod, "save2db_queue_and_batches", AsyncMock()),
        patch.object(queue_handler_mod, "reply_message", AsyncMock()),
    ):
        await queue_handler_mod.qundo_cmd(ev, "", None)

    assert q0 in _bot.queue
    assert q_bulk_removed in _bot.queue
    assert q_done not in _bot.queue, "Completed job after snapshot must NOT be resurrected by /qundo"


@pytest.mark.asyncio
async def test_f13_edit_queue_rejects_active_id_and_in_flight_qids():
    """F13: /queue -e rejects edits to Stage 2 active_id, Stage 3 in_flight_qids, and active slot 0."""
    q0 = (-1001, 1101)
    q1 = (-1001, 1102)
    q2 = (-1001, 1103)
    _bot.queue.clear()
    _bot.queue[q0] = _make_queue_entry("s2_active.mkv", 1101)
    _bot.queue[q1] = _make_queue_entry("s3_inflight.mkv", 1102)
    _bot.queue[q2] = _make_queue_entry("pending.mkv", 1103)

    transcode.einfo.queue_id = q0
    pipeline_mod.upload_pipeline._in_flight_qids.add(q1)

    ev0 = _make_owner_event()
    await queue_handler_mod.edit_queue(ev0, "0 -d renamed.mkv", None)
    assert "Cannot edit an active or in-flight queue item." in ev0.reply.call_args.args[0]

    ev1 = _make_owner_event()
    await queue_handler_mod.edit_queue(ev1, "1 -d renamed.mkv", None)
    assert "Cannot edit an active or in-flight queue item." in ev1.reply.call_args.args[0]

    # When Stage 2 einfo.queue_id is None but Stage 3 is active, slot 0 is still protected
    transcode.einfo.queue_id = None
    ev0_s3 = _make_owner_event()
    await queue_handler_mod.edit_queue(ev0_s3, "0 -d renamed.mkv", None)
    assert "Cannot edit an active or in-flight queue item." in ev0_s3.reply.call_args.args[0]

    # Pending q2 edit still succeeds
    ev2 = _make_owner_event()
    with patch.object(queue_handler_mod, "save2db", AsyncMock()):
        await queue_handler_mod.edit_queue(ev2, "2 -d edited_pending.mkv", None)
    assert "Edited queued item successfully." in ev2.reply.call_args.args[0]
    assert _bot.queue[q2][0] == "edited_pending.mkv"


@pytest.mark.asyncio
async def test_f14_qfilter_excludes_in_flight_qids():
    """F14 (Track 2B F15): /qfilter preview and bulk execution exclude Stage 3 in_flight_qids."""
    q0 = (-1001, 1201)
    q1 = (-1001, 1202)
    q2 = (-1001, 1203)
    _bot.queue.clear()
    _bot.queue[q0] = _make_queue_entry("slot0.mkv", 1201)
    _bot.queue[q1] = _make_queue_entry("uploading.mkv", 1202)
    _bot.queue[q2] = _make_queue_entry("pending.mkv", 1203)

    pipeline_mod.upload_pipeline._in_flight_qids.add(q1)

    ev = _make_owner_event()
    replies: list[str] = []

    async def _cap_reply(_ev, text, **_kw):
        replies.append(text)

    with patch.object(queue_handler_mod, "reply_message", side_effect=_cap_reply):
        await queue_handler_mod.qfilter_cmd(ev, ".mkv", None)

    assert replies
    assert "uploading.mkv" not in replies[0]
    assert "slot0.mkv" not in replies[0]
    assert "pending.mkv" in replies[0]

    # Bulk action also respects in_flight_qids via match_queue_items
    with patch.object(queue_handler_mod, "save2db_queue_and_batches", AsyncMock(return_value=True)):
        ok, _msg, count = await queue_handler_mod._execute_bulk_queue_action(
            action="del",
            expr=".mkv",
            actor_id=int(str(conf.OWNER).split()[0]),
        )
    assert ok is True
    assert count == 1
    assert q1 in _bot.queue
    assert q2 not in _bot.queue


@pytest.mark.asyncio
async def test_f15_quiet_mode_force_dup_isolates_stage3_cancel_token_from_stage2_enc_id():
    """F15 (Track 2B F14): Quiet Mode (msg_p=None) + force_dup assigns isolated Stage 3 cancel_token
    so cancelling Stage 2 enc_id does not cancel Stage 3 upload, and cleanup removes both markers."""
    enc_id = "-1001:dup_force01"
    ctx = pipeline_mod.UploadJobContext(
        queue_id=(-1001, "dup_force01"),
        chat_id=-1001,
        target_chat_id=-1001,
        target_c_id=-1001,
        enc_id=enc_id,
        log_enc_id=None,
        name="ep_dup.mkv",
        fname="ep_dup_out.mkv",
        out="encode/ep_dup_out.mkv",
        dl_to_clean=None,
        dl_client=None,
        used_prefetch=False,
        thumb_path=None,
        org_size=100,
        out_size=50,
        meta={},
        job_val=_make_queue_entry("ep_dup.mkv", "dup_force01"),
        message=None,
        msg_p=None,
        msg_t=None,
        op=None,
        sender_id=123,
        sender_id_num=123,
        caption="cap",
    )

    assert ctx.cancel_token is not None
    assert ctx.cancel_token != ctx.enc_id
    assert ctx.cancel_token.startswith(f"s3:{enc_id}:")

    # Cancelling Stage 2 enc_id must NOT cancel Stage 3 upload using ctx.cancel_token
    bot_utils.enc_canceller()[enc_id] = True
    bot_utils.u_cancelled().append(enc_id)

    seen_ids: list[str] = []

    async def _fake_tg_upload(filepath, chat_id, reply_msg, thumb, caption, message, sender_id, _id, **_kw):
        seen_ids.append(_id)
        if bot_utils.enc_canceller().get(_id) or _id in bot_utils.u_cancelled():
            return UploadResult(destination="telegram", success=False, state="CANCELLED", retryable=False)
        return UploadResult(destination="telegram", success=True, state="DONE", message=MagicMock())

    with patch.object(coordinator_mod, "_upload_telegram", side_effect=_fake_tg_upload):
        res_ok = await coordinator_mod.upload_to_all(
            filepath=ctx.out,
            chat_id=ctx.target_chat_id,
            reply_msg=None,
            thumb=None,
            caption="cap",
            message=None,
            sender_id=123,
            _id=ctx.enc_id,
            title=ctx.name,
            targets=["telegram"],
            cancel_token=ctx.cancel_token,
        )
    assert res_ok.telegram is not None and res_ok.telegram.success is True
    assert seen_ids == [ctx.cancel_token]

    # Cancelling ctx.cancel_token directly DOES cancel Stage 3
    bot_utils.enc_canceller()[ctx.cancel_token] = True
    with patch.object(coordinator_mod, "_upload_telegram", side_effect=_fake_tg_upload):
        res_cancelled = await coordinator_mod.upload_to_all(
            filepath=ctx.out,
            chat_id=ctx.target_chat_id,
            reply_msg=None,
            thumb=None,
            caption="cap",
            message=None,
            sender_id=123,
            _id=ctx.enc_id,
            title=ctx.name,
            targets=["telegram"],
            cancel_token=ctx.cancel_token,
        )
    assert res_cancelled.telegram is not None and res_cancelled.telegram.state == "CANCELLED"

    pipeline_mod.UploadPipelineManager._cleanup_cancel_markers(ctx)
    assert ctx.enc_id not in bot_utils.enc_canceller()
    assert ctx.cancel_token not in bot_utils.enc_canceller()
    assert ctx.enc_id not in bot_utils.u_cancelled()


# ======================================================================
# F31–F36: TelegramGate & Bot Commands
# ======================================================================


@pytest.mark.asyncio
async def test_f31_tg_gate_execute_handles_flood_premium_wait():
    """F31: TelegramGate.execute() handles pyrogram.errors.FloodPremiumWait with retry & raise_on_flood=False."""
    gate = TelegramGate(max_concurrent=2, min_interval=0.0, jitter=0.0)
    fpw = pyro_errors.FloodPremiumWait(value=1)

    send_fn = AsyncMock(side_effect=[fpw, "sent_ok"])
    send_fn.__name__ = "send_message"

    with (
        patch.object(gate, "record_flood_wait", AsyncMock()) as m_rec,
        patch("bot.utils.tg_gate.asyncio.sleep", AsyncMock()),
    ):
        res = await gate.execute(send_fn, chat_id=123, text="hi", max_retries=2, max_wait=5.0)

    assert res == "sent_ok"
    m_rec.assert_awaited_once()
    assert m_rec.call_args.args[0] == 1.0

    # With raise_on_flood=False, returns None without raising
    send_fn_fail = AsyncMock(side_effect=pyro_errors.FloodPremiumWait(value=2))
    send_fn_fail.__name__ = "send_message"
    with patch.object(gate, "record_flood_wait", AsyncMock()):
        res2 = await gate.execute(send_fn_fail, raise_on_flood=False)
    assert res2 is None


@pytest.mark.asyncio
async def test_f32_sync_client_getfile_semaphores_inplace_resize_with_active_holder_and_waiter():
    """F32: _sync_client_getfile_semaphores resizes cli.get_file_semaphore in-place via _adjust_semaphore
    under active holders & waiters without replacing the Semaphore object."""
    mg = TelegramMediaGate(
        download_concurrency=3,
        upload_concurrency=2,
        getfile_concurrency=3,
        getfile_min_interval=0.0,
    )
    orig_sem = asyncio.Semaphore(3)
    cli = SimpleNamespace(get_file_semaphore=orig_sem)
    mg.register_client(cli)

    h1_ready = asyncio.Event()
    h2_ready = asyncio.Event()
    h3_ready = asyncio.Event()
    release_h1 = asyncio.Event()
    release_h2 = asyncio.Event()
    release_h3 = asyncio.Event()
    waiter_acquired = asyncio.Event()

    async def _holder(ready_ev, rel_ev):
        async with cli.get_file_semaphore:
            ready_ev.set()
            await rel_ev.wait()

    async def _waiter():
        async with cli.get_file_semaphore:
            waiter_acquired.set()

    t1 = asyncio.create_task(_holder(h1_ready, release_h1))
    t2 = asyncio.create_task(_holder(h2_ready, release_h2))
    t3 = asyncio.create_task(_holder(h3_ready, release_h3))
    await asyncio.gather(h1_ready.wait(), h2_ready.wait(), h3_ready.wait())

    w_task = asyncio.create_task(_waiter())
    await asyncio.sleep(0.02)
    assert not waiter_acquired.is_set()
    assert getattr(orig_sem, "_waiters", None)

    # Shrink concurrency to 1 while 3 holders and 1 waiter are active
    mg.configure(download_concurrency=1, getfile_concurrency=1)
    assert cli.get_file_semaphore is orig_sem, "Semaphore object must be resized in-place, never swapped"

    # Releasing 2 of 3 holders pays release debt (2 -> 0); waiter must remain blocked because 1 holder remains
    release_h1.set()
    release_h2.set()
    await asyncio.gather(t1, t2)
    await asyncio.sleep(0.02)
    assert not waiter_acquired.is_set()

    # Releasing the final 3rd holder frees the single remaining permit for the waiter
    release_h3.set()
    await t3
    await asyncio.wait_for(waiter_acquired.wait(), timeout=1.0)
    await w_task

    # Grow back to 3 and confirm 3 concurrent acquires succeed on the same semaphore
    mg.configure(download_concurrency=3, getfile_concurrency=3)
    assert cli.get_file_semaphore is orig_sem
    acquired_count = 0
    all_three = asyncio.Event()
    release_all = asyncio.Event()

    async def _probe_slot():
        nonlocal acquired_count
        async with cli.get_file_semaphore:
            acquired_count += 1
            if acquired_count == 3:
                all_three.set()
            await release_all.wait()

    probes = [asyncio.create_task(_probe_slot()) for _ in range(3)]
    await asyncio.wait_for(all_three.wait(), timeout=1.0)
    release_all.set()
    await asyncio.gather(*probes)


@pytest.mark.asyncio
async def test_f34_media_uploads_not_blocked_by_control_plane_semaphore(tmp_path):
    """F34: send_document, send_photo, Telethon reply(file=...), and _send_error_document
    all route through media upload slot and are NOT blocked by control-plane self._semaphore."""
    gate = TelegramGate(max_concurrent=1, min_interval=0.0, jitter=0.0)
    ctrl_entered = asyncio.Event()
    release_ctrl = asyncio.Event()

    async def _blocked_control():
        ctrl_entered.set()
        await release_ctrl.wait()
        return "ctrl_done"

    ctrl_task = asyncio.create_task(gate.execute(_blocked_control, method="send_message"))
    await asyncio.wait_for(ctrl_entered.wait(), timeout=1.0)

    # Control-plane semaphore is now saturated (max_concurrent=1).
    # Media-plane calls must complete immediately without waiting for release_ctrl.
    send_document = AsyncMock(return_value="doc_ok")
    send_document.__name__ = "send_document"
    send_photo = AsyncMock(return_value="photo_ok")
    send_photo.__name__ = "send_photo"

    tele_target = MagicMock()
    tele_target.reply = AsyncMock(return_value="tele_file_ok")
    tele_target.reply.__name__ = "reply"

    r_doc = await asyncio.wait_for(
        gate.execute(send_document, chat_id=1, document="a.mkv"), timeout=1.0
    )
    r_photo = await asyncio.wait_for(
        gate.execute(send_photo, chat_id=1, photo="p.jpg"), timeout=1.0
    )
    r_tele = await asyncio.wait_for(
        gate.execute(tele_target.reply, "err", file="err.txt"), timeout=1.0
    )
    assert r_doc == "doc_ok"
    assert r_photo == "photo_ok"
    assert r_tele == "tele_file_ok"

    # Also verify msg_utils.report_encode_status._send_error_document uses tg_gate.media_upload_slot()
    # when global tg_gate._semaphore is completely saturated!
    owner_id = int(str(conf.OWNER).split()[0])
    orig_global_sem = tg_gate._semaphore
    tg_gate._semaphore = asyncio.Semaphore(1)
    try:
        async with tg_gate._semaphore:
            err_target = MagicMock()
            err_target.reply = AsyncMock(return_value=MagicMock(id=555))
            del err_target.reply_document  # force Telethon target.reply(file=...) path
            err_target.chat_id = owner_id
            err_target.id = 10

            old_cwd = os.getcwd()
            os.chdir(tmp_path)
            try:
                with (
                    patch.object(msg_utils, "edit_message", AsyncMock()),
                    patch.object(msg_utils, "reply_message", AsyncMock()),
                    patch.object(msg_utils.asyncio, "sleep", AsyncMock()),
                ):
                    await asyncio.wait_for(
                        msg_utils.report_encode_status(
                            SimpleNamespace(returncode=1),
                            "1:1",
                            b"X" * 4500,
                            err_target,
                            owner_id,
                            file="out.mkv",
                        ),
                        timeout=1.5,
                    )
            finally:
                os.chdir(old_cwd)
            err_target.reply.assert_awaited_once()
            assert err_target.reply.call_args.kwargs.get("force_document") is True
    finally:
        tg_gate._semaphore = orig_global_sem

    release_ctrl.set()
    assert await ctrl_task == "ctrl_done"


def test_f35_build_encode_stats_html_utf16_clamping():
    """F35: build_encode_stats_html keeps stats_html <= 4096 UTF-16 code units even with emojis & huge phase_lines."""
    huge_lines = [f"• 🎬 Phase line #{i}: " + ("🔥" * 40) for i in range(60)]
    html_out = pipeline_mod.build_encode_stats_html(
        display_name="Episode_01_" + ("🎬" * 300) + ".mkv",
        org_s=1_500_000_000,
        out_s=500_000_000,
        per="66.67%",
        phase_lines=huge_lines,
    )
    utf16_units = len(html_out.encode("utf-16-le")) // 2
    assert utf16_units <= 4096
    assert "<b>✅ Encode Complete</b>" in html_out
    assert html_out.count("<blockquote") == html_out.count("</blockquote>")

    # Single oversized line case
    single_huge = pipeline_mod.build_encode_stats_html(
        display_name="sample.mkv",
        org_s=1000,
        out_s=500,
        per="50.00%",
        phase_lines=["🔥" * 3000],
    )
    assert len(single_huge.encode("utf-16-le")) // 2 <= 4096
    assert single_huge.count("<blockquote") == single_huge.count("</blockquote>")


def test_f36_command_pattern_and_build_bot_commands_overlong_suffix(caplog):
    """F36: bot/__main__.py command() builds Cartesian regex matching !download/!upload/!rename,
    and build_bot_commands() skips >32-char suffixed commands instead of falling back to unsuffixed."""
    main_src = (REPO_ROOT / "bot" / "__main__.py").read_text(encoding="utf-8")
    tree = ast.parse(main_src)
    cmd_fn_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "command"
    )
    ns = {
        "re": re,
        "cmd_suffix": "_enc",
        "me": SimpleNamespace(username="EncTestBot"),
    }
    exec(compile(ast.Module(body=[cmd_fn_node], type_ignores=[]), "bot/__main__.py", "exec"), ns)
    command_fn = ns["command"]

    for cmds in (["download", "dl"], ["upload", "ul"], ["rename", "rn"]):
        pat = re.compile(command_fn(cmds, ["/", "!"]))
        for prefix in ("/", "!"):
            for c in cmds:
                assert pat.match(f"{prefix}{c}_enc arg") is not None
                assert pat.match(f"{prefix}{c}_enc@EncTestBot arg") is not None
                assert pat.match(f"{prefix}{c}_enc_extra") is None

    # Verify bot/__main__.py handlers no longer pass duplicate "/" in prefixes
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for dec in node.decorator_list:
                for sub in ast.walk(dec):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "command":
                        if len(sub.args) >= 2 and isinstance(sub.args[1], ast.List):
                            vals = [e.value for e in sub.args[1].elts if isinstance(e, ast.Constant)]
                            assert vals == ["/", "!"], f"Unexpected duplicate prefix in {vals}"

    # Verify build_bot_commands skips >32-char suffixed commands (does not fall back to unsuffixed)
    long_cmd = "a" * 28  # 28 + len("_mybot") = 34 > 32
    with caplog.at_level("WARNING"):
        pairs = bot_commands.build_bot_commands(
            [("start", "Start"), (long_cmd, "Long command")],
            suffix="_mybot",
        )
    assert pairs == [("start_mybot", "Start")]
    assert any("32-char limit" in rec.message for rec in caplog.records)
