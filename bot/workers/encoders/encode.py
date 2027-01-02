from bot.utils.file_io import file_io
from bot.utils.process_lifecycle import reap_child, spawn_child
import asyncio
import os
import re
import shutil
import signal
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import psutil

from bot import LOGS, pyro
from bot.config import _bot, conf
from bot.fun.emojis import enmoji
from bot.utils.bot_utils import (
    code,
    decode,
    enc_canceller,
    get_codec,
    hbs,
    stdr,
    sync_to_async,  # noqa: F401  - compatibility import
)
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.callback_protocol import register_job_token, safe_display_name
from bot.utils.log_utils import logger
from bot.utils.msg_utils import extract_chat_id, extract_client, extract_message_id
from bot.utils.os_utils import get_file_duration
from bot.utils.tg_gate import tg_gate
from bot.utils.time_utils import format_eta_line, format_eta_value
from bot.utils.ui_utils import (
    expandable_quote,
    html_escape,
    render_progress_bar,
    ui_button,
)



from .encode_cmd import (
    _FFMPEG_CMD_PATTERN,
    _FFMPEG_STANDALONE_FLAGS,
    _FFMPEG_VALUE_FLAG_PREFIXES,
    _FFMPEG_VALUE_FLAGS,
    _FFMPEG_WRAPPER_FLAGS_WITH_VAL,
    _FFMPEG_WRAPPERS,
    _cap_colon_param_ints,
    _collapse_unquoted_newlines,
    _find_ffmpeg_output_pos,
    _find_ffmpeg_token_index,
    _merge_colon_params,
    _resolve_ffmpeg_nice,
    _sanitize_cmd,
    apply_cgroup_tune,
    apply_ffmpeg_ionice_args,
    apply_ffmpeg_ionice_command,
    apply_ffmpeg_nice_args,
    apply_ffmpeg_nice_command,
    apply_smart_audio_mode,
    apply_visual_restore,
    build_low_memory_command,
    build_oom_hevc_command,
    prepare_ffmpeg_args,
    prepare_ffmpeg_command,
    sanitize_ffmpeg_template,
)
from .encode_fallback import (
    _HW_PIX_FMTS,
    _HW_PRESET_TO_SW,
    _HW_STRIP_PAIR_FLAGS,
    _HW_TO_SW_CODEC,
    _HW_TUNE_VALUES,
    _MAX_STDERR_BYTES,
    _OOM_STDERR_MARKERS,
    _STRONG_OOM_STDERR_MARKERS,
    _SVTAV1_PRESET_MAP,
    _VIDEO_ENC_STRIP_PAIR_FLAGS,
    _classify_stderr,
    _clean_hw_filter_complex_string,
    _clean_hw_vf_string,
    _cmd_tokens,
    _codec_family,
    _detect_target_hw_codec,
    _extract_stderr_tail,
    _has_unquoted_shell_ops,
    _norm_history_filename,
    _parse_scale_dim_bound,
    _parse_vf_for_smart_remux,
    _split_top_level_colons,
    _split_top_level_semicolons,
    detect_already_encoded_duplicate,
    detect_hw_encoder_failure,
    detect_oom_failure,
    evaluate_output_bloat,
    map_preset_for_sw_codec,
    maybe_prepare_smart_remux,
    rewrite_hw_to_sw_command,
)
from .encode_progress import (
    FFmpegProgressParser,
    FFmpegProgressState,
    StderrProgressParser,
    _buttons_signature,
)

def_enc_msg = "**Currently Encoding {}:**\n└`{}`\n\n{}**⏳This Might Take A While⏳**"

# Max total runtime: 48 hours. Maximum runtime protection for hung processes.
# NOTE: We intentionally do NOT use stderr-based stall detection because
# legitimate HEVC/H.265 encodes can go 30+ minutes without writing to stderr
# while actively processing frames. A false positive here would destroy
# a legitimate long encode. The 48-hour limit is the only automated kill.
_MAX_RUNTIME_S = 48 * 60 * 60  # 172800 seconds = 48 hours


# Registry for active Encoder instances by enc_id / log_enc_id
_ACTIVE_ENCODERS: dict[str, "Encoder"] = {}


def register_encoder(key: str, encoder: "Encoder"):
    if key:
        _ACTIVE_ENCODERS[str(key)] = encoder


def unregister_encoder(key: str):
    if key:
        _ACTIVE_ENCODERS.pop(str(key), None)


def get_active_encoder(key: str) -> Optional["Encoder"]:
    if not key:
        return None
    return _ACTIVE_ENCODERS.get(str(key))


def get_all_active_encoders() -> list["Encoder"]:
    """Return unique currently active Encoder instances."""
    seen = set()
    res = []
    for enc in list(_ACTIVE_ENCODERS.values()):
        if id(enc) not in seen:
            seen.add(id(enc))
            res.append(enc)
    return res


async def kill_all_active_encoders(grace_timeout: float = 10.0):
    """Forcefully terminate all currently registered active FFmpeg encoders and child groups."""
    active = list(set(_ACTIVE_ENCODERS.values()))
    if not active:
        return 0
    if getattr(_bot, "shutting_down", False):
        for enc in active:
            try:
                enc._shutdown_aborted = True
            except Exception:
                pass
    try:
        await asyncio.gather(*(enc._force_kill(grace_timeout=grace_timeout) for enc in active), return_exceptions=True)
    finally:
        governors = [getattr(enc, "_ram_task", None) for enc in active]
        governors = [task for task in governors if isinstance(task, asyncio.Task)]
        for task in governors:
            task.cancel()
        _ACTIVE_ENCODERS.clear()
        await asyncio.gather(*governors, return_exceptions=True)
    return len(active)


class Encoder:
    def __init__(
        self,
        _id,
        sender=None,
        event=None,
        log=None,
        sjob=False,
        duration=None,
        operation="Encoding",
        client=None,
    ):
        self.client = client or extract_client(event, fallback=getattr(sender, "client", None))
        self.enc_id = str(_id)
        self.event = event
        self.log_msg = log
        self.process = None
        self.req_clean = False
        self.sender = sender
        self.sjob = sjob
        log_cid = extract_chat_id(log)
        log_mid = extract_message_id(log)
        self.log_enc_id = f"{log_cid}:{log_mid}" if (self.log_msg and log_cid and log_mid) else None
        self._total_duration = float(duration) if duration else 0.0
        self.operation = operation
        self._stderr_head = bytearray()    # Preserved opening banner/header bytes
        self._stderr_head_bytes = 0
        self._stderr_chunks = bytearray()  # Rolling stderr tail
        self._stderr_total = 0    # Total bytes received
        self._start_time = None
        self._first_output_time = None  # When FFmpeg first produced output
        self._last_output_time = None
        self._watchdog_task = None
        self._stdout_task = None
        self._stderr_task = None
        self._updater_task = None
        self._callback_called = False
        self._progress_parser = FFmpegProgressParser()
        self._stderr_parser = StderrProgressParser()
        self._progress_state = FFmpegProgressState()
        self.dashboard_output_codec: str | None = None
        self.dashboard_preview_id: str | None = None
        self.content_category: str | None = None
        self._stdout_chunks_count = 0
        self._stderr_chunks_count = 0
        self._stderr_progress_count = 0
        self._emoji = enmoji()
        self._out_name = ""
        self._dl_name = ""
        self._a_msg = ""
        self.compact_id = register_job_token(self.enc_id)
        self._c_button = []
        self._event_buttons = []
        self._log_buttons = []
        self._last_event_text = None
        self._last_log_text = None
        self._last_event_buttons_sig = None
        self._last_log_buttons_sig = None
        self._last_event_edit_time = 0.0
        self._last_log_edit_time = 0.0
        self._progress_interval = None
        self.user_id = getattr(sender, "id", None)
        self._is_paused: bool = False
        self._paused_by_window: bool = False
        self._paused_by_disk: bool = False
        self._window_override: bool = False
        self._window_resume_confirm_until: float = 0.0
        self._paused_total_s: float = 0.0
        self._pause_started_at: float | None = None
        self._last_signal_process_missing: bool = False
        self._monotonic_start: float | None = None
        self._input_file: str | None = None
        self._output_file: str | None = None
        self._input_bytes: int = 0
        self._attempt_nonce: str = uuid.uuid4().hex[:4]
        self._killed_by_watchdog: bool = False
        self._shutdown_aborted: bool = False
        self._low_disk_paused: bool = False
        self._last_disk_check_mono: float = time.monotonic()
        self._last_disk_alert_mono: float = 0.0
        self._stall_action: str | None = None
        self._stall_snooze_until: float = 0.0
        self._stall_alert_sent: bool = False
        self._stall_alert_nonce: str | None = None
        self._stall_lock = threading.Lock()
        self._stall_alert_msg: Any = None
        self._stall_detected_since: float | None = None
        self._last_stall_sample: tuple[float, int, float] | None = None
        self._stall_warmup_s: float = 60.0
        self._init_buttons()

    def _init_buttons(self, token: str | None = None):
        w = token if token is not None else self.compact_id
        c_button = [ui_button("❌ Cancel", data=f"skip{w}", style="danger")]
        if self.sjob and ejob.jobs() > 1:
            c_button.append(ui_button("❌ All Jobs", data=f"jskip{w}", style="danger"))
        pause_btn = (
            ui_button("▶️ Resume", data=f"eresume{w}", style="success")
            if self._is_paused
            else ui_button("⏸ Pause", data=f"epause{w}", style="primary")
        )
        self._c_button = c_button
        self._event_buttons = [
            [
                ui_button("ℹ️ Info", data=f"pres{w}"),
                ui_button("📊 Progress", data="stats0"),
                ui_button("🖥 Server", data="stats1"),
            ],
            [pause_btn, *c_button],
        ]
        self._log_buttons = [
            [
                ui_button("ℹ️ Info", data=f"pres{w}"),
                ui_button("📊 Progress", data="stats2"),
            ],
            [pause_btn, ui_button("❌ Cancel", data=f"skip{w}", style="danger")],
        ]

    def __str__(self):
        return "#WIP"

    @property
    def is_cancelled(self) -> bool:
        if getattr(self, "_shutdown_aborted", False):
            return True
        if self.enc_id and enc_canceller().get(self.enc_id):
            return True
        if self.log_enc_id and enc_canceller().get(self.log_enc_id):
            return True
        return False

    async def start(self, cmd):
        self.dashboard_output_codec = None
        # Execute argument lists directly via execve (immune to shell injection);
        # preserve string command path for legacy callers / shell pipelines.
        if isinstance(cmd, (list, tuple)):
            actual_args = prepare_ffmpeg_args(cmd)
            if actual_args and os.path.basename(str(actual_args[0])) == "ffmpeg":
                from bot.utils.video_filters import _detect_cmd_video_target

                codec, _, _ = _detect_cmd_video_target(actual_args)
                if re.fullmatch(r"[a-z0-9_-]{1,40}", codec):
                    self.dashboard_output_codec = codec
            progress_injected = "-progress" in actual_args
            exec_args = apply_ffmpeg_ionice_args(apply_ffmpeg_nice_args(actual_args))
            LOGS.debug(f"[Encoder] START raw_cmd: enc_id={self.enc_id} raw_cmd={_sanitize_cmd(cmd)}")
            LOGS.info(f"[Encoder] START: enc_id={self.enc_id} actual_cmd={_sanitize_cmd(exec_args)} progress_injected={progress_injected}")
            process = await spawn_child(asyncio.create_subprocess_exec,
                *[str(a) for a in exec_args],
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        else:
            actual_cmd = prepare_ffmpeg_command(cmd)
            progress_injected = "-progress" in actual_cmd
            exec_cmd = apply_ffmpeg_ionice_command(apply_ffmpeg_nice_command(actual_cmd))
            LOGS.debug(f"[Encoder] START raw_cmd: enc_id={self.enc_id} raw_cmd={_sanitize_cmd(cmd)}")
            LOGS.info(f"[Encoder] START: enc_id={self.enc_id} actual_cmd={_sanitize_cmd(exec_cmd)} progress_injected={progress_injected}")

            process = await spawn_child(asyncio.create_subprocess_shell,
                exec_cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        self.process = process
        self.dashboard_preview_id = uuid.uuid4().hex
        self.process._encoder = self
        self._start_time = time.time()
        self._monotonic_start = time.monotonic()
        self._paused_total_s = 0.0
        self._pause_started_at = None
        self._is_paused = False
        self._reset_stall_notice()
        self._last_output_time = self._start_time
        register_encoder(self.enc_id, self)
        if self.log_enc_id:
            register_encoder(self.log_enc_id, self)

        LOGS.info(f"[Encoder] PROCESS LAUNCHED: pid={process.pid} enc_id={self.enc_id}")

        # Start stream reader tasks concurrently to avoid pipe deadlocks
        self._stdout_task = asyncio.create_task(self._read_stdout_stream())
        self._stderr_task = asyncio.create_task(self._read_stderr_stream())
        self._watchdog_task = asyncio.create_task(self._watchdog())
        from bot.utils.encode_ram_governor import EncodeRamGovernor, runtime_hooks

        self.ram_governor = EncodeRamGovernor(process.pid, runtime_hooks.get())
        self._ram_task = asyncio.create_task(self.ram_governor.run(), name="encode-ram")
        return process

    async def _read_stdout_stream(self):
        proc = self.process
        if not proc or not proc.stdout:
            LOGS.warning(f"[Encoder] STDOUT reader aborted: proc={proc} has no stdout stream")
            return
        LOGS.debug(f"[Encoder] STDOUT reader started: pid={proc.pid} enc_id={self.enc_id}")
        try:
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                self._stdout_chunks_count += 1
                self._last_output_time = time.time()
                if self._first_output_time is None:
                    self._first_output_time = self._last_output_time
                if self._stdout_chunks_count <= 5 or (self._stdout_chunks_count % 30 == 0):
                    LOGS.debug(f"[Encoder] [PROGRESS STDOUT CHUNK] pid={proc.pid} chunk={self._stdout_chunks_count} len={len(chunk)}")
                self._progress_parser.feed_chunk(chunk, self._progress_state)
            self._progress_parser.flush(self._progress_state)
            LOGS.debug(f"[Encoder] STDOUT reader reached EOF: pid={proc.pid} total_chunks={self._stdout_chunks_count}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            LOGS.error(f"[Encoder] STDOUT reader error: {e}", exc_info=True)

    async def _read_stderr_stream(self):
        """Read stderr with bounded memory and parse live progress fallback."""
        proc = self.process
        if not proc or not proc.stderr:
            LOGS.warning(f"[Encoder] STDERR reader aborted: proc={proc} has no stderr stream")
            return
        LOGS.debug(f"[Encoder] STDERR reader started: pid={proc.pid} enc_id={self.enc_id}")
        head_budget = 8192
        tail_budget = 48640
        try:
            while True:
                chunk = await proc.stderr.read(8192)
                if not chunk:
                    break
                self._stderr_chunks_count += 1
                self._last_output_time = time.time()
                if self._first_output_time is None:
                    self._first_output_time = self._last_output_time
                self._stderr_total += len(chunk)

                # Preserve initial header/banner bytes, then maintain rolling tail
                if self._stderr_head_bytes < head_budget:
                    take = head_budget - self._stderr_head_bytes
                    head_part = chunk[:take]
                    if head_part:
                        self._stderr_head.extend(head_part)
                        self._stderr_head_bytes += len(head_part)
                    tail_part = chunk[take:]
                    if tail_part:
                        self._stderr_chunks.extend(tail_part)
                else:
                    self._stderr_chunks.extend(chunk)

                # Parse live progress from stderr as fallback/supplement
                updated = self._stderr_parser.feed_chunk(chunk, self._progress_state)
                if updated:
                    self._stderr_progress_count += 1
                    if self._stderr_progress_count <= 5 or (self._stderr_progress_count % 30 == 0):
                        LOGS.debug(f"[Encoder] [PROGRESS STDERR CHUNK] pid={proc.pid} prog_tick={self._stderr_progress_count} len={len(chunk)}")

                # Keep rolling tail bounded to tail_budget
                if len(self._stderr_chunks) > tail_budget:
                    del self._stderr_chunks[:-tail_budget]

            LOGS.debug(f"[Encoder] STDERR reader reached EOF: pid={proc.pid} total_chunks={self._stderr_chunks_count} total_bytes={self._stderr_total} progress_ticks={self._stderr_progress_count}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            LOGS.error(f"[Encoder] STDERR reader error: {e}", exc_info=True)

    def _build_stderr_bytes(self) -> bytes:
        head_raw = bytes(self._stderr_head)
        tail_raw = bytes(self._stderr_chunks)
        if not head_raw:
            return tail_raw
        if not tail_raw:
            return head_raw
        retained = len(head_raw) + len(tail_raw)
        if self._stderr_total > retained:
            return head_raw + b"\n... [stderr truncated] ...\n" + tail_raw
        return head_raw + tail_raw

    def get_stderr_text(self):
        """Return captured stderr as text."""
        return self._build_stderr_bytes().decode('utf-8', errors='replace')

    def _get_paused_seconds(self) -> float:
        total = self._paused_total_s
        if self._is_paused and self._pause_started_at is not None:
            total += max(0.0, time.monotonic() - self._pause_started_at)
        return total

    def _get_active_elapsed_seconds(self) -> float:
        if self._monotonic_start is not None:
            wall = max(0.0, time.monotonic() - self._monotonic_start)
        elif self._start_time:
            wall = max(0.0, time.time() - self._start_time)
        else:
            return 0.0
        return max(0.0, wall - self._get_paused_seconds())

    def _signal_process_tree(self, suspend: bool) -> bool:
        """Suspend or resume FFmpeg process tree via psutil, with POSIX process-group fallback."""
        self._last_signal_process_missing = False
        proc = self.process
        if not proc:
            self._last_signal_process_missing = True
            return False
        pid = getattr(proc, "pid", None)
        if not pid:
            self._last_signal_process_missing = True
            return False
        touched = False
        missing_root = False
        try:
            root = psutil.Process(pid)
            children = []
            try:
                children = root.children(recursive=True)
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                children = []
            targets = [root, *children] if suspend else [*reversed(children), root]
            all_missing = True
            for p in targets:
                try:
                    if suspend:
                        p.suspend()
                    else:
                        p.resume()
                    touched = True
                    all_missing = False
                except psutil.NoSuchProcess:
                    continue
                except (psutil.AccessDenied, OSError):
                    all_missing = False
                    continue
            if not touched and all_missing:
                missing_root = True
        except psutil.NoSuchProcess:
            missing_root = True
        except (psutil.AccessDenied, OSError):
            missing_root = False

        if not touched and os.name != "nt" and hasattr(os, "getpgid") and hasattr(os, "killpg"):
            sig_attr = "SIGSTOP" if suspend else "SIGCONT"
            sig_val = getattr(signal, sig_attr, None)
            if sig_val is not None:
                try:
                    os.killpg(os.getpgid(pid), sig_val)
                    touched = True
                    missing_root = False
                except ProcessLookupError:
                    pass
                except (PermissionError, OSError):
                    pass
        self._last_signal_process_missing = bool(not touched and missing_root)
        return touched

    def pause(self) -> bool:
        """Pause the active FFmpeg subprocess tree without terminating it."""
        if not self.process or self.process.returncode is not None:
            return False
        if self._is_paused:
            return True
        if not self._signal_process_tree(suspend=True):
            return False
        self._is_paused = True
        self._reset_stall_notice()
        self._paused_by_window = False
        self._paused_by_disk = False
        self._window_override = False
        self._window_resume_confirm_until = 0.0
        self._pause_started_at = time.monotonic()
        self._init_buttons(self.compact_id)
        LOGS.info(f"[Encoder] PAUSED process pid={getattr(self.process, 'pid', None)} enc_id={self.enc_id}")
        return True

    def resume(self) -> bool:
        """Resume a previously paused FFmpeg subprocess tree and accumulate paused time."""
        if not self._is_paused and self._pause_started_at is None:
            return False
        self._last_signal_process_missing = False
        resumed = self._signal_process_tree(suspend=False)
        proc_exited = self.process is None or getattr(self.process, "returncode", None) is not None
        if not resumed and not (proc_exited or self._last_signal_process_missing):
            LOGS.warning(
                f"[Encoder] FAILED to resume live process pid={getattr(self.process, 'pid', None)} enc_id={self.enc_id}"
            )
            return False
        if self._pause_started_at is not None:
            self._paused_total_s += max(0.0, time.monotonic() - self._pause_started_at)
        self._pause_started_at = None
        self._is_paused = False
        self._reset_stall_notice()
        self._paused_by_window = False
        self._paused_by_disk = False
        self._low_disk_paused = False
        self._window_resume_confirm_until = 0.0
        self._init_buttons(self.compact_id)
        LOGS.info(f"[Encoder] RESUMED process pid={getattr(self.process, 'pid', None)} enc_id={self.enc_id} resumed={resumed}")
        return True

    async def refresh_progress_card(self) -> None:
        """Immediately refresh inline card text and Pause/Resume buttons."""
        event_text, log_text = await asyncio.to_thread(self._format_progress_messages)
        if self.event and event_text:
            try:
                res = await tg_gate.safe_edit_message(
                    self.event,
                    event_text,
                    buttons=self._event_buttons,
                    max_wait=8.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_HIGH,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    self._last_event_text = event_text
                    self._last_event_buttons_sig = _buttons_signature(self._event_buttons)
                    self._last_event_edit_time = time.time()
            except Exception as exc:
                LOGS.warning(f"[Encoder] refresh_progress_card event edit failed: {exc}")
        if self.log_msg and log_text:
            try:
                res = await tg_gate.safe_edit_message(
                    self.log_msg,
                    log_text,
                    buttons=self._log_buttons,
                    max_wait=8.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_HIGH,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    self._last_log_text = log_text
                    self._last_log_buttons_sig = _buttons_signature(self._log_buttons)
                    self._last_log_edit_time = time.time()
            except Exception as exc:
                LOGS.warning(f"[Encoder] refresh_progress_card log edit failed: {exc}")

    def _get_output_file_bytes(self) -> int:
        if not self._output_file:
            return 0
        try:
            return int(os.path.getsize(self._output_file))
        except OSError:
            return 0

    def _sample_process_tree_cpu_seconds(self) -> float:
        pid = getattr(self.process, "pid", None) if self.process else None
        if not pid:
            return 0.0
        total = 0.0
        try:
            root = psutil.Process(int(pid))
            procs = [root]
            try:
                procs.extend(root.children(recursive=True))
            except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                pass
            for proc in procs:
                try:
                    ct = proc.cpu_times()
                    total += float(getattr(ct, "user", 0.0) or 0.0) + float(getattr(ct, "system", 0.0) or 0.0)
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    continue
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, ValueError, TypeError):
            return 0.0
        return total

    def _check_stall(
        self,
        now_mono: float | None = None,
        *,
        stall_timeout_s: float | None = None,
        cpu_seconds: float | None = None,
        allow_new_alert: bool = True,
    ) -> bool:
        """Return True once if active FFmpeg makes zero output/CPU progress for stall_timeout_s."""
        timeout = float(
            stall_timeout_s
            if stall_timeout_s is not None
            else getattr(_bot, "stall_timeout_sec", getattr(conf, "STALL_TIMEOUT_SEC", 300))
        )
        if timeout <= 0 or not self._stall_process_active():
            self._reset_stall_notice()
            return False

        now = time.monotonic() if now_mono is None else float(now_mono)
        if now < self._stall_snooze_until or self._get_active_elapsed_seconds() < self._stall_warmup_s:
            self._reset_stall_notice()
            return False

        out_bytes = max(self._get_output_file_bytes(), int(self._progress_state.total_size or 0))
        cpu_val = (
            float(cpu_seconds)
            if cpu_seconds is not None
            else self._sample_process_tree_cpu_seconds()
        )
        sample = (
            round(float(self._progress_state.get_processed_seconds()), 3),
            out_bytes,
            round(cpu_val, 2),
        )
        # Only short state transitions hold this lock. CPU/disk sampling above
        # remains off-loop in the watchdog. A Telegram callback can claim the
        # alert while the watchdog thread is checking for recovery.
        with self._stall_lock:
            if not self._stall_process_active() or now < self._stall_snooze_until:
                return False
            prev = self._last_stall_sample
            if prev is None or sample[0] > prev[0] or sample[1] > prev[1] or (sample[2] - prev[2]) >= 0.25:
                self._last_stall_sample = sample
                self._stall_detected_since = None
                self._stall_alert_sent = False
                self._stall_alert_nonce = None
                return False

            if self._stall_detected_since is None:
                self._stall_detected_since = now
                return False

            if allow_new_alert and (now - self._stall_detected_since) >= timeout and not self._stall_alert_sent:
                self._stall_alert_sent = True
                # A new stall within the SAME attempt must not reuse buttons
                # from a recovered stall. Legacy attempt-only tokens expire.
                self._stall_alert_nonce = self._attempt_nonce + uuid.uuid4().hex[:12]
                return True
            return False

    def _stall_process_active(self) -> bool:
        return bool(not self.is_cancelled and not self._is_paused and self.process
                    and getattr(self.process, "returncode", None) is None)

    def _reset_stall_notice(self) -> None:
        with self._stall_lock:
            self._stall_detected_since = None
            self._stall_alert_sent = False
            self._stall_alert_nonce = None
            self._last_stall_sample = None

    def is_stall_notice_active(self, nonce: str | None) -> bool:
        with self._stall_lock:
            return bool(nonce and nonce == self._stall_alert_nonce
                        and self._stall_alert_sent and self._stall_process_active())

    async def claim_stall_notice(self, nonce: str | None) -> bool:
        """Refresh evidence and consume an alert once, before acting on it."""
        if not self.is_stall_notice_active(nonce):
            return False
        # Recovery can occur between watchdog ticks or while Telegram edits
        # the card. Do not kill a now-progressing process based on stale data.
        await asyncio.to_thread(self._check_stall, allow_new_alert=False)
        with self._stall_lock:
            if not (nonce and nonce == self._stall_alert_nonce
                    and self._stall_alert_sent and self._stall_process_active()):
                return False
            self._stall_alert_nonce = None
            return True

    def snooze_stall_watchdog(self, seconds: float = 600.0) -> None:
        with self._stall_lock:
            self._stall_snooze_until = time.monotonic() + max(60.0, float(seconds))
            self._stall_detected_since = None
            self._stall_alert_sent = False
            self._stall_alert_nonce = None
            self._last_stall_sample = None

    async def handle_stall_action(self, action: str, canceller: Any = None) -> str:
        act = str(action or "").strip().lower()
        if act == "wait":
            self.snooze_stall_watchdog(600.0)
            return "⏳ <b>Stall Watchdog Snoozed</b> for <code>10m</code>."
        if act == "retry":
            self._stall_action = "retry"
            await self._force_kill()
            return "🔁 <b>Killing stalled FFmpeg and retrying job…</b>"
        if act == "skip":
            self._stall_action = "skip"
            cancel_actor = canceller or self.user_id or "watchdog"
            if self.enc_id:
                enc_canceller()[self.enc_id] = cancel_actor
            if self.log_enc_id:
                enc_canceller()[self.log_enc_id] = cancel_actor
            await self._force_kill()
            return "⏭ <b>Skipped stalled job.</b>"
        return "❓ Unknown watchdog action."

    async def _notify_stall(self) -> None:
        from bot.utils.msg_utils import bc_msg, reply_message

        label = safe_display_name(self._out_name or self._dl_name or self.enc_id)
        proc_s = int(self._progress_state.get_processed_seconds())
        stall_m = max(1, int(round(
            float(getattr(_bot, "stall_timeout_sec", getattr(conf, "STALL_TIMEOUT_SEC", 300))) / 60.0
        )))
        html = (
            f"<b>⚠️ Possible Encode Stall Detected</b>\n"
            f"<code>{label}</code>\n"
            f"• <b>No output/CPU advance for:</b> <code>~{stall_m}m</code>\n"
            f"• <b>Processed:</b> <code>{stdr(proc_s)}</code> | <b>Active Elapsed:</b> <code>{stdr(int(self._get_active_elapsed_seconds()))}</code>\n\n"
            f"<i>Choose an action below (or Wait 10m if a slow filter is warming up).</i>"
        )
        nonce = self._stall_alert_nonce
        if not self.is_stall_notice_active(nonce):
            return
        cb_tok = f"{self.compact_id}:{nonce}"
        buttons = [
            [
                ui_button("🔁 Kill & Retry", data=f"stl_r_{cb_tok}", style="primary"),
                ui_button("⏭ Skip Job", data=f"stl_s_{cb_tok}", style="danger"),
            ],
            [ui_button("⏳ Wait 10m", data=f"stl_w_{cb_tok}", style="default")],
        ]
        target = self.event or self.log_msg
        if target is not None:
            try:
                self._stall_alert_msg = await reply_message(
                    target,
                    html,
                    quote=True,
                    buttons=buttons,
                    parse_mode="html",
                    disable_preview=True,
                )
                return
            except Exception as exc:
                LOGS.warning(f"[Encoder] Stall alert reply failed: {exc}")
        try:
            from bot.utils.msg_utils import convert_buttons_to_pyrogram
            from bot.utils.tg_gate import normalize_parse_mode

            owner_id = int(str(conf.OWNER).split()[0])
            self._stall_alert_msg = await tg_gate.execute(
                pyro.send_message,
                owner_id,
                html,
                reply_markup=convert_buttons_to_pyrogram(buttons),
                parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                disable_web_page_preview=True,
                max_wait=5.0,
                raise_on_flood=False,
            )
        except Exception:
            await bc_msg(html, parse_mode="html")

    async def _check_disk_space_once(self, now_mono: float | None = None) -> bool:
        """Periodic low-disk guard (runs in _watchdog even in QUIET_MODE and re-arms after manual resume)."""
        min_free_cfg = float(getattr(_bot, "disk_min_free_gb", getattr(conf, "DISK_MIN_FREE_GB", 2.0)) or 0.0)
        if min_free_cfg <= 0 or self._is_paused:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        if (now - self._last_disk_check_mono) < 60.0:
            return False
        self._last_disk_check_mono = now
        try:
            from bot.utils.os_utils import check_disk_guard_fast, get_disk_guard_status

            critical_gb = max(0.25, min_free_cfg * 0.5)
            d_stat = await check_disk_guard_fast(get_disk_guard_status, min_free_gb=critical_gb)
            location = "workspace"
            # Railway may mount encode storage independently of the application
            # workspace. Keep its existing guard and also check the destination
            # directory, which already exists even before FFmpeg creates a file.
            output_dir = os.path.normpath(os.path.dirname(self._output_file or "") or ".")
            if d_stat["ok"] and output_dir != ".":
                d_stat = await check_disk_guard_fast(
                    get_disk_guard_status, path=output_dir, min_free_gb=critical_gb
                )
                location = "output storage"
            if d_stat["ok"]:
                self._low_disk_paused = False
                return False
            if self._low_disk_paused or (now - self._last_disk_alert_mono) < 60.0:
                return False
            if self.pause():
                from bot.utils.webhook_utils import emit
                emit("disk_guard", name=self._out_name)
                self._low_disk_paused = True
                self._paused_by_disk = True
                self._last_disk_alert_mono = now
                LOGS.critical(
                    f"[Encoder] Low disk space on {location} ({d_stat['free_gb']:.2f} GB < {critical_gb:.2f} GB) — "
                    f"auto-paused enc_id={self.enc_id}"
                )
                await self.refresh_progress_card()
                alert_html = (
                    f"🚨 <b>Low Disk Space Alert!</b> Only <code>{d_stat['free_gb']:.2f} GB</code> left on {location}.\n"
                    f"FFmpeg paused automatically. Free space with <code>/disk</code> then click <b>Resume</b>."
                )
                target = self.event or self.log_msg
                if target is not None:
                    try:
                        from bot.utils.msg_utils import reply_message

                        await reply_message(target, alert_html, quote=True, parse_mode="html")
                    except Exception:
                        pass
                else:
                    try:
                        from bot.utils.tg_gate import normalize_parse_mode

                        owner_id = int(str(conf.OWNER).split()[0])
                        await tg_gate.execute(
                            pyro.send_message,
                            owner_id,
                            alert_html,
                            parse_mode=normalize_parse_mode("html", is_pyrogram=True),
                            disable_web_page_preview=True,
                            max_wait=5.0,
                            raise_on_flood=False,
                        )
                    except Exception:
                        pass
                return True
        except Exception:
            pass
        return False

    async def _watchdog(self):
        """Background safety net: enforces max runtime, periodic disk guard, and stall detection."""
        try:
            while self.process and self.process.returncode is None:
                await asyncio.sleep(30)
                if not self._start_time and self._monotonic_start is None:
                    continue
                if self._is_paused:
                    self._reset_stall_notice()
                    continue
                if await self._check_disk_space_once():
                    continue
                elapsed = self._get_active_elapsed_seconds()
                if elapsed > _MAX_RUNTIME_S:
                    LOGS.error(
                        f"[Encoder] FFMPEG_MAX_RUNTIME exceeded ({elapsed:.0f}s > {_MAX_RUNTIME_S}s). "
                        f"Killing process. enc_id={self.enc_id}"
                    )
                    self._killed_by_watchdog = True
                    await self._force_kill()
                    return
                if await asyncio.to_thread(self._check_stall):
                    LOGS.warning(f"[Encoder] Stall watchdog triggered for enc_id={self.enc_id}")
                    await self._notify_stall()
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception as e:
            LOGS.error(f"[Encoder] Watchdog error: {e}")

    async def _force_kill(self, grace_timeout: float = 10.0):
        """Forcefully terminate the FFmpeg process and ALL its children.

        Resumes suspended processes first so SIGTERM/SIGKILL never leaves stopped orphans.
        """
        if getattr(_bot, "shutting_down", False):
            self._shutdown_aborted = True
        if not self.process:
            return
        grace = max(0.5, float(grace_timeout or 10.0))
        try:
            if self._is_paused:
                self.resume()
            if self.process.returncode is not None and not any(
                task and not task.done() for task in (self._stdout_task, self._stderr_task)
            ):
                return
            await reap_child(self.process, grace=grace, readers=(
                getattr(self, "_stdout_task", None), getattr(self, "_stderr_task", None)
            ))
        except ProcessLookupError:
            pass

    def _compute_eta_seconds(
        self, processed_s: float, elapsed_s: float
    ) -> int | None:
        """Return estimated remaining seconds, or None if unavailable."""
        duration = self._total_duration
        if not duration or duration <= 0:
            return None
        remaining_s = max(0.0, duration - processed_s)
        if remaining_s <= 0:
            return 0
        state = self._progress_state
        if state.speed_factor and state.speed_factor > 0.01:
            return max(0, int(remaining_s / state.speed_factor))
        if processed_s > 0 and elapsed_s > 2.0:
            rate = processed_s / elapsed_s
            if rate > 0.01:
                return max(0, int(remaining_s / rate))
        return None

    def _compute_size_projection(
        self, pct_val: float | None, is_final: bool = False
    ) -> tuple[int, int | None, float | None] | None:
        """Return measured bytes and a growth-anchored estimate when available."""
        state = self._progress_state
        rc = self.process.returncode if self.process else None
        final = is_final and rc == 0
        if not final and (pct_val is None or pct_val < 2.0):
            return None
        current_bytes = (self._get_output_file_bytes() or state.total_size or 0) if final else (
            state.total_size or self._get_output_file_bytes()
        )
        if current_bytes <= 0:
            return None
        projected_bytes = current_bytes if final else state.estimated_output_bytes(self._total_duration)
        saved_pct = None
        if projected_bytes is not None and self._input_bytes and self._input_bytes > 0:
            saved_pct = ((self._input_bytes - projected_bytes) / self._input_bytes) * 100.0
        return current_bytes, projected_bytes, saved_pct

    def _format_progress_messages(self, is_final: bool = False) -> tuple[str, str]:
        state = self._progress_state
        duration = self._total_duration
        rc = self.process.returncode if self.process else None
        elapsed_s = self._get_active_elapsed_seconds()

        if is_final and rc == 0:
            pct_val = 100.0
            pct_str = "100.0%"
            status_str = "Completed"
            processed_s = duration if duration > 0 else state.get_processed_seconds()
            eta_sec = 0
        else:
            processed_s = state.get_processed_seconds()
            if duration and duration > 0:
                pct_val = (processed_s / duration) * 100.0
                pct_val = max(0.0, min(99.9, pct_val))
                pct_str = f"{pct_val:.1f}%"
            else:
                pct_val = None
                pct_str = "N/A"

            if self._is_paused:
                status_str = "Paused ⏸"
            elif state.out_time_us is not None or state.out_time_ms is not None or state.frame is not None or processed_s > 0:
                status_str = self.operation
            else:
                status_str = "Starting FFmpeg..."

            eta_sec = self._compute_eta_seconds(processed_s, elapsed_s)

        base_eta, clock_suffix = format_eta_value(
            eta_sec,
            paused=self._is_paused and not (is_final and rc == 0),
            show_clock=not (is_final and rc == 0),
        )
        elapsed_str = stdr(max(0, int(elapsed_s)))

        if duration and duration > 0:
            time_str = f"{stdr(int(processed_s))} / {stdr(int(duration))}"
            bar_str = render_progress_bar(pct_val, width=10)
        else:
            time_str = f"{stdr(int(processed_s))} / Unknown"
            bar_str = None

        speed_str = state.speed_str or "N/A"
        fps_str = f"{state.fps:.1f}" if state.fps is not None else "N/A"
        frame_str = str(state.frame) if state.frame is not None else "N/A"
        bitrate_str = state.bitrate or "N/A"

        # Build modern HTML progress card
        prog_lines = []
        if self.content_category == "nsfw":
            prog_lines.append("<b>🔞 Category:</b> <code>NSFW</code>")
        if bar_str:
            prog_lines.append(f"<pre><code>{html_escape(bar_str)} {html_escape(pct_str)}</code></pre>")
        else:
            prog_lines.append(f"<b>📊 Progress:</b> <code>{html_escape(pct_str)}</code>")

        prog_lines.append(
            f"<b>⏱ Elapsed:</b> <code>{html_escape(elapsed_str)}</code> | "
            f"<b>⏳ ETA:</b> <code>{html_escape(base_eta)}</code>{html_escape(clock_suffix)}"
        )

        speed_size_parts = [f"<b>⚡ Speed:</b> <code>{html_escape(speed_str)}</code>"]
        size_proj = self._compute_size_projection(pct_val, is_final=is_final)
        if size_proj is not None:
            cur_b, proj_b, saved_pct = size_proj
            if is_final and rc == 0:
                size_text = hbs(cur_b)
            elif proj_b is not None:
                size_text = f"{hbs(cur_b)} → ~{hbs(proj_b)}"
            else:
                size_text = f"{hbs(cur_b)} (estimating…)"
            if saved_pct is not None:
                size_text += f" ({saved_pct:.1f}% saved)" if saved_pct >= 0 else f" ({-saved_pct:.1f}% larger)"
            speed_size_parts.append(f"<b>💾 Size:</b> <code>{html_escape(size_text)}</code>")
        prog_lines.append(" | ".join(speed_size_parts))

        detail_lines = [f"Time: {time_str}"]
        if fps_str != "N/A":
            detail_lines.append(f"FPS: {fps_str}")
        if frame_str != "N/A":
            detail_lines.append(f"Frame: {frame_str}")
        if bitrate_str != "N/A":
            detail_lines.append(f"Bitrate: {bitrate_str}")
        details_block = expandable_quote("\n".join(detail_lines))
        if details_block:
            prog_lines.append(details_block)

        progress_info = "\n".join(prog_lines)

        safe_out = safe_display_name(self._out_name)
        safe_dl = safe_display_name(self._dl_name)

        event_text = (
            f"<b>🎬 {html_escape(self.operation)} {html_escape(self._emoji)}</b> — <i>{html_escape(status_str)}</i>\n"
            f"<code>{safe_out}</code>\n\n"
            f"{self._a_msg}"
            f"{progress_info}"
        )

        user_tag = (
            f'<a href="tg://user?id={self.user_id}">{html_escape(self.sender.first_name)}</a>'
            if (self.sender and hasattr(self.sender, "first_name"))
            else f"User <code>{self.user_id}</code>"
        )
        log_text = (
            f"<b>👤 User:</b> {user_tag}\n\n"
            f"{self._a_msg}"
            f"<b>🎬 {html_escape(self.operation)}:</b> <code>{safe_out}</code>\n"
            f"<b>📁 Source:</b> <code>{safe_dl}</code>\n\n"
            f"{progress_info}"
        )
        return event_text, log_text

    def get_progress_summary(self, short: bool = False) -> str:
        """Format a compact progress summary suitable for callback query alerts."""
        state = self._progress_state
        duration = self._total_duration
        processed_s = state.get_processed_seconds()
        elapsed_s = self._get_active_elapsed_seconds()
        elapsed_str = stdr(max(0, int(elapsed_s)))

        if duration and duration > 0:
            pct = (processed_s / duration) * 100.0
            pct_str = f"{max(0.0, min(100.0, pct)):.1f}%"
            time_str = f"{stdr(int(processed_s))} / {stdr(int(duration))}"
        else:
            pct_str = "N/A"
            time_str = f"{stdr(int(processed_s))} / Unknown"

        eta_sec = self._compute_eta_seconds(processed_s, elapsed_s)
        eta_str = format_eta_line(eta_sec, paused=self._is_paused, short=True)

        speed = state.speed_str or "N/A"
        fps = f"{state.fps:.1f}" if state.fps is not None else "N/A"
        frame = str(state.frame) if state.frame is not None else "N/A"
        bitrate = state.bitrate or "N/A"

        summary = (
            f"Progress: {pct_str}\n"
            f"Time: {time_str}\n"
            f"Elapsed: {elapsed_str} | ETA: {eta_str}\n"
            f"Speed: {speed} | FPS: {fps}\n"
            f"Frame: {frame} | Bitrate: {bitrate}"
        )
        if self.content_category == "nsfw":
            summary = "🔞 NSFW\n" + summary
        return summary

    async def _progress_updater(self):
        """Record progress milestones and update any usable Telegram targets."""
        if self._progress_interval is not None:
            base_interval = float(self._progress_interval)
        elif self._total_duration and 0 < self._total_duration <= 30.0:
            base_interval = 4.0
        else:
            base_interval = float(getattr(conf, "PROGRESS_UPDATE_INTERVAL", 30.0))

        event_failed = False
        log_failed = False
        tick_count = 0
        logged_milestones = set()

        try:
            while self.process and self.process.returncode is None:
                state = self._progress_state
                duration = self._total_duration
                processed_s = state.get_processed_seconds()
                pct_val = (processed_s / duration) * 100.0 if (duration and duration > 0) else None

                # Adaptive interval: for normal/long encodes near completion (>98%), slow down to avoid FloodWait before final report
                if pct_val is not None and pct_val >= 98.0 and duration and duration > 30.0:
                    current_interval = max(base_interval, 30.0)
                else:
                    current_interval = base_interval

                await asyncio.sleep(current_interval)
                tick_count += 1
                if getattr(_bot, "anomaly_alerts_enabled", False) and processed_s > 0:
                    from bot.utils.smart_ops import check_speed
                    check_speed(state.speed_str, (_bot.encode_history or {}).get("records", []))

                if self.is_cancelled or not self.process or self.process.returncode is not None:
                    break

                # Server-side progress logging must survive deleted or missing
                # Telegram messages. Avoid formatting or RPC work without a target.
                has_target = (
                    (self.event and not event_failed)
                    or (self.log_msg and not log_failed)
                )
                if has_target:
                    event_text, log_text = await asyncio.to_thread(self._format_progress_messages)

                # Progress may advance during both awaits. Read the position
                # again so the milestone and ETA use the current speed.
                state = self._progress_state
                duration = self._total_duration
                processed_s = state.get_processed_seconds()
                pct_val = (processed_s / duration) * 100.0 if (duration and duration > 0) else None
                elapsed_s = self._get_active_elapsed_seconds()
                eta_sec = self._compute_eta_seconds(processed_s, elapsed_s)
                eta_str = stdr(eta_sec) if eta_sec is not None else "N/A"
                if duration and duration > 0 and pct_val is not None:
                    clamped_pct = max(0.0, min(99.9, pct_val))
                    pct_str = f"{clamped_pct:.1f}%"
                    for milestone in (25, 50, 75):
                        if milestone not in logged_milestones and clamped_pct >= milestone:
                            logged_milestones.add(milestone)
                            LOGS.info(
                                f"[Encoder] Milestone {milestone}% | enc_id={self.enc_id} | "
                                f"eta={eta_str} | speed={state.speed_str or 'N/A'}"
                            )
                else:
                    pct_str = "N/A"

                out_time_val = (
                    state.out_time
                    if (state.out_time and state.out_time != "N/A")
                    else (f"{processed_s:.2f}s" if processed_s > 0 else "N/A")
                )
                LOGS.debug(
                    f"[Encoder] PROGRESS UPDATER TICK #{tick_count} "
                    f"source={getattr(state, 'source', 'none')} out_time={out_time_val} "
                    f"pct={pct_str} eta={eta_str} speed={state.speed_str or 'N/A'} "
                    f"fps={state.fps if state.fps is not None else 'N/A'}"
                )

                if not has_target:
                    continue

                now = time.time()
                event_btn_sig = _buttons_signature(self._event_buttons)
                event_changed = (
                    event_text != self._last_event_text
                    or event_btn_sig != self._last_event_buttons_sig
                )
                event_edited_this_tick = False
                if self.event and not event_failed and event_changed:
                    try:
                        LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT START")
                        res = await tg_gate.safe_edit_message(
                            self.event,
                            event_text,
                            buttons=self._event_buttons,
                            min_interval=0.0,
                            max_wait=0.0,
                            raise_on_flood=False,
                            priority=tg_gate.PRIORITY_LOW,
                            parse_mode="html",
                            disable_preview=True,
                        )
                        if res is not None:
                            LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SUCCESS")
                            self._last_event_text = event_text
                            self._last_event_buttons_sig = event_btn_sig
                            self._last_event_edit_time = now
                            event_edited_this_tick = True
                        else:
                            LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SKIPPED/THROTTLED")
                    except Exception as e:
                        err_str = str(e).lower()
                        if any(k in err_str for k in ["message_id_invalid", "message_not_found", "chat_not_found"]):
                            event_failed = True
                        LOGS.warning(f"[Encoder] TELEGRAM PROGRESS EDIT FAILED: {e}")

                log_btn_sig = _buttons_signature(self._log_buttons)
                log_changed = bool(log_text) and (
                    log_text != self._last_log_text
                    or log_btn_sig != self._last_log_buttons_sig
                )
                if self.log_msg and not log_failed and log_changed:
                    if event_edited_this_tick:
                        await asyncio.sleep(2.1)
                        if not self.process or self.process.returncode is not None:
                            break
                    try:
                        LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT START")
                        res = await tg_gate.safe_edit_message(
                            self.log_msg,
                            log_text,
                            buttons=self._log_buttons,
                            min_interval=0.0,
                            max_wait=0.0,
                            raise_on_flood=False,
                            priority=tg_gate.PRIORITY_LOW,
                            parse_mode="html",
                            disable_preview=True,
                        )
                        if res is not None:
                            LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SUCCESS")
                            self._last_log_text = log_text
                            self._last_log_buttons_sig = log_btn_sig
                            self._last_log_edit_time = now
                        else:
                            LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SKIPPED/THROTTLED")
                    except Exception as e:
                        err_str = str(e).lower()
                        if any(k in err_str for k in ["message_id_invalid", "message_not_found", "chat_not_found"]):
                            log_failed = True
                        LOGS.warning(f"[Encoder] TELEGRAM LOG PROGRESS EDIT FAILED: {e}")

        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except Exception as e:
            LOGS.error(f"[Encoder] Progress updater error: {e}")

    async def _send_final_progress(self):
        """Send final 100% progress update upon successful completion."""
        if not self._callback_called:
            return
        if not self.event and not self.log_msg:
            return
        try:
            event_text, log_text = await asyncio.to_thread(self._format_progress_messages, is_final=True)
            if self.event and event_text:
                LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT START")
                res = await tg_gate.safe_edit_message(
                    self.event,
                    event_text,
                    buttons=self._event_buttons,
                    max_wait=3.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SUCCESS")
                    self._last_event_text = event_text
                    self._last_event_buttons_sig = _buttons_signature(self._event_buttons)
                    self._last_event_edit_time = time.time()
                else:
                    LOGS.debug("[Encoder] TELEGRAM FINAL PROGRESS EDIT SKIPPED/THROTTLED")
            if self.log_msg and log_text:
                LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT START")
                res = await tg_gate.safe_edit_message(
                    self.log_msg,
                    log_text,
                    buttons=self._log_buttons,
                    max_wait=3.0,
                    raise_on_flood=False,
                    priority=tg_gate.PRIORITY_P1_IMPORTANT,
                    force=True,
                    parse_mode="html",
                    disable_preview=True,
                )
                if res is not None:
                    LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SUCCESS")
                    self._last_log_text = log_text
                    self._last_log_buttons_sig = _buttons_signature(self._log_buttons)
                    self._last_log_edit_time = time.time()
                else:
                    LOGS.debug("[Encoder] TELEGRAM FINAL LOG PROGRESS EDIT SKIPPED/THROTTLED")
        except Exception as e:
            LOGS.warning(f"[Encoder] TELEGRAM FINAL PROGRESS EDIT FAILED: {e}")

    async def callback(self, dl, en, event, user, text=def_enc_msg, stime=None):
        try:
            self.req_clean = True
            self.event = event
            self.user_id = user
            self._callback_called = True
            self._input_file = dl
            self._output_file = en
            governor = getattr(self, "ram_governor", None)
            if governor and governor.hooks is None:
                governor.input.path = str(dl or "")
                governor.output.path = str(en or "")
            self._input_bytes = 0
            if dl:
                try:
                    self._input_bytes = int(await file_io(os.path.getsize, dl))
                except OSError:
                    self._input_bytes = 0
            if stime:
                self._start_time = stime
            code(self.process, dl, en, user, stime, self.enc_id)
            out = (os.path.split(en))[1]
            self._out_name = out
            self._dl_name = (os.path.split(dl))[1]

            if "Muxing" in text:
                self.operation = "Muxing"

            wah = self.compact_id
            codec_val = (await get_codec(ejob.pending())) if ejob.pending() else ""
            safe_codec = safe_display_name(codec_val)
            a_msg = (
                f"<b>{html_escape(ejob.get_pending_pos())} Job</b>\n└ <code>{safe_codec}</code>\n\n"
                if self.sjob and ejob.get_pending_pos()
                else ""
            )
            self._a_msg = a_msg
            self._init_buttons(wah)

            # If total duration not yet determined, probe from dl
            if (self._total_duration is None or self._total_duration <= 0) and dl and await file_io(Path(dl).is_file):
                try:
                    self._total_duration = await get_file_duration(dl)
                except Exception:
                    pass

            event_text, log_text = await asyncio.to_thread(self._format_progress_messages)

            if event:
                try:
                    LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT START")
                    res = await tg_gate.safe_edit_message(
                        event,
                        event_text,
                        buttons=self._event_buttons,
                        max_wait=5.0,
                        raise_on_flood=False,
                        priority=tg_gate.PRIORITY_NORMAL,
                        force=True,
                        parse_mode="html",
                        disable_preview=True,
                    )
                    if res is not None:
                        LOGS.debug("[Encoder] TELEGRAM PROGRESS EDIT SUCCESS")
                        self._last_event_text = event_text
                        self._last_event_buttons_sig = _buttons_signature(self._event_buttons)
                        self._last_event_edit_time = time.time()
                    else:
                        LOGS.debug("[Encoder] TELEGRAM INITIAL PROGRESS EDIT SKIPPED/THROTTLED")
                except Exception as e:
                    LOGS.warning(f"[Encoder] TELEGRAM PROGRESS EDIT FAILED: {e}")

            if self.log_msg and self.sender:
                code(self.process, dl, en, user, stime, self.log_enc_id)
                register_encoder(self.log_enc_id, self)
                try:
                    LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT START")
                    res = await tg_gate.safe_edit_message(
                        self.log_msg,
                        log_text,
                        buttons=self._log_buttons,
                        max_wait=5.0,
                        raise_on_flood=False,
                        priority=tg_gate.PRIORITY_NORMAL,
                        force=True,
                        parse_mode="html",
                        disable_preview=True,
                    )
                    if res is not None:
                        LOGS.debug("[Encoder] TELEGRAM LOG PROGRESS EDIT SUCCESS")
                        self._last_log_text = log_text
                        self._last_log_buttons_sig = _buttons_signature(self._log_buttons)
                        self._last_log_edit_time = time.time()
                    else:
                        LOGS.debug("[Encoder] TELEGRAM INITIAL LOG PROGRESS EDIT SKIPPED/THROTTLED")
                except Exception as e:
                    LOGS.warning(f"[Encoder] TELEGRAM LOG PROGRESS EDIT FAILED: {e}")

            # Start periodic updater task
            if self._updater_task is None or self._updater_task.done():
                self._updater_task = asyncio.create_task(self._progress_updater())

        except Exception as _exc:
            await logger(_exc)

    async def _cleanup_runtime_state(self):
        """Cancel helper tasks and release encoder registrations/tokens."""
        if getattr(self, "_is_paused", False):
            try:
                self.resume()
            except Exception:
                pass
        tasks = [
            t
            for t in (
                getattr(self, "_ram_task", None),
                getattr(self, "_updater_task", None),
                getattr(self, "_watchdog_task", None),
                getattr(self, "_stdout_task", None),
                getattr(self, "_stderr_task", None),
            )
            if t and t is not asyncio.current_task()
        ]
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if getattr(self, "enc_id", None):
                unregister_encoder(self.enc_id)
            if getattr(self, "log_enc_id", None):
                unregister_encoder(self.log_enc_id)
            if getattr(self, "req_clean", False):
                decode(self.enc_id, pop=True)
                if getattr(self, "log_enc_id", None):
                    decode(self.log_enc_id, pop=True)

    async def abort_unawaited(self, grace_timeout: float = 10.0):
        """Force-kill and release runtime resources if aborted after start() before await_completion()."""
        try:
            await self._force_kill(grace_timeout=grace_timeout)
        finally:
            await self._cleanup_runtime_state()

    async def await_completion(self):
        """Wait for FFmpeg to complete, with guaranteed cleanup.

        Returns: (stdout, stderr) as bytes.

        After this returns:
        - self.process.returncode is set
        - stderr is captured and bounded in memory
        - the watchdog is cancelled
        - stdout and updater tasks are cancelled/stopped
        - the process is cleaned up
        """
        try:
            # Ensure readers are running if not already started
            if self._stderr_task is None or self._stderr_task.done():
                self._stderr_task = asyncio.create_task(self._read_stderr_stream())
            if self._stdout_task is None or self._stdout_task.done():
                self._stdout_task = asyncio.create_task(self._read_stdout_stream())

            # Wait for process to finish
            await self.process.wait()

            # Ensure readers finish
            for task in (self._stderr_task, self._stdout_task):
                if task and not task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(task), timeout=5)
                    except (TimeoutError, Exception):
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass

            if self.process.returncode is None:
                LOGS.error(
                    f"[Encoder] Process has no returncode after wait(). "
                    f"Force killing. enc_id={self.enc_id}"
                )
                await self._force_kill()

            # If successful, do final 100% progress update before updater stops
            if self.process.returncode == 0:
                self._progress_state.progress = "end"
                try:
                    await self._send_final_progress()
                except Exception as e:
                    LOGS.warning(f"[Encoder] Failed to send final progress: {e}")

            stdout_data = b""
            stderr_data = self._build_stderr_bytes()
            return (stdout_data, stderr_data)

        except asyncio.CancelledError:
            LOGS.warning(f"[Encoder] await_completion cancelled; killing FFmpeg process enc_id={self.enc_id}")
            try:
                grace = 1.2 if getattr(_bot, "shutting_down", False) else 10.0
                await self._force_kill(grace_timeout=grace)
            except Exception:
                pass
            raise
        except Exception as e:
            LOGS.error(f"[Encoder] await_completion error: {e}")
            await self._force_kill()
            return (b'', b'')
        finally:
            await self._cleanup_runtime_state()

__all__ = [
    "Encoder",
    "FFmpegProgressParser",
    "FFmpegProgressState",
    "StderrProgressParser",
    "_ACTIVE_ENCODERS",
    "_FFMPEG_CMD_PATTERN",
    "_FFMPEG_STANDALONE_FLAGS",
    "_FFMPEG_VALUE_FLAG_PREFIXES",
    "_FFMPEG_VALUE_FLAGS",
    "_FFMPEG_WRAPPER_FLAGS_WITH_VAL",
    "_FFMPEG_WRAPPERS",
    "_HW_PIX_FMTS",
    "_HW_PRESET_TO_SW",
    "_HW_STRIP_PAIR_FLAGS",
    "_HW_TO_SW_CODEC",
    "_HW_TUNE_VALUES",
    "_MAX_RUNTIME_S",
    "_MAX_STDERR_BYTES",
    "_OOM_STDERR_MARKERS",
    "_STRONG_OOM_STDERR_MARKERS",
    "_SVTAV1_PRESET_MAP",
    "_VIDEO_ENC_STRIP_PAIR_FLAGS",
    "_buttons_signature",
    "_cap_colon_param_ints",
    "_classify_stderr",
    "_clean_hw_filter_complex_string",
    "_clean_hw_vf_string",
    "_cmd_tokens",
    "_codec_family",
    "_collapse_unquoted_newlines",
    "_detect_target_hw_codec",
    "_extract_stderr_tail",
    "_find_ffmpeg_output_pos",
    "_find_ffmpeg_token_index",
    "_has_unquoted_shell_ops",
    "_merge_colon_params",
    "_norm_history_filename",
    "_parse_scale_dim_bound",
    "_parse_vf_for_smart_remux",
    "_resolve_ffmpeg_nice",
    "_sanitize_cmd",
    "_split_top_level_colons",
    "_split_top_level_semicolons",
    "apply_cgroup_tune",
    "apply_ffmpeg_ionice_args",
    "apply_ffmpeg_ionice_command",
    "apply_ffmpeg_nice_args",
    "apply_ffmpeg_nice_command",
    "apply_smart_audio_mode",
    "apply_visual_restore",
    "build_low_memory_command",
    "build_oom_hevc_command",
    "def_enc_msg",
    "detect_already_encoded_duplicate",
    "detect_hw_encoder_failure",
    "detect_oom_failure",
    "evaluate_output_bloat",
    "get_active_encoder",
    "get_all_active_encoders",
    "kill_all_active_encoders",
    "map_preset_for_sw_codec",
    "maybe_prepare_smart_remux",
    "prepare_ffmpeg_args",
    "prepare_ffmpeg_command",
    "register_encoder",
    "rewrite_hw_to_sw_command",
    "sanitize_ffmpeg_template",
    "shutil",
    "sys",
    "unregister_encoder",
]
