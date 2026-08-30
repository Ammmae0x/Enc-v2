import asyncio
import os
import signal
import time

from bot import Button, LOGS
from bot.config import conf
from bot.fun.emojis import enmoji
from bot.utils.bot_utils import code, decode
from bot.utils.bot_utils import encode_job as ejob
from bot.utils.bot_utils import get_codec
from bot.utils.log_utils import logger

def_enc_msg = "**Currently Encoding {}:**\n└`{}`\n\n{}**⏳This Might Take A While⏳**"

# Max bytes to retain from FFmpeg stderr for diagnostics.
# Prevents unbounded memory growth on long/verbose encodes.
_MAX_STDERR_BYTES = 65536

# Max total runtime: 48 hours. Maximum runtime protection for hung processes.
# NOTE: We intentionally do NOT use stderr-based stall detection because
# legitimate HEVC/H.265 encodes can go 30+ minutes without writing to stderr
# while actively processing frames. A false positive here would destroy
# a legitimate long encode. The 48-hour limit is the only automated kill.
_MAX_RUNTIME_S = 48 * 60 * 60  # 172800 seconds = 48 hours


def _extract_stderr_tail(stderr_bytes, max_bytes=_MAX_STDERR_BYTES):
    """Extract the most useful diagnostic portion of FFmpeg stderr.

    Retention strategy when stderr exceeds max_bytes:
    - Keep the first ~4KB (startup/version/encoder detection)
    - Keep the last ~48KB (actual errors are near the end)
    - Extract any lines containing error keywords from the middle

    This ensures bounded RAM while preserving root-cause diagnostics.
    """
    if not stderr_bytes:
        return b''
    if len(stderr_bytes) <= max_bytes:
        return stderr_bytes

    head_budget = 4096
    tail_budget = max_bytes - head_budget - 4096  # reserve 4KB for error lines
    head = stderr_bytes[:head_budget]
    tail = stderr_bytes[-tail_budget:]

    # Extract error-relevant lines from the middle section
    middle = stderr_bytes[head_budget:-tail_budget]
    error_keywords = [
        b'error', b'invalid', b'failed', b'unable',
        b'could not', b'not found', b'no such',
        b'permission denied', b'disk full',
    ]
    error_lines = []
    for line in middle.split(b'\n'):
        line_lower = line.lower()
        if any(kw in line_lower for kw in error_keywords):
            error_lines.append(line)
    error_section = b'\n'.join(error_lines[:50])  # cap at 50 error lines

    # Combine: head + error lines + tail
    result = head
    if error_section:
        result += b'\n... [middle omitted, error lines preserved] ...\n' + error_section
    result += b'\n... [tail] ...\n' + tail
    return result


def _classify_stderr(stderr_text):
    """Classify FFmpeg failure based on stderr keywords.
    Returns a tuple (error_type, detail_line).

    Classification is conservative: keywords that appear in normal FFmpeg
    informational output (e.g. 'Stream mapping:', stream codec descriptions)
    are NOT used as classifiers.  Only keywords that are unambiguously
    associated with a specific failure mode are matched.
    """
    if not stderr_text:
        return ("UNKNOWN", "No FFmpeg output captured")

    text_lower = stderr_text.lower()
    lines = stderr_text.splitlines()

    # Find the most informative error line (search backwards)
    detail_line = ""
    for line in reversed(lines):
        ll = line.lower().strip()
        if any(kw in ll for kw in ['error', 'invalid', 'failed', 'unable',
                                    'could not', 'not found', 'no such',
                                    'conversion failed', 'permission denied',
                                    'disk full']):
            detail_line = line.strip()
            break
    if not detail_line and lines:
        detail_line = lines[-1].strip()

    # --- INPUT errors: file/source problems ---
    if any(kw in text_lower for kw in ['no such file', 'no input file',
                                        'unable to open input']):
        return ("INPUT_ERROR", detail_line)

    # --- DECODER errors: codec/format decode failures ---
    # NOTE: 'codec' alone is NOT used — it appears in normal stream info.
    if any(kw in text_lower for kw in ['no decoder', 'decoder error',
                                        'pixel format', 'bit depth',
                                        'could not open codec']):
        return ("DECODER_ERROR", detail_line)

    # --- FILTER errors: filter graph failures ---
    # NOTE: 'format' alone is NOT used — it appears in stream info.
    if any(kw in text_lower for kw in ['buffersink', 'filter error',
                                        'setsar', 'setpts',
                                        'Invalid filter', 'filtergraph']):
        return ("FILTER_ERROR", detail_line)

    # --- ENCODER errors: encoding failures ---
    if any(kw in text_lower for kw in ['encoder error', 'Encoder not found',
                                        'libx265', 'libx264', 'libsvtav1',
                                        'Error opening output codec']):
        return ("ENCODER_ERROR", detail_line)

    # --- MUX errors: container/output format problems ---
    # NOTE: 'stream mapping' is NOT used — it's normal FFmpeg info output.
    if any(kw in text_lower for kw in ['muxer error', 'mux error',
                                        'Invalid muxer',
                                        'Could not find tag',
                                        'output format']):
        return ("MUX_ERROR", detail_line)

    # --- IO errors: filesystem/permission problems ---
    if any(kw in text_lower for kw in ['permission denied', 'read-only',
                                        'disk full', 'no space',
                                        'i/o error', 'input/output error']):
        return ("IO_ERROR", detail_line)

    # --- Generic FFmpeg errors (catch-all) ---
    if any(kw in text_lower for kw in ['conversion failed', 'error',
                                        'invalid', 'failed']):
        return ("FFMPEG_ERROR", detail_line)

    return ("UNKNOWN", detail_line)


class Encoder:
    def __init__(self, _id, sender=None, event=None, log=None, sjob=False):
        self.client = None if not event else event.client
        self.enc_id = _id
        self.event = event
        self.log_msg = log
        self.process = None
        self.req_clean = False
        self.sender = sender
        self.sjob = sjob
        self.log_enc_id = None
        self._stderr_chunks = []  # Retained stderr (head + tail)
        self._stderr_total = 0    # Total bytes received
        self._start_time = None
        self._first_output_time = None  # When FFmpeg first produced output
        self._last_output_time = None
        self._watchdog_task = None
        if self.log_msg:
            self.log_enc_id = f"{log.chat_id}:{log.id}"

    def __str__(self):
        return "#WIP"

    async def start(self, cmd):
        # start_new_session=True isolates the shell + children into their
        # own session/process group, so os.killpg() in _force_kill() can
        # terminate the entire tree without affecting other processes.
        process = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True
        )
        self.process = process
        self._start_time = time.time()
        self._last_output_time = self._start_time
        # Start watchdog: enforces 48-hour maximum runtime protection only.
        # We do NOT use stderr-based stall detection because legitimate
        # HEVC encodes can produce no stderr output for extended periods.
        self._watchdog_task = asyncio.create_task(self._watchdog())
        return process

    async def _watchdog(self):
        """Background safety net: kills FFmpeg after _MAX_RUNTIME_S.

        This is a maximum runtime protection mechanism, NOT a stall detector.
        Legitimate long encodes are expected and should not be interrupted.
        """
        try:
            while self.process and self.process.returncode is None:
                await asyncio.sleep(300)  # Check every 5 minutes
                if not self._start_time:
                    continue
                elapsed = time.time() - self._start_time
                if elapsed > _MAX_RUNTIME_S:
                    LOGS.error(
                        f"[Encoder] FFMPEG_MAX_RUNTIME exceeded ({elapsed:.0f}s > {_MAX_RUNTIME_S}s). "
                        f"Killing process. enc_id={self.enc_id}"
                    )
                    await self._force_kill()
                    return
        except asyncio.CancelledError:
            pass
        except Exception as e:
            LOGS.error(f"[Encoder] Watchdog error: {e}")

    async def _force_kill(self):
        """Forcefully terminate the FFmpeg process and ALL its children.

        On Linux, create_subprocess_shell() creates: sh -> ffmpeg.
        process.terminate() only kills the shell; ffmpeg survives.
        We use os.killpg() to kill the entire process group.
        start_new_session=True ensures the shell starts in its own session,
        so we can safely kill the whole group without affecting other
        processes.
        """
        if not self.process:
            return
        try:
            if self.process.returncode is not None:
                return  # Already exited
            # Try to kill the entire process group first (POSIX only)
            try:
                pgid = os.getpgid(self.process.pid)
                os.killpg(pgid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(self.process.wait(), timeout=10)
                except (asyncio.TimeoutError, Exception):
                    # Force kill the entire group
                    os.killpg(pgid, signal.SIGKILL)
                    await self.process.wait()
                return
            except (ProcessLookupError, PermissionError, OSError):
                # Process already dead, or we can't get pgid —
                # fall back to direct kill
                pass
            except Exception:
                pass
            # Fallback: kill the shell directly (may leave orphan)
            try:
                self.process.terminate()
                try:
                    await asyncio.wait_for(self.process.wait(), timeout=5)
                except (asyncio.TimeoutError, Exception):
                    self.process.kill()
                    await self.process.wait()
            except (ProcessLookupError, Exception):
                pass
        except ProcessLookupError:
            pass
        except Exception as e:
            LOGS.error(f"[Encoder] Error killing process: {e}")

    async def _read_stderr_stream(self):
        """Read stderr with bounded memory.

        Retention: keep first ~8KB (startup diagnostics) + last ~48KB (errors).
        Discard the middle to bound memory on long encodes.
        """
        proc = self.process
        if not proc or not proc.stderr:
            return
        head_budget = 8192
        tail_budget = 48640
        try:
            while True:
                chunk = await proc.stderr.read(8192)
                if not chunk:
                    break
                self._last_output_time = time.time()
                if self._first_output_time is None:
                    self._first_output_time = self._last_output_time
                self._stderr_total += len(chunk)
                self._stderr_chunks.append(chunk)
                # Once past head budget, trim to tail budget
                if self._stderr_total > head_budget:
                    tail_size = sum(len(c) for c in self._stderr_chunks)
                    while tail_size > tail_budget and len(self._stderr_chunks) > 1:
                        removed = self._stderr_chunks.pop(0)
                        tail_size -= len(removed)
        except Exception:
            pass

    def get_stderr_text(self):
        """Return captured stderr as text."""
        raw = b''.join(self._stderr_chunks)
        return raw.decode('utf-8', errors='replace')

    async def callback(self, dl, en, event, user, text=def_enc_msg, stime=None):
        try:
            self.req_clean = True
            code(self.process, dl, en, user, stime, self.enc_id)
            out = (os.path.split(en))[1]
            wah = 0
            a_msg = (
                f"**{ejob.get_pending_pos()} Job**\n└`{(await get_codec(ejob.pending()))}`\n\n"
                if self.sjob and ejob.get_pending_pos()
                else str()
            )
            c_button = [Button.inline("Cancel", data=f"skip{wah}")]
            (
                c_button.append(Button.inline("❌ all jobs", data=f"jskip{wah}"))
                if self.sjob and ejob.jobs() > 1
                else None
            )
            e_msg = await event.edit(
                text.format(enmoji(), out, a_msg),
                buttons=[
                    [Button.inline("ℹ️", data=f"pres{wah}")],
                    [
                        Button.inline("Progress", data=f"stats0"),
                        Button.inline("Server-info", data=f"stats1"),
                    ],
                    c_button,
                ],
            )
            if self.log_msg and self.sender:
                code(self.process, dl, en, user, stime, self.log_enc_id)
                sau = (os.path.split(dl))[1]
                e_log = await self.log_msg.edit(
                    f"**User:**\n└[{self.sender.first_name}](tg://user?id={user})\n\n{a_msg}**Currently Encoding:**\n└`{out}`\n\n**Source File:**\n└`{sau}`",
                    buttons=[
                        [Button.inline("ℹ️", data=f"pres{wah}")],
                        [Button.inline("CHECK PROGRESS", data=f"stats2")],
                        [Button.inline("CANCEL PROCESS", data=f"skip{wah}")],
                    ],
                )

        except Exception:
            await logger(Exception)

    async def await_completion(self):
        """Wait for FFmpeg to complete, with guaranteed cleanup.

        Returns: (stdout, stderr) as bytes.

        After this returns:
        - self.process.returncode is set
        - stderr is captured and bounded in memory
        - the watchdog is cancelled
        - the process is cleaned up
        """
        try:
            # Start concurrent stderr reader to prevent pipe buffer deadlock
            stderr_task = asyncio.create_task(self._read_stderr_stream())

            # Wait for process to finish
            if self.client and self.event:
                action = "game" if conf.ALLOW_ACTION is True else "cancel"
                try:
                    async with self.client.action(self.event.chat_id, action):
                        await self.process.wait()
                except Exception:
                    # Action context may fail; still need to wait for process
                    await self.process.wait()
            else:
                await self.process.wait()

            # Ensure stderr reader finishes
            try:
                await asyncio.wait_for(stderr_task, timeout=10)
            except (asyncio.TimeoutError, Exception):
                stderr_task.cancel()
                try:
                    await stderr_task
                except asyncio.CancelledError:
                    pass

            # Get stdout (if any)
            try:
                stdout_data = await asyncio.wait_for(
                    self.process.stdout.read(), timeout=5
                )
            except Exception:
                stdout_data = b''

            stderr_data = b''.join(self._stderr_chunks)

            if self.process.returncode is None:
                LOGS.error(
                    f"[Encoder] Process has no returncode after wait(). "
                    f"Force killing. enc_id={self.enc_id}"
                )
                await self._force_kill()

            return (stdout_data, stderr_data)

        except Exception as e:
            LOGS.error(f"[Encoder] await_completion error: {e}")
            await self._force_kill()
            return (b'', b'')
        finally:
            # Always cancel watchdog and clean up registry
            if self._watchdog_task and not self._watchdog_task.done():
                self._watchdog_task.cancel()
                try:
                    await self._watchdog_task
                except asyncio.CancelledError:
                    pass
            if self.req_clean:
                decode(self.enc_id, pop=True)
                if self.log_enc_id:
                    decode(self.log_enc_id, pop=True)
