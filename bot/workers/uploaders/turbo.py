"""
TurboViPlay Remote Uploader — dispatches remote upload requests via aiohttp.

Submits the temporary signed media URL to TurboViPlay's Remote Upload API:
  GET https://api.turboviplay.com/uploadUrl?keyApi={key}&url={url}&nameFolder={folder}&newTitle={title}

TurboViPlay does not provide a dedicated remote-upload status endpoint.
Therefore, a successful API response is marked as REMOTE_ACCEPTED.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import aiohttp

from bot import LOGS
from bot.config import conf

TURBO_API_BASE = "https://api.turboviplay.com"
_MAX_RETRIES = 3
_CONNECT_TIMEOUT_S = 30
_REQUEST_TIMEOUT_S = 60


@dataclass
class TurboUploadResult:
    success: bool = False
    state: str = "PENDING"  # "REMOTE_ACCEPTED", "FAILED"
    title: Optional[str] = None
    folder_name: Optional[str] = None
    total_slots: Optional[str] = None
    used_slots: Optional[str] = None
    raw_response: Optional[dict] = field(default=None, repr=False)
    error: Optional[str] = None
    retryable: bool = False
    http_status: Optional[int] = None

    @property
    def is_accepted(self) -> bool:
        return self.success and self.state == "REMOTE_ACCEPTED"


def _sanitize_url_for_logging(url: str) -> str:
    """Mask sensitive paths / tokens in media URLs for safe diagnostics."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        path_parts = parsed.path.strip("/").split("/")
        if len(path_parts) >= 2 and path_parts[0] == "media":
            # Mask the token part
            token = path_parts[1]
            masked_token = token[:6] + "..." if len(token) > 6 else "..."
            safe_path = f"/media/{masked_token}/" + "/".join(path_parts[2:])
            return f"{parsed.scheme}://{parsed.netloc}{safe_path}"
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    except Exception:
        return "<media-url>"


async def upload_to_turbo_remote(
    media_url: str,
    title: Optional[str] = None,
    folder_name: Optional[str] = None,
    api_base: Optional[str] = None,
) -> TurboUploadResult:
    """
    Submit a media URL to TurboViPlay's Remote Upload API.

    Args:
        media_url: The temporary signed public media URL.
        title: Optional title for the video (defaults to filename).
        folder_name: Optional folder name inside TurboViPlay.
        api_base: Override API base URL (useful for testing).

    Returns:
        TurboUploadResult with REMOTE_ACCEPTED or FAILED state.
    """
    if not conf.TURBO_API_KEY:
        return TurboUploadResult(
            success=False,
            state="FAILED",
            error="TURBO_API_KEY is not configured",
            retryable=False,
        )

    if not media_url:
        return TurboUploadResult(
            success=False,
            state="FAILED",
            error="media_url is required for remote upload",
            retryable=False,
        )

    base = api_base or TURBO_API_BASE
    endpoint = f"{base.rstrip('/')}/uploadUrl"
    target_folder = folder_name or conf.TURBO_FOLDER_NAME

    params = {
        "keyApi": conf.TURBO_API_KEY,
        "url": media_url,
    }
    if target_folder:
        params["nameFolder"] = str(target_folder)
    if title:
        params["newTitle"] = str(title)

    safe_url_log = _sanitize_url_for_logging(media_url)
    LOGS.info(f"[turbo] Submitting remote upload request | url={safe_url_log} | title={title}")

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
                        return TurboUploadResult(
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
                            f"[turbo] Remote upload rejected (HTTP {resp.status}) | "
                            f"msg={msg} | attempt={attempt}/{_MAX_RETRIES}"
                        )
                        if not retryable:
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"HTTP {resp.status}: {msg}",
                                retryable=False,
                                raw_response=body if isinstance(body, dict) else None,
                            )
                        last_exc = RuntimeError(f"HTTP {resp.status}: {msg}")
                    else:
                        # 200 OK — check response body
                        status_val = body.get("status") if isinstance(body, dict) else None
                        msg_val = str(body.get("msg", "")).upper() if isinstance(body, dict) else ""

                        if status_val == 200 or msg_val == "OK" or status_val == "200":
                            LOGS.info(
                                f"[turbo] REMOTE/TURBO ACCEPTED | "
                                f"title={title} | slots={body.get('used_slots')}/{body.get('total_slots')}"
                            )
                            return TurboUploadResult(
                                success=True,
                                state="REMOTE_ACCEPTED",
                                http_status=resp.status,
                                title=title,
                                folder_name=str(target_folder) if target_folder else None,
                                total_slots=str(body.get("total_slots", "")),
                                used_slots=str(body.get("used_slots", "")),
                                raw_response=body,
                            )
                        else:
                            err_msg = body.get("msg", str(body)) if isinstance(body, dict) else str(body)
                            LOGS.error(f"[turbo] Remote upload failed in payload: {err_msg}")
                            return TurboUploadResult(
                                success=False,
                                state="FAILED",
                                http_status=resp.status,
                                error=f"TurboViPlay rejected URL: {err_msg}",
                                retryable=False,
                                raw_response=body if isinstance(body, dict) else None,
                            )

        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_exc = exc
            LOGS.warning(f"[turbo] Network error during request (attempt {attempt}/{_MAX_RETRIES}): {exc}")

        if attempt < _MAX_RETRIES:
            await asyncio.sleep(min(2 ** attempt * 2, 15))

    LOGS.error(f"[turbo] REMOTE/TURBO FAILED after {_MAX_RETRIES} attempts | last_error={last_exc}")
    return TurboUploadResult(
        success=False,
        state="FAILED",
        error=f"Failed after {_MAX_RETRIES} attempts. Last: {last_exc}",
        retryable=True,
    )
