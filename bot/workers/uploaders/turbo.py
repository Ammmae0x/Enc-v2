"""
TurboViPlay uploader — streaming multipart upload via aiohttp.

Uploads local video files to TurboViPlay using the documented Web Upload API.
File content is streamed from disk; the entire file is never loaded into RAM.
"""

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

from bot.config import conf
from bot.utils.log_utils import logger

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
TURBO_API_BASE = "https://api.turboviplay.com"

# Max retries for transient failures (connection reset, 5xx, timeout)
_MAX_RETRIES = 3

# Connection timeout for individual requests
_CONNECT_TIMEOUT_S = 30

# Total upload timeout per attempt (large files need generous limits)
_UPLOAD_TIMEOUT_S = 3 * 3600  # 3 hours per attempt

# Inactivity timeout: if nothing happens for this long, consider the upload dead
_UPLOAD_INACTIVITY_S = 600  # 10 minutes


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass
class TurboUploadResult:
    success: bool = False
    video_id: Optional[str] = None
    slug: Optional[str] = None
    title: Optional[str] = None
    format: Optional[str] = None
    folder_id: Optional[str] = None
    raw_response: Optional[dict] = field(default=None, repr=False)
    error: Optional[str] = None
    retryable: bool = False
    http_status: Optional[int] = None


# ---------------------------------------------------------------------------
# Upload server cache
# ---------------------------------------------------------------------------
_upload_server_cache: Optional[str] = None
_upload_server_expiry: float = 0.0
_UPLOAD_SERVER_TTL = 1800  # 30 minutes


async def _get_upload_server(session: aiohttp.ClientSession) -> str:
    """
    Fetch the dynamic upload server endpoint from TurboViPlay.
    Caches the result for _UPLOAD_SERVER_TTL seconds.
    Returns the full upload URL.
    """
    global _upload_server_cache, _upload_server_expiry

    if _upload_server_cache and time.time() < _upload_server_expiry:
        return _upload_server_cache

    url = f"{TURBO_API_BASE}/uploadserver"
    params = {"keyApi": conf.TURBO_API_KEY}

    try:
        async with session.get(
            url,
            params=params,
            timeout=aiohttp.ClientTimeout(total=_CONNECT_TIMEOUT_S),
        ) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200:
                raise RuntimeError(
                    f"Upload server request failed: HTTP {resp.status} — {data}"
                )
            result = data.get("result")
            if not result:
                raise RuntimeError(
                    f"Upload server response missing 'result': {data}"
                )
            _upload_server_cache = result
            _upload_server_expiry = time.time() + _UPLOAD_SERVER_TTL
            return result
    except Exception as exc:
        _upload_server_cache = None
        raise RuntimeError(f"Failed to get upload server: {exc}") from exc


def _invalidate_upload_server():
    """Force refresh of the cached upload server on next request."""
    global _upload_server_cache, _upload_server_expiry
    _upload_server_cache = None
    _upload_server_expiry = 0


# ---------------------------------------------------------------------------
# Core upload function
# ---------------------------------------------------------------------------
async def upload_to_turbo(filepath: str, title: Optional[str] = None) -> TurboUploadResult:
    """
    Upload a local file to TurboViPlay via streaming multipart upload.

    The file is read in chunks via aiohttp's multipart streaming — it is
    never loaded entirely into memory.

    Args:
        filepath: absolute path to the local file
        title: optional title override (defaults to filename)

    Returns:
        TurboUploadResult with success/error info
    """
    if not conf.TURBO_API_KEY:
        return TurboUploadResult(
            success=False,
            error="TURBO_API_KEY not configured",
            retryable=False,
        )

    if not filepath or not os.path.isfile(filepath):
        return TurboUploadResult(
            success=False,
            error=f"File not found: {filepath}",
            retryable=False,
        )

    if title is None:
        title = os.path.basename(filepath)

    file_size = os.path.getsize(filepath)

    last_exc = None
    for attempt in range(_MAX_RETRIES):
        try:
            result = await _do_upload(filepath, title, file_size)
            if result.success:
                return result
            # Non-success but parsed — check if retryable
            if not result.retryable:
                return result
            last_exc = RuntimeError(result.error or "Upload failed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_exc = exc
            # Determine retryability
            _exc_str = str(exc).lower()
            retryable = any(kw in _exc_str for kw in [
                "timeout", "timed out", "connection reset",
                "connection aborted", "connection error",
                "500", "502", "503", "504",
                "upload server",
            ])
            if not retryable:
                return TurboUploadResult(
                    success=False,
                    error=str(exc),
                    retryable=False,
                )

        if attempt < _MAX_RETRIES - 1:
            delay = min(2 ** attempt * 2, 30)
            await asyncio.sleep(delay)

    return TurboUploadResult(
        success=False,
        error=f"All {_MAX_RETRIES} attempts failed. Last: {last_exc}",
        retryable=True,
    )


async def _do_upload(
    filepath: str, title: str, file_size: int
) -> TurboUploadResult:
    """
    Single upload attempt.

    Uses aiohttp's native file-streaming: open(filepath, 'rb') produces an
    io.BufferedReader, which aiohttp wraps in BufferedReaderPayload. That
    payload reads the file in 64KB chunks via run_in_executor, keeping RAM
    bounded regardless of file size.

    The file handle is opened fresh for each attempt and closed in a finally
    block to guarantee cleanup on success, failure, timeout, or cancellation.
    """
    f = open(filepath, "rb")
    try:
        connector = aiohttp.TCPConnector(
            limit=1,
            force_close=True,
        )
        timeout = aiohttp.ClientTimeout(
            total=_UPLOAD_TIMEOUT_S,
            connect=_CONNECT_TIMEOUT_S,
            sock_read=_UPLOAD_INACTIVITY_S,
            sock_connect=_CONNECT_TIMEOUT_S,
        )

        async with aiohttp.ClientSession(
            connector=connector, timeout=timeout
        ) as session:
            # Step 1: get upload server
            try:
                upload_server = await _get_upload_server(session)
            except RuntimeError as exc:
                _invalidate_upload_server()
                return TurboUploadResult(
                    success=False,
                    error=str(exc),
                    retryable=True,
                )

            # Step 2: build multipart form data with streaming
            form = aiohttp.FormData()
            form.add_field("keyapi", conf.TURBO_API_KEY)
            if conf.TURBO_FOLDER_ID:
                form.add_field("folder_id", str(conf.TURBO_FOLDER_ID))

            # Pass the file object directly — aiohttp reads it in 64KB
            # chunks via BufferedReaderPayload.write_with_length(), keeping
            # RAM usage independent of file size.
            form.add_field(
                "file",
                f,
                filename=os.path.basename(filepath),
                content_type="application/octet-stream",
            )

            try:
                async with session.post(
                    upload_server,
                    data=form,
                ) as resp:
                    # Read response body — response is typically small JSON
                    try:
                        body = await resp.json(content_type=None)
                    except Exception:
                        body_text = await resp.text()
                        return TurboUploadResult(
                            success=False,
                            http_status=resp.status,
                            error=f"Non-JSON response ({resp.status}): {body_text[:500]}",
                            retryable=resp.status >= 500,
                        )

                    if resp.status >= 400:
                        msg = body.get("msg", "") if isinstance(body, dict) else str(body)
                        retryable = resp.status >= 500
                        return TurboUploadResult(
                            success=False,
                            http_status=resp.status,
                            error=f"HTTP {resp.status}: {msg}",
                            retryable=retryable,
                        )

                    # Parse success response
                    result_data = body.get("result", body) if isinstance(body, dict) else {}
                    if isinstance(result_data, dict):
                        return TurboUploadResult(
                            success=True,
                            video_id=result_data.get("videoID"),
                            slug=result_data.get("slug"),
                            title=result_data.get("title", title),
                            format=result_data.get("format"),
                            folder_id=result_data.get("folder_id"),
                            raw_response=body,
                        )
                    else:
                        return TurboUploadResult(
                            success=False,
                            error=f"Unexpected result type: {type(result_data)}",
                            raw_response=body,
                            retryable=False,
                        )

            except asyncio.TimeoutError:
                _invalidate_upload_server()
                return TurboUploadResult(
                    success=False,
                    error="Upload timed out",
                    retryable=True,
                )
            except aiohttp.ClientError as exc:
                return TurboUploadResult(
                    success=False,
                    error=f"Network error: {exc}",
                    retryable=True,
                )
    finally:
        f.close()
