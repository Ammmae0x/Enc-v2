"""Authenticated Telegram byte streams and bounded local frame extraction."""

import asyncio
import base64
import hashlib
import math
import os
import re
import time
from collections import OrderedDict
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from io import BytesIO
from urllib.parse import quote

from aiohttp import web
from pyrogram.errors import RPCError

from bot import pyro
from bot.config import _bot
from bot.utils.file_io import file_io
from bot.utils.media_profile import source_trim_offset
from bot.utils.media_sampling import display_frame_scale
from bot.utils.tg_gate import tg_gate
from bot.workers.auto import job_control
from bot.workers.auto.pipeline import upload_pipeline
from bot.workers.encoders.encode import get_all_active_encoders

CHUNK = 1 << 20
MAX_MEDIA_STREAMS = 2
STREAM_TIMEOUT = 30
MEDIA_SLOT_TIMEOUT = 8.0
MEDIA_HEAD_SLOT_TIMEOUT = 3.0
THUMB_MAX_BYTES = 512 * 1024
THUMB_MAX_ATTEMPTS = 4
THUMB_CACHE_MAX_BYTES = 8 * 1024 * 1024
THUMB_CACHE_MAX_ITEMS = 64
LIVE_COMPARISON_MAX_BYTES = 262 * 1024
slots = asyncio.BoundedSemaphore(MAX_MEDIA_STREAMS)
thumbs = OrderedDict()


class _ThumbWait:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.users = 0


_thumb_locks: dict[str, _ThumbWait] = {}
frame_lock = asyncio.Lock()
FRAME_SLOT_TIMEOUT = 5.0
PREVIEW_TTL = 2.0
PREVIEW_STALE_MAX_AGE = 60.0
PREVIEW_FRESH_MIN_INTERVAL = 1.0
NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}
preview_cache = None
comparison = None
live_comparison = None
_live_comparison_at: float | None = None
last_pair = None


def _thumb_cache_limits() -> tuple[int, int]:
    try:
        from bot.utils.telemetry import is_low_ram_container

        if is_low_ram_container():
            return min(THUMB_CACHE_MAX_BYTES, 2 * 1024 * 1024), min(THUMB_CACHE_MAX_ITEMS, 32)
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return THUMB_CACHE_MAX_BYTES, THUMB_CACHE_MAX_ITEMS


def prune_transient_caches(
    *,
    active_streams_count: int | None = None,
    max_age_s: float = 60.0,
) -> dict[str, bool]:
    """Clear `preview_cache` and `live_comparison` when no streams are active or entries exceed `max_age_s`."""
    global preview_cache, live_comparison, _live_comparison_at
    now = time.monotonic()
    cleared_preview = False
    cleared_compare = False
    no_streams = active_streams_count is not None and active_streams_count <= 0
    if preview_cache is not None:
        extracted_at = float(preview_cache[2]) if len(preview_cache) >= 3 else 0.0
        if no_streams or (now - extracted_at) > max_age_s:
            preview_cache = None
            cleared_preview = True
    if live_comparison is not None:
        stored_at = _live_comparison_at if _live_comparison_at is not None else 0.0
        if no_streams or (now - stored_at) > max_age_s:
            live_comparison = None
            _live_comparison_at = None
            cleared_compare = True
    return {"preview_cleared": cleared_preview, "live_comparison_cleared": cleared_compare}


def _history_locator(row, prefix="output"):
    if not isinstance(row, dict):
        return None
    chat, msg = row.get(f"{prefix}_chat"), row.get(f"{prefix}_msg")
    if isinstance(chat, str):
        chat = chat.strip()
        if re.fullmatch(r"-?[0-9]+", chat):
            try:
                chat = int(chat)
            except ValueError:
                return None
    if not chat or isinstance(chat, bool) or not isinstance(chat, (str, int)):
        return None
    # Recorded input references are Telegram numeric chat IDs. A link,
    # external URL or missing lineage is not a playable original.
    if prefix == "source" and not isinstance(chat, int):
        return None
    if isinstance(msg, str) and re.fullmatch(r"[0-9]+", msg.strip()):
        try:
            msg = int(msg)
        except ValueError:
            return None
    if isinstance(msg, bool) or not isinstance(msg, int) or not 0 < msg < 1 << 31:
        return None
    return chat, msg


def history_has_original(row):
    return _history_locator(row) is not None and _history_locator(row, "source") is not None


def history_id(row):
    if _history_locator(row) is not None:
        # Preserve existing URLs for valid legacy numeric-string identifiers.
        return hashlib.sha256(
            f"{row['output_chat']}:{row['output_msg']}:{row.get('timestamp')}".encode()
        ).hexdigest()[:24]


def _single_byte_range(request):
    value = request.headers.get("Range", "")
    return value.startswith("bytes=") and "," not in value


def byte_range(request, size):
    if not _single_byte_range(request):
        return 0, size
    try:
        span = request.http_range
    except ValueError:
        raise web.HTTPRequestRangeNotSatisfiable(
            headers={"Content-Range": f"bytes */{size}"}
        ) from None
    start, stop, _ = span.indices(size)
    if start >= stop or re.fullmatch(r"bytes=-0+", request.headers["Range"]):
        raise web.HTTPRequestRangeNotSatisfiable(
            headers={"Content-Range": f"bytes */{size}"}
        )
    return start, stop


def _item_size(item):
    try:
        size = int(getattr(item, "file_size", None))
    except (TypeError, ValueError, OverflowError):
        return None
    return size if size >= 0 else None


def _picture_area(picture):
    try:
        return max(0, int(picture.width)) * max(0, int(picture.height))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return 0


def _thumbnail_candidates(item):
    def ranked(values):
        return sorted(
            (p for p in values if p is not None and
             (_item_size(p) is None or _item_size(p) <= THUMB_MAX_BYTES)),
            key=_picture_area, reverse=True,
        )

    primary = ranked(getattr(item, "thumbs", None) or [])
    cover = getattr(item, "video_cover", None)
    covers = ranked([cover, *(getattr(cover, "thumbs", None) or [])]) if cover else []
    # Reserve room for the independent cover if primary thumb entries are bad.
    candidates = (primary[:2] + covers + primary[2:]) if covers else primary
    seen = set()
    for picture in candidates:
        key = getattr(picture, "file_id", None) or id(picture)
        if key in seen:
            continue
        seen.add(key)
        yield picture
        if len(seen) >= THUMB_MAX_ATTEMPTS:
            break


def _image_mime(data):
    from PIL import Image

    if not data or len(data) > THUMB_MAX_BYTES:
        return None
    try:
        with Image.open(BytesIO(data)) as image:
            mime = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}.get(image.format)
            if not mime or image.width * image.height > 4_000_000:
                return None
            image.load()
            return mime
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def _cache_thumbnail(key, data, mime):
    now = time.monotonic()
    for expired in [k for k, row in thumbs.items() if row[0] <= now]:
        thumbs.pop(expired, None)
    thumbs[key] = (now + 120, data, mime)
    thumbs.move_to_end(key)
    # Keep the former 16 × 512 KiB memory ceiling, but let small images
    # cover a full History page rather than evicting after the 16th image.
    max_bytes, max_items = _thumb_cache_limits()
    total = sum(len(row[1]) for row in thumbs.values())
    while len(thumbs) > max_items or total > max_bytes:
        _, removed = thumbs.popitem(last=False)
        total -= len(removed[1])


async def _thumbnail(item):
    had_error = False
    try:
        # One deadline for all candidates, not one per Telegram request.
        async with asyncio.timeout(STREAM_TIMEOUT):
            for picture in _thumbnail_candidates(item):
                try:
                    async with aclosing(pyro.stream_media(picture, limit=1)) as chunks:
                        data = await anext(chunks, b"")
                except (OSError, ValueError, TypeError, AttributeError, RuntimeError, RPCError):
                    had_error = True
                    continue
                # Keep both media admission slots held until the bounded
                # Pillow decode completes, even if the client cancels.
                mime = await file_io(_image_mime, data)
                if mime:
                    return data, mime
    except TimeoutError:
        raise web.HTTPGatewayTimeout() from None
    if had_error:
        raise web.HTTPBadGateway()
    raise web.HTTPNotFound()


def _compatible_video(item):
    """Only choose an existing Telegram alternate with AVC in MP4."""
    candidates = []
    for video in getattr(item, "alternative_videos", None) or ():
        codec = str(getattr(video, "codec", "") or "").lower()
        mime = str(getattr(video, "mime_type", "") or "").lower()
        name = str(getattr(video, "file_name", "") or "").lower()
        is_avc = codec in ("h264", "avc") or codec.startswith(("avc1", "avc3"))
        is_mp4 = mime == "video/mp4" or (mime in ("", "application/octet-stream") and name.endswith(".mp4"))
        if is_avc and is_mp4 and (_item_size(video) or 0) > 0:
            candidates.append(video)
    return max(candidates, key=_picture_area, default=None)


def _media_busy():
    return web.HTTPServiceUnavailable(
        text="Dashboard media is busy. Retry shortly.",
        headers={"Retry-After": "2"},
    )


@asynccontextmanager
async def _media_admission(timeout):
    # Limit waiting before we begin Telegram traffic. If the second gate is
    # blocked or the request is cancelled, the first slot is still released.
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(timeout):
                await stack.enter_async_context(slots)
                await stack.enter_async_context(tg_gate.media_download_slot())
        except TimeoutError:
            raise _media_busy() from None
        yield


@asynccontextmanager
async def _thumbnail_admission(key):
    # Same thumbnail can be requested by History, its Watch poster, or another
    # dashboard. Only one request per key performs the fetch at a time.
    entry = _thumb_locks.get(key)
    if entry is None:
        entry = _thumb_locks[key] = _ThumbWait()
    entry.users += 1
    try:
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(MEDIA_SLOT_TIMEOUT):
                    await stack.enter_async_context(entry.lock)
            except TimeoutError:
                raise _media_busy() from None
            yield
    finally:
        entry.users -= 1
        if not entry.users and _thumb_locks.get(key) is entry:
            _thumb_locks.pop(key, None)


def _cached_thumbnail(key):
    cached = thumbs.get(key)
    if cached and cached[0] > time.monotonic():
        thumbs.move_to_end(key)
        return web.Response(body=cached[1], content_type=cached[2])
    return None


async def _history_item(chat, message_id):
    try:
        async with asyncio.timeout(STREAM_TIMEOUT):
            msg = await tg_gate.execute(
                pyro.get_messages, chat, message_id, replies=0, max_retries=0
            )
    except TimeoutError:
        raise web.HTTPGatewayTimeout() from None
    except Exception as exc:
        raise web.HTTPBadGateway() from exc
    item = getattr(msg, "video", None) or getattr(msg, "document", None)
    if not item:
        raise web.HTTPNotFound()
    return item


async def _history_thumbnail(key, chat, message_id):
    if (cached := _cached_thumbnail(key)) is not None:
        return cached
    async with _thumbnail_admission(key):
        if (cached := _cached_thumbnail(key)) is not None:
            return cached
        async with _media_admission(MEDIA_SLOT_TIMEOUT):
            item = await _history_item(chat, message_id)
            data, mime = await _thumbnail(item)
            _cache_thumbnail(key, data, mime)
            return web.Response(body=data, content_type=mime)


@asynccontextmanager
async def _watch_media_disconnect(request):
    """Release read-only media work if its browser aborts a Range or HEAD."""
    if not isinstance(request, web.Request):
        yield
        return
    owner = asyncio.current_task()

    async def monitor():
        while True:
            transport = request.transport
            if transport is None or transport.is_closing():
                owner.cancel()
                return
            await asyncio.sleep(0.1)

    watcher = asyncio.create_task(monitor())
    try:
        yield
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def telegram(request, *, session=None):
    # The AppRunner intentionally uses its default cancellation policy. Scope
    # disconnect cancellation to read-only media rather than mutating routes.
    async with _watch_media_disconnect(request):
        return await _telegram_media(request, session=session)


async def _telegram_media(request, *, session=None):
    key = request.match_info["history_id"]
    history = _bot.encode_history
    records = history.get("records") if isinstance(history, dict) else None
    if not isinstance(records, (list, tuple)):
        raise web.HTTPNotFound()
    # History appends chronologically and the dashboard defaults to newest first.
    # Reverse lookup avoids hashing the entire ledger for each recent thumb/range.
    row = next((r for r in reversed(records) if history_id(r) == key), None)
    if not row:
        raise web.HTTPNotFound()
    chat, message_id = _history_locator(row)
    if request.match_info["kind"] == "thumb":
        return await _history_thumbnail(key, chat, message_id)
    if getattr(request, "query", {}).get("source") == "original":
        source = _history_locator(row, "source")
        if source is None:
            raise web.HTTPNotFound(text="No recorded Telegram original is available")
        chat, message_id = source
    admission_timeout = (
        MEDIA_HEAD_SLOT_TIMEOUT
        if getattr(request, "method", "GET") == "HEAD"
        else MEDIA_SLOT_TIMEOUT
    )
    async with _media_admission(admission_timeout):
        item = await _history_item(chat, message_id)
        if request.query.get("compatible") == "1" and request.query.get("download") != "1":
            item = _compatible_video(item)
            if item is None:
                raise web.HTTPNotFound(text="No browser-compatible alternate is available")
        size = _item_size(item)
        if size is None:
            raise web.HTTPNotFound()
        if size == 0:
            byte_range(request, 0)
            return web.Response(body=b"", headers={"Accept-Ranges": "bytes"})
        start, stop = byte_range(request, size)
        name = os.path.basename(
            getattr(item, "file_name", None) or row.get("name") or "video"
        )
        mime = getattr(item, "mime_type", "") or ""
        if not mime.startswith("video/"):
            mime = {
                "mp4": "video/mp4",
                "mkv": "video/x-matroska",
                "mov": "video/quicktime",
                "webm": "video/webm",
                "m4v": "video/mp4",
            }.get(name.lower().split(".")[-1], "application/octet-stream")
        disposition = "attachment" if request.query.get("download") == "1" else "inline"
        from .server import SECURITY_HEADERS

        headers = {
            **SECURITY_HEADERS,
            "Accept-Ranges": "bytes",
            "Content-Length": str(stop - start),
            "Content-Type": mime,
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name)}",
        }
        partial = _single_byte_range(request)
        if partial:
            headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
        response = web.StreamResponse(status=206 if partial else 200, headers=headers)
        await response.prepare(request)
        if request.method == "HEAD":
            return response
        offset, skip = divmod(start, CHUNK)
        remaining = stop - start
        try:
            async with aclosing(
                pyro.stream_media(
                    item, offset=offset, limit=(stop - 1) // CHUNK - offset + 1
                )
            ) as chunks:
                while remaining:
                    async with asyncio.timeout(STREAM_TIMEOUT):
                        chunk = await anext(chunks, None)
                        if not chunk or (session and not session[0].valid(session[1])):
                            break
                        part = chunk[skip : skip + remaining]
                        skip = 0
                        await response.write(part)
                        remaining -= len(part)
        except (ConnectionError, TimeoutError):
            response.force_close()
        if remaining and request.transport:
            request.transport.close()
        return response


class _FrameTooLarge(Exception):
    pass


async def frame(path, seconds):
    return await _dashboard_frame(path, seconds, measured=False)


async def timed_frame(path, seconds):
    """Extract one picture and its actual decoded media-relative presentation time."""
    return await _dashboard_frame(path, seconds, measured=True)


async def _dashboard_frame(path, seconds, *, measured):
    if not path or not await asyncio.to_thread(os.path.isfile, path):
        raise web.HTTPNotFound()
    try:
        # Keep the existing byte cap and one five-second wall-clock budget.
        # Retry only an oversized genuine JPEG at smaller dimensions.
        async with asyncio.timeout(5):
            try:
                return await _extract_dashboard_frame(path, seconds, 720, 1280, 4, **({"measured": True} if measured else {}))
            except _FrameTooLarge:
                return await _extract_dashboard_frame(path, seconds, 480, 854, 6, **({"measured": True} if measured else {}))
    except TimeoutError:
        raise web.HTTPGatewayTimeout() from None
    except _FrameTooLarge:
        raise web.HTTPNotFound() from None


async def _frame_diagnostics(pipe):
    # Drain stderr concurrently so FFmpeg cannot block writing diagnostics.
    # Keep only a bounded prefix; a normal single-frame showinfo log is tiny.
    chunks = bytearray()
    overflow = False
    while chunk := await pipe.read(4096):
        if len(chunks) + len(chunk) > 65536:
            overflow = True
        if not overflow:
            chunks.extend(chunk)
    if overflow:
        return None
    match = re.search(
        rb"^\[Parsed_showinfo_\d+[^\]]*\]\s+n:\s*0\s+pts:\s*-?\d+\s+pts_time:\s*([-+0-9.eE]+)",
        chunks, re.MULTILINE,
    )
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


async def _extract_dashboard_frame(path, seconds, width, height, quality, *, measured=False):
    filters = display_frame_scale(width, height)
    if measured:
        filters = "showinfo=checksum=0," + filters
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "info" if measured else "error",
        *(("-hide_banner", "-copyts", "-start_at_zero") if measured else ()),
        "-protocol_whitelist",
        "file,pipe",
        "-ss",
        str(max(0, seconds)),
        "-threads",
        "1",
        "-i",
        str(path),
        "-map",
        "0:V:0",
        "-frames:v",
        "1",
        "-vf",
        filters,
        "-q:v",
        str(quality),
        "-threads",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE if measured else asyncio.subprocess.DEVNULL,
    )
    diagnostic = asyncio.create_task(_frame_diagnostics(proc.stderr)) if measured else None
    actual_time = None
    try:
        try:
            prefix = await proc.stdout.readexactly(262145)
        except asyncio.IncompleteReadError as eof:
            data = eof.partial
        else:
            if prefix.startswith(b"\xff\xd8"):
                raise _FrameTooLarge()
            raise web.HTTPNotFound()
        await proc.wait()
        if diagnostic is not None:
            actual_time = await asyncio.shield(diagnostic)
    except (TimeoutError, asyncio.CancelledError, web.HTTPNotFound, _FrameTooLarge):
        with suppress(ProcessLookupError):
            proc.kill()
        # Keep the caller's frame slot held until FFmpeg and its pipe have
        # finished, even if a browser disconnect and a timeout both cancel us.
        async def drain():
            while await proc.stdout.read(65536):
                pass
            await proc.wait()
            if diagnostic is not None:
                await diagnostic

        cleanup = asyncio.create_task(drain())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            completion = asyncio.gather(cleanup, return_exceptions=True)
            while not completion.done():
                try:
                    await asyncio.shield(completion)
                except asyncio.CancelledError:
                    continue
            raise
        raise
    if proc.returncode or not data or len(data) > 262144:
        raise web.HTTPNotFound()
    if measured:
        if actual_time is None:
            raise web.HTTPNotFound(text="Decoded frame timestamp unavailable")
        return data, actual_time
    return data


async def _preview_seek_seconds(path, processed_sec):
    """Hold an in-bounds picture when the encoder reaches an audio-only tail."""
    from bot.utils.media_profile import cached_media_profile, visual_track_seek_window

    try:
        profile = await cached_media_profile(path)
        if not profile:
            return processed_sec  # Never launch a new FFprobe per live refresh.
        start, duration = visual_track_seek_window(profile)
        end = start + duration
        if duration <= 0 or not math.isfinite(end) or processed_sec < end:
            return processed_sec
        fps = float(profile.get("fps") or 0)
        guard = max(1.0, 1.0 / fps) if math.isfinite(fps) and fps > 0 else 1.0
        # Leave at least one frame (or one second) of margin so FFmpeg can
        # decode a picture even with a small/slow video track.
        seek = max(start, math.floor(end - guard))
        return int(seek) if float(seek).is_integer() else seek
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return processed_sec


def preview_identity(encoder):
    value = getattr(encoder, "dashboard_preview_id", None)
    return value if isinstance(value, str) and value else None


def _preview_source_offset(encoder, path):
    active = job_control.active
    job = getattr(active, "job", None)
    if getattr(active, "stage", None) != "encode" or getattr(job, "encode", None) is not encoder:
        return 0.0
    try:
        # A later mux pass may use the already-trimmed intermediate as its
        # input. The original source offset must not be applied twice.
        if os.fspath(getattr(job, "dl", None)) != os.fspath(path):
            return 0.0
    except TypeError:
        return 0.0
    return _source_offset(getattr(job, "decisions", None))


@asynccontextmanager
async def _frame_slot():
    """Expire stale dashboard reads before starting another FFmpeg extraction."""
    lock = frame_lock
    acquired = False
    try:
        try:
            async with asyncio.timeout(FRAME_SLOT_TIMEOUT):
                await lock.acquire()
                acquired = True
        except TimeoutError:
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "1"}) from None
        yield
    finally:
        if acquired:
            lock.release()


async def preview(request):
    global preview_cache
    fresh = request.query.get("fresh") == "1"
    async with _frame_slot():
        encoder = next(iter(get_all_active_encoders()), None)
        if not encoder:
            preview_cache = None
            raise web.HTTPNotFound()
        attempt = preview_identity(encoder)
        expected = request.query.get("preview_id")
        if expected is not None and expected != attempt:
            raise web.HTTPConflict()
        raw_sec = encoder._progress_state.get_processed_seconds()
        try:
            num_sec = float(raw_sec or 0)
        except (TypeError, ValueError):
            num_sec = 0.0
        # Keep whole-second cache keys without seeking past the processed position.
        processed_sec = max(0, math.floor(num_sec)) if math.isfinite(num_sec) else 0
        input_path = encoder._input_file
        offset = _preview_source_offset(encoder, input_path)
        if offset:
            processed_sec += offset
            if float(processed_sec).is_integer():
                processed_sec = int(processed_sec)
        processed_sec = await _preview_seek_seconds(input_path, processed_sec)
        fingerprint = await asyncio.to_thread(_file_fingerprint, input_path)
        key = (attempt or id(encoder), input_path, processed_sec, fingerprint, offset)

        def source_is_current():
            return (
                next(iter(get_all_active_encoders()), None) is encoder
                and preview_identity(encoder) == attempt
                and encoder._input_file == input_path
                and _preview_source_offset(encoder, input_path) == offset
            )

        if not source_is_current():
            raise web.HTTPConflict()
        now = time.monotonic()
        same_job = bool(
            preview_cache and preview_cache[0][:2] == key[:2]
            and preview_cache[0][3:] == key[3:]
        )
        if same_job:
            cached_key, expires_at, extracted_at, cached_data = preview_cache
            if fresh:
                # A restarted/retried encode can rewind on the same input.
                # The throttle may reuse only a frame at or before progress.
                use_cache = cached_key[2] <= processed_sec and (now - extracted_at) < PREVIEW_FRESH_MIN_INTERVAL
            else:
                # While paused, an unchanged local source and position cannot
                # produce a newer image. Keep the bounded cache and explicit
                # Fresh behavior, but avoid repeatedly spawning FFmpeg.
                paused_unchanged = fingerprint is not None and bool(getattr(encoder, "_is_paused", False))
                use_cache = cached_key == key and (expires_at > now or paused_unchanged)
        else:
            use_cache = False
        extraction_error = None
        if not use_cache:
            try:
                data = await frame(input_path, processed_sec)
            except (web.HTTPGatewayTimeout, web.HTTPNotFound) as exc:
                extraction_error = exc
            if await asyncio.to_thread(_file_fingerprint, input_path) != fingerprint:
                raise web.HTTPConflict()
        # A source can be renamed or replaced even within an encode attempt.
        # Never return or cache a picture for a different source or successor.
        if not source_is_current():
            raise web.HTTPConflict()
        stale_age = None
        if extraction_error is not None:
            # A newly opened browser has no local last-good picture. A slow
            # seek can otherwise leave the entire panel empty even though the
            # same source recently yielded a valid frame. Only use a bounded,
            # verified, non-future picture; never renew its extraction time.
            if same_job and fingerprint is not None and cached_key[2] <= processed_sec:
                age = time.monotonic() - extracted_at
                if 0 <= age <= PREVIEW_STALE_MAX_AGE:
                    stale_age = age
                    use_cache = True
            if stale_age is None:
                raise extraction_error
        if not use_cache:
            done_at = time.monotonic()
            preview_cache = (key, done_at + PREVIEW_TTL, done_at, data)
        cached_key, _, _, cached_data = preview_cache
        headers = {**NO_CACHE_HEADERS, "X-Frame-Seconds": str(cached_key[2])}
        if stale_age is not None:
            headers.update({
                "X-Frame-Stale": "1",
                "X-Frame-Age-Seconds": f"{stale_age:.3f}",
            })
        return web.Response(body=cached_data, content_type="image/jpeg", headers=headers)


def _image_url(data):
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


def _report_frames(images):
    result = {}
    for key, image in zip(("before", "after"), images):
        with BytesIO() as buffer:
            image.save(buffer, format="JPEG", quality=88)
            if buffer.tell() > 262144:
                return None
            result[key] = _image_url(buffer.getvalue())
    return result


def _file_fingerprint(path):
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


async def _pair_fingerprint(src, out):
    return (
        await asyncio.to_thread(_file_fingerprint, src),
        await asyncio.to_thread(_file_fingerprint, out),
    )


def _source_offset(decisions):
    return source_trim_offset(decisions)

def _compare_key(src, out, duration, fp, tag, offset):
    return (src, out, duration, fp, offset, tag) if offset else (src, out, duration, fp, tag)


async def save_midpoint(src, out, duration, images, *, source_offset=0.0):
    """Retain the latest quality report's original frames after temporary files expire."""
    global comparison
    try:
        # The caller owns these images and may close them on cancellation.
        frames = await file_io(_report_frames, images)
    except (ValueError, OSError):
        return
    if frames:
        fp = await _pair_fingerprint(src, out)
        comparison = (_compare_key(src, out, float(duration or 0), fp, "report", source_offset), frames)


def remember_pair(ctx, *, fp=None):
    global last_pair
    paths = (ctx.dl, ctx.out, float(ctx.input_duration or 0))
    offset = _source_offset(getattr(ctx, "decisions", None))
    last_pair = _compare_key(*paths, fp, time.monotonic(), offset)
    if (
        comparison
        and comparison[0] == _compare_key(*paths, comparison[0][3], "report", offset)
        and (fp is None or comparison[0][3] == fp)
    ):
        last_pair = comparison[0]


async def _comparison_midpoints(src, out, duration, offset=0.0):
    from bot.utils.media_profile import cached_media_profile, inspect_local_media
    from bot.utils.quality_utils import _comparison_window

    async def local_profile(path):
        try:
            cached = await cached_media_profile(path)
            if cached is not None:
                return cached
            return await asyncio.wait_for(inspect_local_media(path), timeout=2)
        except (OSError, RuntimeError, TimeoutError, ValueError):
            return {}

    source, output = await asyncio.gather(local_profile(src), local_profile(out))
    try:
        src_start, out_start, shared = _comparison_window(source, output, duration, offset)
    except ValueError:
        return offset + duration / 2, duration / 2
    return src_start + shared / 2, out_start + shared / 2


def _current_comparison_pair(*, live=False):
    active = job_control.active
    uploading = upload_pipeline.active_context
    if not live and uploading and uploading.dl_to_clean and uploading.out:
        return _compare_key(
            uploading.dl_to_clean, uploading.out, float(uploading.input_duration or 0),
            None, id(uploading), _source_offset(getattr(uploading, "lineage", None)),
        ), "upload"
    if active and active.stage == "encode":
        job = active.job
        return _compare_key(
            job.dl, job.out, float(job.input_duration or 0), None, id(job),
            _source_offset(getattr(job, "decisions", None)),
        ), "encode"
    return (None, "encode") if live else (last_pair, "last")


async def compare(request):
    global live_comparison, _live_comparison_at
    if request.query.get("saved") == "1":
        # The completed report is published as one immutable-by-convention
        # snapshot. It does not need to wait for a live FFmpeg extraction.
        saved = comparison
        if not saved:
            raise web.HTTPNotFound()
        return web.json_response(saved[1], headers=NO_CACHE_HEADERS)
    async with _frame_slot():
        expected = request.query.get("preview_id")
        live = request.query.get("live") == "1" or expected is not None

        def current_attempt():
            active = job_control.active
            if getattr(active, "stage", None) != "encode":
                return None
            return preview_identity(getattr(active.job, "encode", None))

        attempt = current_attempt() if live else None
        if expected is not None and expected != attempt:
            raise web.HTTPConflict()
        pair, phase = _current_comparison_pair(live=live)
        if not pair:
            raise web.HTTPNotFound()

        def pair_is_current():
            return (
                _current_comparison_pair(live=live) == (pair, phase)
                and (not live or current_attempt() == attempt)
            )
        src, out, duration, tag = pair[0], pair[1], float(pair[2] or 0), pair[-1]
        offset = pair[-2] if len(pair) == 6 else 0.0
        fp = await _pair_fingerprint(src, out)
        # Stat calls yield to the pipeline. Recheck ownership before returning
        # an already-cached comparison as well as after fresh frame extraction.
        if not pair_is_current():
            raise web.HTTPConflict()
        cache_tag = ("live", attempt or tag) if live else (None if all(fp) else tag)
        cache_key = _compare_key(src, out, duration, fp, cache_tag, offset)
        if not live and comparison and comparison[0] == _compare_key(src, out, duration, fp, "report", offset):
            return web.json_response(comparison[1], headers=NO_CACHE_HEADERS)
        if live_comparison and live_comparison[0] == cache_key:
            return web.json_response(live_comparison[1], headers=NO_CACHE_HEADERS)
        images = {}
        preview_duration = duration
        active = job_control.active
        if phase == "encode" and active is not None and id(active.job) == tag:
            progress = getattr(getattr(active.job, "encode", None), "_progress_state", None)
            try:
                processed = float(progress.get_processed_seconds())
                if math.isfinite(processed) and processed >= 0:
                    # An in-progress container may not expose its video length
                    # yet. Never fall back to a midpoint beyond encoded data.
                    preview_duration = min(duration, processed) if duration > 0 else processed
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass
        timestamps = (
            await _comparison_midpoints(src, out, preview_duration, offset)
            if all(fp) else (offset + preview_duration / 2, preview_duration / 2)
        )
        if phase == "encode":
            # Decode the actual output frame first: differing source/output
            # cadence may round an identical requested seek to different scenes.
            encoded, actual = await timed_frame(out, timestamps[1])
            correction = actual - timestamps[1]
            if correction < -0.05 or correction > max(0.1, preview_duration / 2 + 0.1):
                raise web.HTTPConflict(text="Encoded frame is outside the comparison window")
            source_target = max(0, timestamps[0] + correction)
            source, source_time = await timed_frame(src, source_target)
            # Sparse or damaged streams can seek far away from their requested
            # media time. Prefer no comparison over unrelated scenes.
            if abs(source_time - source_target) > 0.25:
                raise web.HTTPConflict(text="Source picture is too far from the encoded moment")
            images = {"before": _image_url(source), "after": _image_url(encoded)}
            if live and source_time >= 0 and actual >= 0:
                # These values belong to the decoded images, not the requested
                # seek. Keep them with the cached pair and report each file's
                # own media clock (including any source trim offset).
                images["frame_times"] = {
                    "before_seconds": round(source_time, 3),
                    "after_seconds": round(actual, 3),
                    "alignment_error_ms": round(abs(source_time - source_target) * 1000),
                }
        else:
            for label, path, timestamp in zip(("before", "after"), (src, out), timestamps):
                images[label] = _image_url(await frame(path, timestamp))
        after = await _pair_fingerprint(src, out)
        # Two separate frame extractions must belong to one source and job.
        # An active encoder may legitimately append to the same output inode;
        # accept that picture but never cache it under a changing fingerprint.
        output_grew = (
            phase == "encode" and fp[1] is not None and after[1] is not None
            and fp[1][:2] == after[1][:2] and after[1][2] > fp[1][2]
        )
        if (
            not pair_is_current() or fp[0] != after[0]
            or (fp[1] != after[1] and not output_grew)
        ):
            raise web.HTTPConflict()
        if fp == after:
            def _frame_raw_bytes(val) -> int:
                if isinstance(val, str) and "," in val:
                    b64 = val.split(",", 1)[1]
                    pad = 2 if b64.endswith("==") else (1 if b64.endswith("=") else 0)
                    return max(0, (len(b64) * 3) // 4 - pad)
                return len(val) if isinstance(val, (bytes, bytearray, str)) else 0

            if all(_frame_raw_bytes(v) <= LIVE_COMPARISON_MAX_BYTES for v in images.values()):
                live_comparison = (cache_key, images)
                _live_comparison_at = time.monotonic()
        return web.json_response(images, headers=NO_CACHE_HEADERS)
