"""
TurboViPlay Direct Web Uploader.

Directly uploads local media files to TurboViPlay using dynamic upload server discovery:
1. Discover upload server:
     GET https://api.turboviplay.com/uploadserver?keyApi={keyApi}
2. Stream local file via multipart/form-data POST:
     POST {upload_server}
     Fields: keyapi, file (streaming binary), folder_id (optional)
"""

from bot.utils.file_io import file_io
import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any

import aiofiles
import aiohttp

from bot import LOGS
from bot.config import conf
from bot.utils.http_pool import get_http_session

TURBO_API_BASE = "https://api.turboviplay.com"
_MAX_RETRIES = 3
_CONNECT_TIMEOUT_S = 30
_SOCK_READ_TIMEOUT_S = 120
_READ_TIMEOUT_S = 3600  # Large files may take substantial time to stream
_CHUNK_SIZE = 1024 * 1024  # 1 MiB async streaming chunk reads


@dataclass
class TurboUploadResult:
    success: bool = False
    state: str = "PENDING"  # "SUCCESS", "FAILED"
    video_id: str | None = None
    filecode: str | None = None
    slug: str | None = None
    title: str | None = None
    folder_id: str | None = None
    raw_response: dict | None = field(default=None, repr=False)
    error: str | None = None
    retryable: bool = False
    http_status: int | None = None


def _extract_turbo_success_payload(
    body: Any,
    default_filename: str,
    default_folder: str | None = None,
) -> dict | None:
    """
    Defensively extracts success fields (video_id, slug, title, folder_id) from Turbo response.
    Returns a dict with extracted fields if a valid video ID/filecode is found, else None.

    Supported success shapes:
      - Shape A: {"videoID": "6a93fbcfa8beb", "title": "..."}
      - Shape B: {"videoID": {"status": 0, "slug": "...", "title": "...", "format": "mp4", "folder_id": 13}, "title": "..."}
      - Shape C: {"msg": "OK", "status": 200, "result": [{"filecode": "...", "title": "..."}]}
    """
    if not isinstance(body, dict):
        return None

    video_id = None
    slug = None
    res_title = default_filename
    res_folder = default_folder

    # 1. Check top-level "videoID" (or "videoid", "video_id")
    video_id_val = body.get("videoID") or body.get("videoid") or body.get("video_id")
    if video_id_val is not None:
        if isinstance(video_id_val, str) and video_id_val.strip():
            video_id = video_id_val.strip()
            res_title = body.get("title") or res_title
            res_folder = body.get("folder_id") or res_folder
            slug = body.get("slug")
        elif isinstance(video_id_val, dict):
            slug = video_id_val.get("slug")
            video_id = str(
                slug
                or video_id_val.get("id")
                or video_id_val.get("videoID")
                or video_id_val.get("filecode")
                or ""
            ).strip() or None
            res_title = video_id_val.get("title") or body.get("title") or res_title
            res_folder = video_id_val.get("folder_id") or body.get("folder_id") or res_folder
        elif isinstance(video_id_val, (int, float)):
            video_id = str(video_id_val)
            res_title = body.get("title") or res_title
            res_folder = body.get("folder_id") or res_folder

    # 2. Check top-level "filecode" / "id"
    if not video_id:
        filecode_val = body.get("filecode") or body.get("id")
        if filecode_val is not None and isinstance(filecode_val, (str, int)) and str(filecode_val).strip():
            video_id = str(filecode_val).strip()
            slug = body.get("slug")
            res_title = body.get("title") or res_title
            res_folder = body.get("folder_id") or res_folder

    # 3. Check "result" key (list or dict)
    if not video_id and "result" in body:
        result_data = body.get("result")
        first_item = None
        if isinstance(result_data, list) and result_data:
            first_item = result_data[0]
        elif isinstance(result_data, dict):
            first_item = result_data

        if isinstance(first_item, dict):
            v_val = first_item.get("videoID") or first_item.get("videoid") or first_item.get("video_id")
            if isinstance(v_val, str) and v_val.strip():
                video_id = v_val.strip()
            elif isinstance(v_val, dict):
                slug = v_val.get("slug")
                video_id = str(slug or v_val.get("id") or v_val.get("filecode") or "").strip() or None
                res_folder = v_val.get("folder_id") or res_folder
            if not video_id:
                fc = first_item.get("filecode") or first_item.get("id")
                if fc is not None and str(fc).strip():
                    video_id = str(fc).strip()
            slug = first_item.get("slug") or slug
            res_title = first_item.get("title") or res_title
            res_folder = first_item.get("folder_id") or res_folder

    if video_id:
        return {
            "video_id": str(video_id),
            "filecode": str(video_id),
            "slug": str(slug) if slug else None,
            "title": str(res_title) if res_title else default_filename,
            "folder_id": str(res_folder) if res_folder else None,
        }

    return None


async def get_turbo_upload_server(
    api_key: str,
    api_base: str | None = None,
) -> str | None:
    """
    Query TurboViPlay API for an active upload server URL.

    Endpoint: GET https://api.turboviplay.com/uploadserver?keyApi={keyApi}
    """
    base = api_base or TURBO_API_BASE
    endpoint = f"{base.rstrip('/')}/uploadserver"
    params = {"keyApi": api_key}

    timeout = aiohttp.ClientTimeout(
        total=20,
        connect=_CONNECT_TIMEOUT_S,
        sock_connect=_CONNECT_TIMEOUT_S,
        sock_read=20,
    )
    try:
        from urllib.parse import urljoin

        from bot.web.intake import resolve_and_validate_public_http_url

        session = await get_http_session()
        cur_url = endpoint
        req_params = params
        for _ in range(5):
            cur_url = await resolve_and_validate_public_http_url(
                cur_url, fail_closed_on_dns_error=True
            )
            async with session.get(
                cur_url, params=req_params, timeout=timeout, allow_redirects=False
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        return None
                    cur_url = urljoin(cur_url, loc)
                    req_params = None
                    continue
                if resp.status != 200:
                    LOGS.warning(f"[turbo] Failed to get upload server (HTTP {resp.status})")
                    return None

                data = await resp.json(content_type=None)
                if isinstance(data, dict):
                    result = data.get("result") or data.get("server") or data.get("upload_server")
                    if result:
                        return str(result).strip()
                    if "url" in data:
                        return str(data["url"]).strip()
                return None
        return None
    except Exception as exc:
        LOGS.warning(f"[turbo] Error during upload server discovery: {type(exc).__name__}")
        return None


class _TurboUploadCancelled(Exception):
    """Internal control-flow signal for user-cancelled TurboViPlay chunk streaming."""


async def upload_to_turbo_direct(
    filepath: str,
    title: str | None = None,
    folder_id: str | None = None,
    api_base: str | None = None,
    cancel_check=None,
) -> TurboUploadResult:
    """
    Stream a local media file directly to TurboViPlay via multipart Web Upload.

    Args:
        filepath: Absolute path to the local validated media file.
        title: Optional display title for the video.
        folder_id: Optional destination folder ID / name.
        api_base: Override API base URL (for testing).

    Returns:
        TurboUploadResult with SUCCESS or FAILED state.
    """
    def _is_cancelled() -> bool:
        try:
            return bool(cancel_check and cancel_check())
        except Exception:
            return False

    if _is_cancelled():
        return TurboUploadResult(
            success=False,
            state="CANCELLED",
            error="Upload was cancelled",
            retryable=False,
        )

    if not conf.TURBO_API_KEY:
        return TurboUploadResult(
            success=False,
            state="FAILED",
            error="TURBO_API_KEY is not configured",
            retryable=False,
        )

    if not filepath or not await file_io(os.path.exists, filepath):
        return TurboUploadResult(
            success=False,
            state="FAILED",
            error=f"Local file not found: {filepath}",
            retryable=False,
        )

    file_size = await file_io(os.path.getsize, filepath)
    if file_size == 0:
        return TurboUploadResult(
            success=False,
            state="FAILED",
            error=f"Cannot upload 0-byte file: {filepath}",
            retryable=False,
        )

    target_folder = folder_id or conf.TURBO_FOLDER_ID
    filename = title or os.path.basename(filepath)
    LOGS.info(
        f"[turbo] Starting direct Web Upload | file={os.path.basename(filepath)} | "
        f"size={file_size} bytes"
    )

    last_exc = None
    for attempt in range(1, _MAX_RETRIES + 1):
        if _is_cancelled():
            return TurboUploadResult(
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )

        # Step 1: Discover dynamic upload server
        upload_server_url = await get_turbo_upload_server(
            api_key=conf.TURBO_API_KEY,
            api_base=api_base,
        )
        if _is_cancelled():
            return TurboUploadResult(
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )
        if not upload_server_url:
            LOGS.warning(f"[turbo] No upload server returned (attempt {attempt}/{_MAX_RETRIES})")
            if attempt < _MAX_RETRIES:
                await asyncio.sleep(min(2 ** attempt * 2, 10))
                continue
            return TurboUploadResult(
                success=False,
                state="FAILED",
                error="Failed to discover TurboViPlay upload server",
                retryable=True,
            )

        # Step 2: Enforce HTTPS and public host validation before sending TURBO_API_KEY
        if not str(upload_server_url).lower().startswith("https://"):
            return TurboUploadResult(
                success=False,
                state="FAILED",
                error="Upload server URL must use HTTPS",
                retryable=False,
            )
        try:
            from bot.web.intake import resolve_and_validate_public_http_url

            upload_server_url = await resolve_and_validate_public_http_url(
                upload_server_url, fail_closed_on_dns_error=True
            )
        except Exception as exc:
            LOGS.warning(
                f"[turbo] Rejected upload server URL: {type(exc).__name__}"
            )
            return TurboUploadResult(
                success=False,
                state="FAILED",
                error=f"Invalid or disallowed upload server URL ({type(exc).__name__})",
                retryable=False,
            )

        # Stream local file asynchronously via aiofiles without blocking the event loop
        try:
            timeout = aiohttp.ClientTimeout(
                total=None,
                connect=_CONNECT_TIMEOUT_S,
                sock_connect=_CONNECT_TIMEOUT_S,
                sock_read=_SOCK_READ_TIMEOUT_S,
            )
            from bot.utils.transfer_watchdog import MissingReceipt, watch
            async with aiofiles.open(filepath, "rb") as af, watch(90, uploading=True) as progress:
                async def _iter_file_chunks(chunk_size: int = _CHUNK_SIZE):
                    while True:
                        if _is_cancelled():
                            raise _TurboUploadCancelled("Turbo upload cancelled")
                        chunk = await af.read(chunk_size)
                        if not chunk:
                            progress.sent = True
                            break
                        yield chunk
                        progress.update(progress.current + len(chunk))

                session = await get_http_session()
                form = aiohttp.FormData()
                form.add_field("keyapi", conf.TURBO_API_KEY)
                if target_folder:
                    form.add_field("folder_id", str(target_folder))
                form.add_field(
                    "file",
                    _iter_file_chunks(),
                    filename=filename,
                    content_type="application/octet-stream",
                )

                async with session.post(
                    upload_server_url, data=form, timeout=timeout, allow_redirects=False
                ) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"Upload server returned unexpected redirect (HTTP {resp.status})",
                                retryable=False,
                            )
                        is_retryable_status = resp.status in (408, 429) or resp.status >= 500
                        retry_delay = min(2 ** attempt * 2, 10)
                        if resp.status == 429:
                            ra = resp.headers.get("Retry-After")
                            if ra and str(ra).strip().isdigit():
                                retry_delay = max(1, min(int(ra.strip()), 30))
                        raw_chunks = bytearray()
                        truncated = False
                        async for chunk in resp.content.iter_chunked(8192):
                            remaining = 65_536 - len(raw_chunks)
                            if remaining <= 0:
                                truncated = True
                                break
                            raw_chunks.extend(chunk[:remaining])
                            if len(chunk) > remaining:
                                truncated = True
                                break
                        body_text = raw_chunks.decode("utf-8", errors="replace")
                        try:
                            if truncated:
                                raise ValueError("Response body exceeded 64 KiB")
                            body = json.loads(body_text)
                        except Exception:
                            if is_retryable_status:
                                last_exc = RuntimeError(f"HTTP {resp.status}: {body_text[:200]}")
                                LOGS.warning(
                                    f"[turbo] Retryable server response (HTTP {resp.status}), "
                                    f"attempt {attempt}/{_MAX_RETRIES}"
                                )
                                if attempt < _MAX_RETRIES and not _is_cancelled():
                                    await asyncio.sleep(retry_delay)
                                    continue
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"Non-JSON response (HTTP {resp.status}): {body_text[:200]}",
                                retryable=is_retryable_status,
                            )

                        if resp.status >= 400:
                            msg = body.get("msg", "") if isinstance(body, dict) else str(body)
                            if is_retryable_status:
                                last_exc = RuntimeError(f"HTTP {resp.status}: {msg}")
                                LOGS.warning(
                                    f"[turbo] Retryable HTTP error ({resp.status}), "
                                    f"attempt {attempt}/{_MAX_RETRIES}: {msg}"
                                )
                                if attempt < _MAX_RETRIES and not _is_cancelled():
                                    await asyncio.sleep(retry_delay)
                                    continue
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"HTTP {resp.status}: {msg}",
                                retryable=is_retryable_status,
                                raw_response=body if isinstance(body, dict) else None,
                            )

                        # Parse success payload (videoID Shape A, Shape B, Shape C)
                        parsed_success = _extract_turbo_success_payload(
                            body=body,
                            default_filename=filename,
                            default_folder=str(target_folder) if target_folder else None,
                        )

                        if parsed_success:
                            v_id = parsed_success["video_id"]
                            res_title = parsed_success["title"]
                            LOGS.info(
                                f"[turbo] DIRECT/TURBO SUCCESS | video_id={v_id} | "
                                f"title={res_title}"
                            )
                            return TurboUploadResult(
                                success=True,
                                state="SUCCESS",
                                http_status=resp.status,
                                video_id=v_id,
                                filecode=parsed_success["filecode"],
                                slug=parsed_success["slug"],
                                title=res_title,
                                folder_id=parsed_success["folder_id"],
                                raw_response=body,
                            )
                        else:
                            err_msg = body.get("msg", str(body)) if isinstance(body, dict) else str(body)
                            LOGS.error(f"[turbo] TurboViPlay rejected file or missing videoID: {body}")
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"TurboViPlay rejected upload (no videoID): {err_msg}",
                                retryable=False,
                                raw_response=body if isinstance(body, dict) else None,
                            )

        except MissingReceipt:
            return TurboUploadResult(success=False, state="FAILED", error="Upload receipt unavailable", retryable=False)
        except _TurboUploadCancelled:
            LOGS.info(f"[turbo] Direct upload cancelled for {filepath}")
            return TurboUploadResult(
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )
        except asyncio.CancelledError:
            LOGS.info(f"[turbo] Direct upload cancelled for {filepath}")
            raise
        except (TimeoutError, aiohttp.ClientError) as exc:
            last_exc = type(exc).__name__
            LOGS.warning("[turbo] Network error on attempt %s (%s)", attempt, last_exc)

        if _is_cancelled():
            return TurboUploadResult(
                success=False,
                state="CANCELLED",
                error="Upload was cancelled",
                retryable=False,
            )
        if attempt < _MAX_RETRIES:
            await asyncio.sleep(min(2 ** attempt * 2, 10))

    LOGS.error(f"[turbo] DIRECT/TURBO FAILED after {_MAX_RETRIES} attempts | last_error={last_exc}")
    return TurboUploadResult(
        success=False,
        state="FAILED",
        error=f"Failed after {_MAX_RETRIES} attempts. Last: {last_exc}",
        retryable=True,
    )
