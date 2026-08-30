"""
Temporary Media Gateway Server.

Provides a secure, non-buffering, streaming HTTP media endpoint for remote uploaders
(TurboViPlay and DoodStream).

Supports:
- HEAD and GET
- HTTP Range requests (206 Partial Content, Content-Range)
- Streamed chunk delivery without loading media into RAM
- Deterministic file descriptor cleanup
- Zero extra processes (runs on bot event loop via aiohttp.web)
"""

import asyncio
import mimetypes
import os
from typing import Optional, Tuple

from aiohttp import web

from bot import LOGS
from .token_store import token_store

CHUNK_SIZE = 64 * 1024  # 64 KB streaming chunks


def _get_content_type(filepath: str) -> str:
    mime, _ = mimetypes.guess_type(filepath)
    if mime:
        return mime
    ext = os.path.splitext(filepath)[1].lower()
    if ext in (".mkv", ".mkv_"):
        return "video/x-matroska"
    elif ext in (".mp4", ".m4v"):
        return "video/mp4"
    elif ext in (".webm",):
        return "video/webm"
    elif ext in (".avi",):
        return "video/x-msvideo"
    return "application/octet-stream"


def _parse_range_header(range_header: str, file_size: int) -> Optional[Tuple[int, int]]:
    """
    Parse HTTP Range header: 'bytes=start-end', 'bytes=start-', 'bytes=-suffix'.
    Returns (start, end) tuple or None if invalid/unsatisfiable.
    """
    if not range_header or not range_header.startswith("bytes="):
        return None

    range_spec = range_header[6:].strip()
    # If multiple ranges requested, we only support single range
    if "," in range_spec:
        range_spec = range_spec.split(",")[0].strip()

    if "-" not in range_spec:
        return None

    parts = range_spec.split("-", 1)
    start_str, end_str = parts[0].strip(), parts[1].strip()

    try:
        if start_str and end_str:
            start = int(start_str)
            end = int(end_str)
        elif start_str:
            start = int(start_str)
            end = file_size - 1
        elif end_str:
            # Suffix byte range
            suffix_len = int(end_str)
            if suffix_len <= 0:
                return None
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            return None

        if start < 0 or start > end or start >= file_size:
            return None

        end = min(end, file_size - 1)
        return start, end
    except ValueError:
        return None


async def handle_health(request: web.Request) -> web.Response:
    """Simple health check endpoint."""
    return web.Response(text="OK", status=200)


async def handle_media(request: web.Request) -> web.StreamResponse:
    """
    Serve authorized media file with streaming and Range request support.
    URL format: /media/{token}/{filename}
    """
    token = request.match_info.get("token")
    if not token:
        raise web.HTTPNotFound(text="Missing media token")

    media_entry = await token_store.get_token(token)
    if not media_entry:
        LOGS.warning(f"[media_gateway] Access denied: invalid/expired token")
        raise web.HTTPNotFound(text="Invalid, expired, or revoked media token")

    filepath = media_entry.filepath
    if not os.path.isfile(filepath):
        LOGS.error(f"[media_gateway] Registered file not found on disk: {filepath}")
        raise web.HTTPNotFound(text="Media file not found")

    file_size = os.path.getsize(filepath)
    content_type = _get_content_type(filepath)
    is_head = request.method == "HEAD"

    # Base response headers
    base_headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": content_type,
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Content-Disposition": f'inline; filename="{os.path.basename(filepath)}"',
    }

    range_header = request.headers.get("Range")
    if range_header:
        range_val = _parse_range_header(range_header, file_size)
        if range_val is None:
            # 416 Range Not Satisfiable
            headers = dict(base_headers)
            headers["Content-Range"] = f"bytes */{file_size}"
            return web.Response(status=416, headers=headers)

        start, end = range_val
        length = end - start + 1
        status = 206
        headers = dict(base_headers)
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        headers["Content-Length"] = str(length)
    else:
        start = 0
        end = file_size - 1
        length = file_size
        status = 200
        headers = dict(base_headers)
        headers["Content-Length"] = str(file_size)

    if is_head:
        return web.Response(status=status, headers=headers)

    response = web.StreamResponse(status=status, headers=headers)
    await response.prepare(request)

    reader_acquired = await token_store.acquire_reader(token)
    if not reader_acquired:
        LOGS.warning(f"[media_gateway] Failed to acquire reader for token_id={media_entry.token_hash}")
        raise web.HTTPForbidden(text="Token no longer active")

    try:
        # Stream the file chunk by chunk without loading everything into memory
        bytes_to_send = length
        loop = asyncio.get_running_loop()

        with open(filepath, "rb") as f:
            if start > 0:
                f.seek(start)

            while bytes_to_send > 0:
                chunk_to_read = min(CHUNK_SIZE, bytes_to_send)
                # Read chunk via executor to avoid blocking the event loop
                chunk = await loop.run_in_executor(None, f.read, chunk_to_read)
                if not chunk:
                    break
                await response.write(chunk)
                bytes_to_send -= len(chunk)

        await response.write_eof()
    except (asyncio.CancelledError, ConnectionResetError, web.HTTPException):
        # Client aborted connection (normal for remote range checks or disconnects)
        pass
    except Exception as exc:
        LOGS.error(f"[media_gateway] Streaming error: {exc}")
    finally:
        await token_store.release_reader(token)

    return response


class MediaGatewayService:
    def __init__(self):
        self.app = web.Application()
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self.port: Optional[int] = None
        self._purge_task: Optional[asyncio.Task] = None
        self._setup_routes()

    def _setup_routes(self):
        self.app.router.add_route("GET", "/health", handle_health)
        self.app.router.add_route("GET", "/media/{token}/{filename}", handle_media)
        self.app.router.add_route("HEAD", "/media/{token}/{filename}", handle_media)

    async def _periodic_purge(self):
        """Background task to periodically purge expired tokens."""
        while True:
            try:
                await asyncio.sleep(300)  # Every 5 minutes
                purged = await token_store.purge_expired()
                if purged > 0:
                    LOGS.info(f"[media_gateway] Purged {purged} expired media token(s)")
            except asyncio.CancelledError:
                break
            except Exception as exc:
                LOGS.error(f"[media_gateway] Purge error: {exc}")

    async def start(self, port: int = 8080, host: str = "0.0.0.0") -> None:
        """Start the aiohttp media server."""
        if self.runner is not None:
            LOGS.info(f"[media_gateway] Media Gateway is already running on port {self.port}")
            return

        self.port = port
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host, port)
        await self.site.start()
        self._purge_task = asyncio.create_task(self._periodic_purge())
        LOGS.info(f"[media_gateway] Media Gateway HTTP server started on {host}:{port}")

    async def stop(self) -> None:
        """Gracefully stop the media server."""
        if self._purge_task:
            self._purge_task.cancel()
            try:
                await self._purge_task
            except asyncio.CancelledError:
                pass
            self._purge_task = None

        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
            LOGS.info("[media_gateway] Media Gateway HTTP server stopped")


# Singleton gateway service
media_gateway = MediaGatewayService()
