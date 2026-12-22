"""Authenticated Telegram byte streams and bounded local frame extraction."""

import asyncio
import base64
import hashlib
import math
import os
import re
import time
from collections import OrderedDict
from contextlib import aclosing, suppress
from io import BytesIO
from urllib.parse import quote

from aiohttp import web

from bot import pyro
from bot.config import _bot
from bot.utils.media_sampling import display_frame_scale
from bot.utils.tg_gate import tg_gate
from bot.workers.auto import job_control
from bot.workers.auto.pipeline import upload_pipeline
from bot.workers.encoders.encode import get_all_active_encoders

CHUNK = 1 << 20
MAX_MEDIA_STREAMS = 2
STREAM_TIMEOUT = 30
slots = asyncio.BoundedSemaphore(MAX_MEDIA_STREAMS)
thumbs = OrderedDict()
frame_lock = asyncio.Lock()
PREVIEW_TTL = 2.0
PREVIEW_FRESH_MIN_INTERVAL = 1.0
NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}
preview_cache = None
comparison = None
live_comparison = None
last_pair = None


def history_id(row):
    if not isinstance(row, dict):
        return None
    if row.get("output_chat") and row.get("output_msg"):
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


async def telegram(request, *, session=None):
    key = request.match_info["history_id"]
    history = _bot.encode_history
    records = history.get("records") if isinstance(history, dict) else None
    if not isinstance(records, (list, tuple)):
        raise web.HTTPNotFound()
    row = next((r for r in records if history_id(r) == key), None)
    if not row:
        raise web.HTTPNotFound()
    thumb = request.match_info["kind"] == "thumb"
    if thumb and key in thumbs and thumbs[key][0] > time.monotonic():
        thumbs.move_to_end(key)
        return web.Response(body=thumbs[key][1], content_type="image/jpeg")
    async with slots, tg_gate.media_download_slot():
        try:
            async with asyncio.timeout(STREAM_TIMEOUT):
                msg = await tg_gate.execute(
                    pyro.get_messages, row["output_chat"], row["output_msg"], max_retries=0
                )
        except TimeoutError:
            raise web.HTTPGatewayTimeout() from None
        except Exception as exc:
            raise web.HTTPBadGateway() from exc
        item = getattr(msg, "video", None) or getattr(msg, "document", None)
        if not item or item.file_size is None:
            raise web.HTTPNotFound()
        if item.file_size == 0 and not thumb:
            byte_range(request, 0)
            return web.Response(body=b"", headers={"Accept-Ranges": "bytes"})
        if thumb:
            candidates = (
                getattr(item, "thumbs", None)
                or getattr(getattr(item, "video_cover", None), "thumbs", None)
                or []
            )
            picture = next(
                (
                    p
                    for p in reversed(candidates)
                    if (getattr(p, "file_size", 0) or 0) <= 524288
                ),
                None,
            )
            if not picture:
                raise web.HTTPNotFound()
            try:
                async with asyncio.timeout(STREAM_TIMEOUT), aclosing(
                    pyro.stream_media(picture, limit=1)
                ) as chunks:
                    data = await anext(chunks, b"")
            except TimeoutError:
                raise web.HTTPGatewayTimeout() from None
            except Exception as exc:
                raise web.HTTPBadGateway() from exc
            if not data or len(data) > 524288:
                raise web.HTTPNotFound()
            thumbs[key] = (time.monotonic() + 120, data)
            thumbs.move_to_end(key)
            if len(thumbs) > 16:
                thumbs.popitem(last=False)
            return web.Response(body=data, content_type="image/jpeg")

        size = item.file_size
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
                    msg, offset=offset, limit=(stop - 1) // CHUNK - offset + 1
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
    if not path or not await asyncio.to_thread(os.path.isfile, path):
        raise web.HTTPNotFound()
    try:
        # Keep the existing byte cap and one five-second wall-clock budget.
        # Retry only an oversized genuine JPEG at smaller dimensions.
        async with asyncio.timeout(5):
            try:
                return await _extract_dashboard_frame(path, seconds, 720, 1280, 4)
            except _FrameTooLarge:
                return await _extract_dashboard_frame(path, seconds, 480, 854, 6)
    except TimeoutError:
        raise web.HTTPGatewayTimeout() from None
    except _FrameTooLarge:
        raise web.HTTPNotFound() from None


async def _extract_dashboard_frame(path, seconds, width, height, quality):
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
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
        display_frame_scale(width, height),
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
        stderr=asyncio.subprocess.DEVNULL,
    )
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
    except (TimeoutError, asyncio.CancelledError, web.HTTPNotFound, _FrameTooLarge):
        with suppress(ProcessLookupError):
            proc.kill()
        # Drain the pipe after killing to unblock the subprocess transport.
        while await proc.stdout.read(65536):
            pass
        await proc.wait()
        raise
    if proc.returncode or not data or len(data) > 262144:
        raise web.HTTPNotFound()
    return data


async def preview(request):
    global preview_cache
    fresh = request.query.get("fresh") == "1"
    async with frame_lock:
        encoder = next(iter(get_all_active_encoders()), None)
        if not encoder:
            preview_cache = None
            raise web.HTTPNotFound()
        raw_sec = encoder._progress_state.get_processed_seconds()
        try:
            num_sec = float(raw_sec or 0)
        except (TypeError, ValueError):
            num_sec = 0.0
        # Keep whole-second cache keys without seeking past the processed position.
        processed_sec = max(0, math.floor(num_sec)) if math.isfinite(num_sec) else 0
        fingerprint = await asyncio.to_thread(_file_fingerprint, encoder._input_file)
        key = (id(encoder), encoder._input_file, processed_sec, fingerprint)
        now = time.monotonic()
        same_job = bool(preview_cache and preview_cache[0][:2] == key[:2] and preview_cache[0][3] == fingerprint)
        if same_job:
            cached_key, expires_at, extracted_at, cached_data = preview_cache
            if fresh:
                use_cache = (now - extracted_at) < PREVIEW_FRESH_MIN_INTERVAL
            else:
                use_cache = cached_key == key and expires_at > now
        else:
            use_cache = False
        if not use_cache:
            data = await frame(key[1], processed_sec)
            done_at = time.monotonic()
            preview_cache = (key, done_at + PREVIEW_TTL, done_at, data)
        cached_key, _, _, cached_data = preview_cache
        return web.Response(
            body=cached_data,
            content_type="image/jpeg",
            headers={
                **NO_CACHE_HEADERS,
                "X-Frame-Seconds": str(cached_key[2]),
            },
        )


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


async def save_midpoint(src, out, duration, images):
    """Retain the latest quality report's original frames after temporary files expire."""
    global comparison
    try:
        frames = await asyncio.to_thread(_report_frames, images)
    except (ValueError, OSError):
        return
    if frames:
        fp = await _pair_fingerprint(src, out)
        comparison = ((src, out, float(duration or 0), fp, "report"), frames)


def remember_pair(ctx, *, fp=None):
    global last_pair
    paths = (ctx.dl, ctx.out, float(ctx.input_duration or 0))
    last_pair = (*paths, fp, time.monotonic())
    if (
        comparison
        and len(comparison[0]) == 5
        and comparison[0][:3] == paths
        and comparison[0][4] == "report"
        and (fp is None or comparison[0][3] == fp)
    ):
        last_pair = comparison[0]


async def _comparison_midpoints(src, out, duration):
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
        src_start, out_start, shared = _comparison_window(source, output, duration, 0)
    except ValueError:
        return duration / 2, duration / 2
    return src_start + shared / 2, out_start + shared / 2


async def compare(request):
    global live_comparison
    async with frame_lock:
        if request.query.get("saved") == "1":
            if not comparison:
                raise web.HTTPNotFound()
            return web.json_response(comparison[1], headers=NO_CACHE_HEADERS)
        active = job_control.active
        pair = last_pair
        uploading = upload_pipeline.active_context
        if uploading and uploading.dl_to_clean and uploading.out:
            pair = (
                uploading.dl_to_clean,
                uploading.out,
                float(uploading.input_duration or 0),
                id(uploading),
            )
        elif active and active.stage == "encode":
            job = active.job
            pair = (job.dl, job.out, float(job.input_duration or 0), id(job))
        if not pair:
            raise web.HTTPNotFound()
        src, out, duration, tag = pair[0], pair[1], float(pair[2] or 0), pair[-1]
        fp = await _pair_fingerprint(src, out)
        cache_key = (src, out, duration, fp, None if all(fp) else tag)
        if comparison and comparison[0] == (src, out, duration, fp, "report"):
            return web.json_response(comparison[1], headers=NO_CACHE_HEADERS)
        if live_comparison and live_comparison[0] == cache_key:
            return web.json_response(live_comparison[1], headers=NO_CACHE_HEADERS)
        images = {}
        timestamps = await _comparison_midpoints(src, out, duration) if all(fp) else (duration / 2,) * 2
        for label, path, timestamp in zip(("before", "after"), (src, out), timestamps):
            images[label] = _image_url(await frame(path, timestamp))
        live_comparison = (cache_key, images)
        return web.json_response(images, headers=NO_CACHE_HEADERS)
