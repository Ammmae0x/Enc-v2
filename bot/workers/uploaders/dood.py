"""
DoodStream Remote Uploader & Status Monitor.

Dispatches remote upload requests via aiohttp to DoodStream:
  GET https://doodapi.co/api/upload/url?key={key}&url={url}&fld_id={folder}&new_title={title}

And monitors upload progress until terminal completion:
  GET https://doodapi.co/api/urlupload/status?key={key}&file_code={filecode}
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import aiohttp

from bot import LOGS
from bot.config import conf

DOOD_API_BASE = "https://doodapi.co"
_MAX_RETRIES = 3
_CONNECT_TIMEOUT_S = 30
_REQUEST_TIMEOUT_S = 60


@dataclass
class DoodUploadResult:
    success: bool = False
    state: str = "PENDING"  # "REMOTE_ACCEPTED", "DOWNLOADING", "SUCCESS", "FAILED", "TIMEOUT"
    filecode: Optional[str] = None
    download_url: Optional[str] = None
    title: Optional[str] = None
    folder_id: Optional[str] = None
    bytes_loaded: Optional[int] = None
    total_size: Optional[int] = None
    raw_response: Optional[dict] = field(default=None, repr=False)
    error: Optional[str] = None
    retryable: bool = False
    http_status: Optional[int] = None

    @property
    def is_terminal(self) -> bool:
        return self.state in ("SUCCESS", "FAILED", "TIMEOUT")

    @property
    def is_accepted(self) -> bool:
        return self.state in ("REMOTE_ACCEPTED", "DOWNLOADING", "SUCCESS")


def _sanitize_url_for_logging(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        path_parts = parsed.path.strip("/").split("/")
        if len(path_parts) >= 2 and path_parts[0] == "media":
            token = path_parts[1]
            masked_token = token[:6] + "..." if len(token) > 6 else "..."
            safe_path = f"/media/{masked_token}/" + "/".join(path_parts[2:])
            return f"{parsed.scheme}://{parsed.netloc}{safe_path}"
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    except Exception:
        return "<media-url>"


async def upload_to_dood_remote(
    media_url: str,
    title: Optional[str] = None,
    folder_id: Optional[str] = None,
    api_base: Optional[str] = None,
) -> DoodUploadResult:
    """
    Submit a media URL to DoodStream's Remote Upload API.

    Args:
        media_url: The temporary signed public media URL.
        title: Optional title for the video.
        folder_id: Optional destination folder ID.
        api_base: Override API base URL.

    Returns:
        DoodUploadResult with REMOTE_ACCEPTED (and filecode) or FAILED.
    """
    if not conf.DOOD_API_KEY:
        return DoodUploadResult(
            success=False,
            state="FAILED",
            error="DOOD_API_KEY is not configured",
            retryable=False,
        )

    if not media_url:
        return DoodUploadResult(
            success=False,
            state="FAILED",
            error="media_url is required for remote upload",
            retryable=False,
        )

    base = api_base or DOOD_API_BASE
    endpoint = f"{base.rstrip('/')}/api/upload/url"
    target_fld = folder_id or conf.DOOD_FOLDER_ID

    params = {
        "key": conf.DOOD_API_KEY,
        "url": media_url,
    }
    if target_fld:
        params["fld_id"] = str(target_fld)
    if title:
        params["new_title"] = str(title)

    safe_url_log = _sanitize_url_for_logging(media_url)
    LOGS.info(f"[dood] Submitting remote upload request | url={safe_url_log} | title={title}")

    last_exc = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            timeout = aiohttp.ClientTimeout(
                total=_REQUEST_TIMEOUT_S,
                connect=_CONNECT_TIMEOUT_S,
            )
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(endpoint, params=params) as resp:
                    try:
                        body = await resp.json(content_type=None)
                    except Exception:
                        body_text = await resp.text()
                        return DoodUploadResult(
                            success=False,
                            state="FAILED",
                            http_status=resp.status,
                            error=f"Non-JSON response (HTTP {resp.status}): {body_text[:300]}",
                            retryable=resp.status >= 500,
                        )

                    if resp.status >= 400:
                        msg = body.get("msg", "") if isinstance(body, dict) else str(body)
                        retryable = resp.status >= 500
                        LOGS.warning(
                            f"[dood] Remote upload rejected (HTTP {resp.status}) | "
                            f"msg={msg} | attempt={attempt}/{_MAX_RETRIES}"
                        )
                        if not retryable:
                            return DoodUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"HTTP {resp.status}: {msg}",
                                retryable=False,
                                raw_response=body if isinstance(body, dict) else None,
                            )
                        last_exc = RuntimeError(f"HTTP {resp.status}: {msg}")
                    else:
                        # 200 OK
                        status_code = body.get("status") if isinstance(body, dict) else None
                        msg_val = str(body.get("msg", "")).upper() if isinstance(body, dict) else ""
                        result_dict = body.get("result", {}) if isinstance(body, dict) else {}

                        if status_code in (200, "200") or msg_val == "OK":
                            filecode = None
                            dl_url = None
                            if isinstance(result_dict, dict):
                                filecode = result_dict.get("filecode") or result_dict.get("file_code")
                                dl_url = result_dict.get("download_url")

                            LOGS.info(
                                f"[dood] REMOTE/DOOD ACCEPTED | filecode={filecode} | title={title}"
                            )
                            return DoodUploadResult(
                                success=True,
                                state="REMOTE_ACCEPTED",
                                http_status=resp.status,
                                filecode=str(filecode) if filecode else None,
                                download_url=str(dl_url) if dl_url else None,
                                title=title,
                                folder_id=str(target_fld) if target_fld else None,
                                raw_response=body,
                            )
                        else:
                            err_msg = body.get("msg", str(body)) if isinstance(body, dict) else str(body)
                            LOGS.error(f"[dood] Remote upload rejected by DoodStream: {err_msg}")
                            return DoodUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"DoodStream rejected URL: {err_msg}",
                                retryable=False,
                                raw_response=body if isinstance(body, dict) else None,
                            )

        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_exc = exc
            LOGS.warning(f"[dood] Network error during request (attempt {attempt}/{_MAX_RETRIES}): {exc}")

        if attempt < _MAX_RETRIES:
            await asyncio.sleep(min(2 ** attempt * 2, 15))

    LOGS.error(f"[dood] REMOTE/DOOD FAILED after {_MAX_RETRIES} attempts | last_error={last_exc}")
    return DoodUploadResult(
        success=False,
        state="FAILED",
        error=f"Failed after {_MAX_RETRIES} attempts. Last: {last_exc}",
        retryable=True,
    )


async def check_dood_status(
    filecode: str,
    api_base: Optional[str] = None,
) -> DoodUploadResult:
    """
    Check the current status of a remote upload in DoodStream.

    Endpoint: GET https://doodapi.co/api/urlupload/status?key={key}&file_code={filecode}
    """
    if not conf.DOOD_API_KEY or not filecode:
        return DoodUploadResult(
            success=False,
            state="FAILED",
            error="Missing DOOD_API_KEY or filecode",
        )

    base = api_base or DOOD_API_BASE
    endpoint = f"{base.rstrip('/')}/api/urlupload/status"
    params = {
        "key": conf.DOOD_API_KEY,
        "file_code": filecode,
    }

    try:
        timeout = aiohttp.ClientTimeout(total=20, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(endpoint, params=params) as resp:
                if resp.status != 200:
                    return DoodUploadResult(
                        success=False,
                        state="DOWNLOADING",  # Treat temporary HTTP non-200 on status as transient
                        http_status=resp.status,
                        filecode=filecode,
                        error=f"Status check HTTP {resp.status}",
                    )

                data = await resp.json(content_type=None)
                result = data.get("result", {}) if isinstance(data, dict) else {}

                # If result is a list (e.g. multi-status query), pick matching or first item
                if isinstance(result, list) and result:
                    result = result[0]

                if not isinstance(result, dict):
                    return DoodUploadResult(
                        success=True,
                        state="DOWNLOADING",
                        filecode=filecode,
                        raw_response=data,
                    )

                status_str = str(result.get("status", "")).lower()
                bytes_loaded = result.get("bytes_loaded") or result.get("bytes_downloaded")
                total_size = result.get("total_size") or result.get("bytes_total")

                # Parse terminal / intermediate states
                if status_str in ("complete", "completed", "success", "100%") or (
                    bytes_loaded and total_size and int(bytes_loaded) == int(total_size) and int(total_size) > 0
                ):
                    return DoodUploadResult(
                        success=True,
                        state="SUCCESS",
                        filecode=filecode,
                        bytes_loaded=int(bytes_loaded) if bytes_loaded else None,
                        total_size=int(total_size) if total_size else None,
                        raw_response=data,
                    )
                elif status_str in ("error", "failed", "cancelled", "corrupted"):
                    return DoodUploadResult(
                        success=False,
                        state="FAILED",
                        filecode=filecode,
                        error=f"DoodStream reported failure: {status_str}",
                        raw_response=data,
                    )
                else:
                    # working / pending / downloading
                    return DoodUploadResult(
                        success=True,
                        state="DOWNLOADING",
                        filecode=filecode,
                        bytes_loaded=int(bytes_loaded) if bytes_loaded else None,
                        total_size=int(total_size) if total_size else None,
                        raw_response=data,
                    )

    except Exception as exc:
        return DoodUploadResult(
            success=True,
            state="DOWNLOADING",  # Transient network error during polling
            filecode=filecode,
            error=str(exc),
        )


async def monitor_dood_upload(
    filecode: str,
    poll_interval: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
    api_base: Optional[str] = None,
) -> DoodUploadResult:
    """
    Poll DoodStream status endpoint until terminal state or timeout.
    """
    interval = poll_interval or conf.DOOD_POLL_INTERVAL_SECONDS or 20
    max_time = timeout_seconds or conf.DOOD_POLL_TIMEOUT_SECONDS or 1800

    start_time = time.time()
    last_result = DoodUploadResult(
        success=True,
        state="REMOTE_ACCEPTED",
        filecode=filecode,
    )

    LOGS.info(f"[dood] Starting background status monitor for filecode={filecode} | timeout={max_time}s")

    while (time.time() - start_time) < max_time:
        await asyncio.sleep(interval)
        status_result = await check_dood_status(filecode, api_base=api_base)
        last_result = status_result

        if status_result.is_terminal:
            if status_result.state == "SUCCESS":
                LOGS.info(f"[dood] REMOTE/DOOD COMPLETED | filecode={filecode}")
            else:
                LOGS.error(f"[dood] REMOTE/DOOD FAILED | filecode={filecode} | error={status_result.error}")
            return status_result

    # Bounded timeout reached
    LOGS.warning(f"[dood] REMOTE/DOOD POLLING TIMED OUT after {max_time}s for filecode={filecode}")
    return DoodUploadResult(
        success=False,
        state="TIMEOUT",
        filecode=filecode,
        error=f"Monitoring timed out after {max_time}s",
    )
