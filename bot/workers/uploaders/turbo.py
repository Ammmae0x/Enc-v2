"""
TurboViPlay Direct Web Uploader.

Directly uploads local media files to TurboViPlay using dynamic upload server discovery:
1. Discover upload server:
     GET https://api.turboviplay.com/uploadserver?keyApi={keyApi}
2. Stream local file via multipart/form-data POST:
     POST {upload_server}
     Fields: keyapi, file (streaming binary), folder_id (optional)
"""

import asyncio
import os
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

from bot import LOGS
from bot.config import conf

TURBO_API_BASE = "https://api.turboviplay.com"
_MAX_RETRIES = 3
_CONNECT_TIMEOUT_S = 30
_READ_TIMEOUT_S = 3600  # Large files may take substantial time to stream


@dataclass
class TurboUploadResult:
    success: bool = False
    state: str = "PENDING"  # "SUCCESS", "FAILED"
    video_id: Optional[str] = None
    filecode: Optional[str] = None
    slug: Optional[str] = None
    title: Optional[str] = None
    folder_id: Optional[str] = None
    raw_response: Optional[dict] = field(default=None, repr=False)
    error: Optional[str] = None
    retryable: bool = False
    http_status: Optional[int] = None


async def get_turbo_upload_server(
    api_key: str,
    api_base: Optional[str] = None,
) -> Optional[str]:
    """
    Query TurboViPlay API for an active upload server URL.

    Endpoint: GET https://api.turboviplay.com/uploadserver?keyApi={keyApi}
    """
    base = api_base or TURBO_API_BASE
    endpoint = f"{base.rstrip('/')}/uploadserver"
    params = {"keyApi": api_key}

    timeout = aiohttp.ClientTimeout(total=20, connect=_CONNECT_TIMEOUT_S)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(endpoint, params=params) as resp:
                if resp.status != 200:
                    LOGS.warning(f"[turbo] Failed to get upload server (HTTP {resp.status})")
                    return None

                data = await resp.json(content_type=None)
                if isinstance(data, dict):
                    status = data.get("status")
                    msg = str(data.get("msg", "")).upper()
                    result = data.get("result")
                    if (status in (200, "200") or msg == "OK") and result:
                        return str(result).strip()
                return None
    except Exception as exc:
        LOGS.warning(f"[turbo] Error during upload server discovery: {exc}")
        return None


async def upload_to_turbo_direct(
    filepath: str,
    title: Optional[str] = None,
    folder_id: Optional[str] = None,
    api_base: Optional[str] = None,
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
    if not conf.TURBO_API_KEY:
        return TurboUploadResult(
            success=False,
            state="FAILED",
            error="TURBO_API_KEY is not configured",
            retryable=False,
        )

    if not filepath or not os.path.exists(filepath):
        return TurboUploadResult(
            success=False,
            state="FAILED",
            error=f"Local file not found: {filepath}",
            retryable=False,
        )

    file_size = os.path.getsize(filepath)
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
        # Step 1: Discover dynamic upload server
        upload_server_url = await get_turbo_upload_server(
            api_key=conf.TURBO_API_KEY,
            api_base=api_base,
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

        # Step 2: Open a fresh file handle and stream multipart payload
        try:
            timeout = aiohttp.ClientTimeout(
                total=_READ_TIMEOUT_S,
                connect=_CONNECT_TIMEOUT_S,
            )
            async with aiohttp.ClientSession(timeout=timeout) as session:
                with open(filepath, "rb") as file_obj:
                    form = aiohttp.FormData()
                    form.add_field("keyapi", conf.TURBO_API_KEY)
                    if target_folder:
                        form.add_field("folder_id", str(target_folder))
                    form.add_field(
                        "file",
                        file_obj,
                        filename=filename,
                        content_type="application/octet-stream",
                    )

                    async with session.post(upload_server_url, data=form) as resp:
                        try:
                            body = await resp.json(content_type=None)
                        except Exception:
                            body_text = await resp.text()
                            if resp.status >= 500:
                                last_exc = RuntimeError(f"HTTP {resp.status}: {body_text[:200]}")
                                LOGS.warning(
                                    f"[turbo] Server error during upload (HTTP {resp.status}), "
                                    f"attempt {attempt}/{_MAX_RETRIES}"
                                )
                                if attempt < _MAX_RETRIES:
                                    await asyncio.sleep(min(2 ** attempt * 2, 10))
                                    continue
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"Non-JSON response (HTTP {resp.status}): {body_text[:200]}",
                                retryable=resp.status >= 500,
                            )

                        if resp.status >= 400:
                            msg = body.get("msg", "") if isinstance(body, dict) else str(body)
                            if resp.status >= 500:
                                last_exc = RuntimeError(f"HTTP {resp.status}: {msg}")
                                if attempt < _MAX_RETRIES:
                                    await asyncio.sleep(min(2 ** attempt * 2, 10))
                                    continue
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"HTTP {resp.status}: {msg}",
                                retryable=False,
                                raw_response=body if isinstance(body, dict) else None,
                            )

                        # Parse success payload
                        status_val = body.get("status") if isinstance(body, dict) else None
                        msg_val = str(body.get("msg", "")).upper() if isinstance(body, dict) else ""
                        result_data = body.get("result") if isinstance(body, dict) else None

                        if status_val in (200, "200") or msg_val == "OK":
                            filecode = None
                            res_title = filename
                            slug = None

                            if isinstance(result_data, list) and result_data:
                                first_item = result_data[0]
                                if isinstance(first_item, dict):
                                    filecode = first_item.get("filecode") or first_item.get("id")
                                    res_title = first_item.get("title") or res_title
                                    slug = first_item.get("slug")
                            elif isinstance(result_data, dict):
                                filecode = result_data.get("filecode") or result_data.get("id")
                                res_title = result_data.get("title") or res_title
                                slug = result_data.get("slug")

                            LOGS.info(
                                f"[turbo] DIRECT/TURBO SUCCESS | filecode={filecode} | "
                                f"title={res_title}"
                            )
                            return TurboUploadResult(
                                success=True,
                                state="SUCCESS",
                                http_status=resp.status,
                                video_id=str(filecode) if filecode else None,
                                filecode=str(filecode) if filecode else None,
                                slug=str(slug) if slug else None,
                                title=str(res_title),
                                folder_id=str(target_folder) if target_folder else None,
                                raw_response=body,
                            )
                        else:
                            err_msg = body.get("msg", str(body)) if isinstance(body, dict) else str(body)
                            LOGS.error(f"[turbo] TurboViPlay rejected file: {err_msg}")
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"TurboViPlay rejected upload: {err_msg}",
                                retryable=False,
                                raw_response=body if isinstance(body, dict) else None,
                            )

        except asyncio.CancelledError:
            LOGS.info(f"[turbo] Direct upload cancelled for {filepath}")
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_exc = exc
            LOGS.warning(f"[turbo] Network error during direct upload (attempt {attempt}/{_MAX_RETRIES}): {exc}")

        if attempt < _MAX_RETRIES:
            await asyncio.sleep(min(2 ** attempt * 2, 10))

    LOGS.error(f"[turbo] DIRECT/TURBO FAILED after {_MAX_RETRIES} attempts | last_error={last_exc}")
    return TurboUploadResult(
        success=False,
        state="FAILED",
        error=f"Failed after {_MAX_RETRIES} attempts. Last: {last_exc}",
        retryable=True,
    )
