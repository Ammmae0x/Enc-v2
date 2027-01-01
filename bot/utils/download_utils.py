"""Streaming downloads with a bounded body and atomic publication."""

from bot.utils.file_io import file_io
import asyncio
import os
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiofiles
import aiohttp

from bot import LOGS

from .http_pool import get_http_session

_MAX_REDIRECTS = 5


async def download_atomic(url, target, *, limit=32 * 1024 * 1024, replace=True):
    from bot.web.intake import resolve_and_validate_public_http_url

    path = Path(target)
    tmp = None
    try:
        current_url = str(url)
        if urlsplit(current_url).scheme.lower() not in {"http", "https"}:
            return False
        if not replace and await file_io(path.exists) and (await file_io(path.stat)).st_size:
            return False
        await file_io(path.parent.mkdir, parents=True, exist_ok=True)
        session = await get_http_session()
        timeout = aiohttp.ClientTimeout(total=20, connect=5)
        for hop in range(_MAX_REDIRECTS + 1):
            current_url = await resolve_and_validate_public_http_url(
                current_url, fail_closed_on_dns_error=True
            )
            async with session.get(
                current_url, timeout=timeout, allow_redirects=False
            ) as response:
                if response.status in (301, 302, 303, 307, 308):
                    loc = response.headers.get("Location")
                    if not loc or hop >= _MAX_REDIRECTS:
                        return False
                    current_url = urljoin(current_url, loc)
                    continue
                response.raise_for_status()
                if response.status != 200 or (response.content_length or 0) > limit:
                    return False
                def create_temp():
                    nonlocal tmp
                    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as handle:
                        tmp = Path(handle.name)

                await file_io(create_temp)
                size = 0
                async with aiofiles.open(tmp, "wb") as dest:
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > limit:
                            return False
                        await dest.write(chunk)
                if not size:
                    return False
                if not replace and await file_io(path.exists) and (await file_io(path.stat)).st_size:
                    return False
                await file_io(os.replace, tmp, path)
                return True
        return False
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError) as error:
        LOGS.warning("Download of %s failed (%s)", path.name, type(error).__name__)
        return False
    except Exception as error:
        if type(error).__name__ == "APIError":
            LOGS.warning("Download of %s blocked (%s)", path.name, error)
            return False
        raise
    finally:
        if tmp:
            await file_io(tmp.unlink, missing_ok=True)


_UNSAFE_STARTUP_NAMES = frozenset(
    {
        "dockerfile",
        "requirements.txt",
        "railway.toml",
        "pytest.ini",
        "ruff.toml",
        "run.sh",
        "srun.sh",
        "update.py",
        "version.txt",
    }
)
_UNSAFE_STARTUP_EXTS = (".py", ".sh", ".toml", ".ini", ".yml", ".yaml", ".env", ".json", ".js", ".cjs")


async def startup_downloads():
    from bot import thumb
    from bot.config import conf

    from .local_db_utils import is_local_thumb_deleted

    if conf.THUMB and not await asyncio.to_thread(is_local_thumb_deleted):
        await download_atomic(conf.THUMB, thumb, replace=False)
    for link in (conf.DL_STUFF or "").split(","):
        url = link.strip()
        if not url:
            continue
        try:
            name = Path(urlsplit(url).path).name
        except ValueError:
            continue
        low_name = name.lower()
        if (
            not name
            or name.startswith((".", "bot_state.sqlite3"))
            or name in ("..", thumb)
            or "/" in name
            or "\\" in name
            or low_name in _UNSAFE_STARTUP_NAMES
            or low_name.endswith(_UNSAFE_STARTUP_EXTS)
        ):
            continue
        await download_atomic(url, name, replace=False)
