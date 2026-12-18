"""Streaming downloads with a bounded body and atomic publication."""

import asyncio
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import aiofiles
import aiohttp

from bot import LOGS

from .http_pool import get_http_session


async def download_atomic(url, target, *, limit=32 * 1024 * 1024, replace=True):
    path = Path(target)
    tmp = None
    try:
        if urlsplit(url).scheme not in {"http", "https"}:
            return False
        if not replace and path.exists() and path.stat().st_size:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        session = await get_http_session()
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=20, connect=5)
        ) as response:
            response.raise_for_status()
            if response.status != 200 or (response.content_length or 0) > limit:
                return False
            with tempfile.NamedTemporaryFile(
                dir=path.parent, delete=False, suffix=".tmp"
            ) as f:
                tmp = Path(f.name)
            size = 0
            async with aiofiles.open(tmp, "wb") as dest:
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > limit:
                        return False
                    await dest.write(chunk)
        if not size:
            return False
        if not replace and path.exists() and path.stat().st_size:
            return False
        os.replace(tmp, path)
        return True
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError) as error:
        LOGS.warning("Download of %s failed (%s)", path.name, type(error).__name__)
        return False
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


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
        if (
            not name
            or name.startswith((".", "bot_state.sqlite3"))
            or name in ("..", thumb)
        ):
            continue
        await download_atomic(url, name, replace=False)
