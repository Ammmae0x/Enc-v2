"""FFmpeg machine-readable stdout/stderr progress parsers and inline button signature helpers."""

from __future__ import annotations

import math
import re
import time
from typing import Any

def _buttons_signature(buttons: Any) -> tuple[tuple[tuple[str, str], ...], ...] | None:
    """Build an immutable comparison signature for an inline button matrix (supports Layer <=228 & 229+)."""
    if not buttons:
        return None
    rows = getattr(buttons, "inline_keyboard", buttons)
    if not isinstance(rows, (list, tuple)):
        return None
    sig_rows = []
    for row in rows:
        if not isinstance(row, (list, tuple)):
            continue
        sig_btns = []
        for btn in row:
            inner = getattr(btn, "button", None) or btn
            text_val = getattr(btn, "text", None)
            if text_val is None:
                text_val = getattr(inner, "text", None)
            text = "" if text_val is None else str(text_val)
            btn_type = getattr(inner, "type", None) or getattr(btn, "type", None)
            raw = None
            for src in (btn, inner, btn_type):
                if src is None:
                    continue
                for attr in ("callback_data", "data", "url", "copy_text"):
                    val = getattr(src, attr, None)
                    if val is not None and val != b"" and val != "":
                        raw = val
                        break
                if raw is not None:
                    break
            if isinstance(raw, (bytes, bytearray, memoryview)):
                raw_s = bytes(raw).decode("utf-8", errors="replace")
            else:
                raw_s = str(raw or "")
            sig_btns.append((text, raw_s))
        sig_rows.append(tuple(sig_btns))
    return tuple(sig_rows)


def _parse_progress_text(text: str) -> float | None:
    # A leading minus applies to the whole timestamp, including -00 hours.
    text = text.strip()
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    try:
        parts = text.split(":")
        if len(parts) == 3:
            h, m, s = (float(part) for part in parts)
            seconds = h * 3600.0 + m * 60.0 + s
            # Reject non-representable FFmpeg clocks before they can
            # renew stdout preference or anchor a final-size estimate.
            if 0 <= seconds < 2**63 / 1_000_000 and min(h, m, s) >= 0:
                return 0.0 if negative else seconds
    except (ValueError, TypeError, OverflowError):
        pass
    return None


class FFmpegProgressState:
    """Encapsulates parsed machine-readable progress emitted by FFmpeg."""

    __slots__ = (
        '_clock_packet_started',
        '_last_stderr_time',
        '_last_stdout_time',
        '_media_clock_source',
        '_size_anchor',
        '_size_baseline',
        '_size_packet_bytes',
        '_size_packet_seconds',
        '_size_packet_source',
        '_speed_packet_seen',
        'bitrate',
        'fps',
        'frame',
        'last_update_time',
        'out_time',
        'out_time_ms',
        'out_time_us',
        'progress',
        'raw_fields',
        'source',
        'speed_factor',
        'speed_str',
        'total_size',
    )

    def __init__(self):
        self.frame: int | None = None
        self.fps: float | None = None
        self.total_size: int | None = None
        self.out_time_us: int | None = None
        self.out_time_ms: int | None = None
        self.out_time: str | None = None
        self.speed_str: str | None = None
        self.speed_factor: float | None = None
        self.bitrate: str | None = None
        self.progress: str | None = None
        self.raw_fields: dict[str, str] = {}
        self.last_update_time: float = 0.0
        self.source: str = "none"
        self._last_stdout_time: float | None = None
        self._last_stderr_time: float = 0.0
        self._media_clock_source: str | None = None
        self._clock_packet_started = False
        self._size_packet_source: str | None = None
        self._speed_packet_seen = False
        self._size_packet_bytes: int | None = None
        self._size_packet_seconds: float | None = None
        self._size_baseline: tuple[int, float] | None = None
        self._size_anchor: tuple[int, float] | None = None

    def _finish_size_packet(self) -> None:
        size, seconds = self._size_packet_bytes, self._size_packet_seconds
        self._size_packet_bytes = self._size_packet_seconds = None
        if size is None or size <= 0 or seconds is None:
            # A complete report without a matched byte/clock pair cannot
            # support an estimate. Keep the prior baseline for recovery and
            # the last displayed media clock, but do not publish stale
            # size projections as if the incomplete report were measured.
            self._size_anchor = None
            return
        sample = (size, seconds)
        previous = self._size_baseline
        if previous is None or size < previous[0] or seconds < previous[1]:
            self._size_baseline = sample
            self._size_anchor = None
        else:
            if seconds > previous[1] and size > previous[0]:
                self._size_anchor = sample
            # A mux flush may change bytes while the reported media clock
            # stays fixed. Record that pair as the latest baseline without
            # moving the estimate. Otherwise the next clock-only advance
            # would look like fresh byte growth even on a mux plateau.
            self._size_baseline = sample

    def estimated_output_bytes(self, duration: float | None) -> int | None:
        """Project from the latest measured byte growth, not a stale mux buffer."""
        anchor = self._size_anchor
        if (
            anchor is None or self.total_size is None or self.total_size <= 0
            or duration is None or not math.isfinite(duration) or duration <= 0
        ):
            return None
        size, seconds = anchor
        fraction = min(1.0, seconds / duration)
        if fraction < 0.02:
            return None
        return max(self.total_size, size, round(size / fraction))

    def _accept_clock_source(self, source: str) -> None:
        # The first valid clock in a new report supersedes every old
        # representation, even when the producer is unchanged. An invalid
        # or clockless report must leave the last valid display time intact.
        if not self._clock_packet_started or self._media_clock_source != source:
            self.out_time_us = self.out_time_ms = self.out_time = None
        self._media_clock_source = source
        self._clock_packet_started = True

    def update(self, key: str, val: str, source: str = "stdout"):
        key = key.strip()
        val = val.strip()
        if not key:
            return

        now = time.monotonic()
        # Only a recent valid stdout media timestamp outranks real stderr
        # progress. Wrapper logs or invalid/N/A clock fields cannot renew that
        # preference. Use elapsed time rather than the adjustable wall clock.
        if source == "stderr" and self._last_stdout_time is not None and now - self._last_stdout_time < 3.0:
            return

        if source != self._size_packet_source and key in {
            "frame", "fps", "total_size", "out_time_us", "out_time_ms", "out_time", "progress", "speed", "bitrate",
        }:
            self._size_packet_source = source
            self._clock_packet_started = False
            self._size_packet_bytes = self._size_packet_seconds = None
            self._size_baseline = self._size_anchor = None
            self.total_size = None
            self._speed_packet_seen = False
            self.speed_str = self.speed_factor = None

        if source == "stdout":
            self.source = "stdout"
        elif source == "stderr":
            self._last_stderr_time = now
            self.source = "stderr"

        if len(key) > 128 or len(val) > 4096:
            return
        if key not in self.raw_fields and len(self.raw_fields) >= 64:
            self.raw_fields.pop(next(iter(self.raw_fields)))
        self.raw_fields[key] = val
        self.last_update_time = time.time()
        valid_clock = False

        if key == "frame":
            # The FFmpeg field is an ASCII nonnegative integer. A malformed
            # Unicode digit or overrange counter must not kill the reader.
            if val.isascii() and val.isdigit() and len(val) <= 19:
                frame = int(val)
                if frame < 2**63:
                    self.frame = frame
        elif key == "fps":
            try:
                fps = float(val)
                self.fps = fps if math.isfinite(fps) and fps >= 0 else None
            except ValueError:
                self.fps = None
        elif key == "total_size":
            try:
                size = int(val) if val.isdigit() else None
            except ValueError:
                size = None
            self.total_size = self._size_packet_bytes = size if size is not None and size <= 2**63 - 1 else None
        elif key in ("out_time_us", "out_time_ms"):
            try:
                stamp = int(val)
                if -(2**63) <= stamp < 2**63:
                    self._accept_clock_source(source)
                    setattr(self, key, stamp)
                    valid_clock = True
            except (ValueError, OverflowError):
                pass
        elif key == "out_time":
            seconds = _parse_progress_text(val)
            valid_clock = seconds is not None
            if valid_clock:
                self._accept_clock_source(source)
                self.out_time = val
        elif key == "speed":
            self._speed_packet_seen = True
            self.speed_str = "N/A"
            self.speed_factor = None
            clean_spd = val.rstrip("xX").strip()
            try:
                factor = float(clean_spd)
                if math.isfinite(factor) and factor >= 0:
                    self.speed_str = val
                    self.speed_factor = factor if factor > 0 else None
            except ValueError:
                pass
        elif key == "bitrate":
            self.bitrate = val if val != "N/A" else "N/A"
        elif key == "progress":
            self.progress = val
            if val in ("continue", "end"):
                self._finish_size_packet()
                # Missing speed is not a fresh measurement. A complete
                # report must not reuse speed from an older report/source.
                if not self._speed_packet_seen:
                    self.speed_str = self.speed_factor = None
                self._speed_packet_seen = False
                self._clock_packet_started = False

        if valid_clock:
            # Same priority as the visible media clock: explicit microseconds
            # first, then legacy numeric and text representations.
            self._size_packet_seconds = self.get_processed_seconds()
            if source == "stdout":
                self._last_stdout_time = now

    def get_processed_seconds(self) -> float:
        """Return processed media time in seconds."""
        # Older FFmpeg progress streams can emit only out_time_ms. Despite
        # its historical name this field also uses microseconds (like _us).
        for stamp in (self.out_time_us, self.out_time_ms):
            if stamp is not None:
                try:
                    seconds = stamp / 1_000_000.0
                    if math.isfinite(seconds):
                        return max(0.0, seconds)
                except (TypeError, OverflowError):
                    pass
        if self.out_time:
            return _parse_progress_text(self.out_time) or 0.0
        return 0.0


_MAX_PROGRESS_LINE = 16384


def _bounded_progress_lines(
    parts: list[str], buffer: str, discarding: bool,
) -> tuple[list[str], str, bool]:
    """Frame complete records without treating an oversized line's tail as a record."""
    if len(parts) == 1 and discarding:
        return [], "", True
    if discarding:
        # The first delimiter terminates the rejected record, not a new one.
        parts.pop(0)
    else:
        parts[0] = buffer + parts[0]
    tail = parts.pop()
    too_long = len(tail) > _MAX_PROGRESS_LINE
    return (
        [line for line in parts if len(line) <= _MAX_PROGRESS_LINE],
        "" if too_long else tail,
        too_long,
    )


class FFmpegProgressParser:
    """Streaming parser for FFmpeg -progress pipe:1 key=value stream."""

    __slots__ = (
        '_buffer',
        '_discarding',
    )

    def __init__(self):
        self._discarding = False
        self._buffer = ""

    def feed_chunk(self, chunk: bytes, state: FFmpegProgressState) -> list[tuple[str, str]]:
        if not chunk:
            return []
        text = chunk.decode("utf-8", errors="replace")
        parsed = []
        lines, self._buffer, self._discarding = _bounded_progress_lines(
            text.split("\n"), self._buffer, self._discarding,
        )
        for line in lines:
            line = line.strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            state.update(k, v, source="stdout")
            parsed.append((k, v))
        return parsed

    def flush(self, state: FFmpegProgressState) -> list[tuple[str, str]]:
        line = "" if self._discarding else self._buffer.strip()
        self._buffer = ""
        self._discarding = False
        parsed = []
        if line and "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            state.update(k, v, source="stdout")
            parsed.append((k, v))
        return parsed


_FRAME_RE = re.compile(r"^\s*(?:\[info\]\s*)?frame=\s*(\d+)(?=\s|$)")
_FPS_RE = re.compile(r"fps=\s*([\d\.]+)")
_TIME_RE = re.compile(r"\btime=\s*(\S+)")
_SPEED_RE = re.compile(r"speed=\s*([^\s]+)")
_BITRATE_RE = re.compile(r"bitrate=\s*([^\s]+)")
_SIZE_RE = re.compile(r"\bL?size=\s*(\d{1,16})\s*(?:kB|KiB)\b")


class StderrProgressParser:
    """Streaming parser for standard FFmpeg stderr progress lines.

    Acts as a real-time fallback when stdout is redirected, silenced,
    or starved (e.g. wrapper scripts, subshells, custom commands).
    """

    __slots__ = (
        '_buffer',
        '_discarding',
    )

    def __init__(self):
        self._discarding = False
        self._buffer = ""

    def feed_chunk(self, chunk: bytes, state: FFmpegProgressState) -> bool:
        if not chunk:
            return False
        text = chunk.decode("utf-8", errors="replace")
        lines, self._buffer, self._discarding = _bounded_progress_lines(
            re.split(r"[\r\n]+", text), self._buffer, self._discarding,
        )

        updated = False
        for line in lines:
            # Metadata and diagnostics can contain progress-shaped tokens;
            # only a bona fide stats line begins with the frame counter.
            m_frame = _FRAME_RE.match(line)
            if m_frame and "time=" in line:
                m_fps = _FPS_RE.search(line)
                m_time = _TIME_RE.search(line)
                m_speed = _SPEED_RE.search(line)
                m_bitrate = _BITRATE_RE.search(line)
                m_size = _SIZE_RE.search(line)
                state.update("total_size", str(int(m_size.group(1)) * 1024) if m_size else "N/A", source="stderr")

                state.update("frame", m_frame.group(1), source="stderr")
                if m_fps:
                    state.update("fps", m_fps.group(1), source="stderr")
                if m_time:
                    t_str = m_time.group(1)
                    seconds = _parse_progress_text(t_str)
                    if seconds is not None:
                        # FFmpeg timestamps are signed 64-bit microseconds.
                        # Validate the whole token before publishing either
                        # clock representation; negative times clamp to zero.
                        us = seconds * 1_000_000
                        if math.isfinite(us) and us < 2**63:
                            state.update("out_time", t_str, source="stderr")
                            state.update("out_time_us", str(int(us)), source="stderr")
                if m_speed:
                    state.update("speed", m_speed.group(1), source="stderr")
                if m_bitrate:
                    state.update("bitrate", m_bitrate.group(1), source="stderr")
                state.update("progress", "continue", source="stderr")
                updated = True
        return updated
