"""Bounded optional media intake. No credentials or media URLs on the command line."""

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from bot.config import conf
from bot.utils.media_profile import inspect_local_media
from bot.web.intake import resolve_and_validate_public_http_url


async def validate(url, height=1080):
    url = await resolve_and_validate_public_http_url(url, fail_closed_on_dns_error=True)
    if not str(height).isdigit() or not 144 <= int(height) <= 1080:
        raise ValueError("Choose a maximum height between 144 and 1080")
    if not await asyncio.to_thread(importlib.util.find_spec, "yt_dlp"):
        raise ValueError(
            "yt-dlp is not installed. Install the optional yt-dlp package to use -yt."
        )
    return url, int(height)


async def _guard(folder, reserve):
    if (await asyncio.to_thread(shutil.disk_usage, folder)).free <= reserve + (1 << 20):
        from bot.utils.webhook_utils import emit

        emit("disk_guard")
        raise RuntimeError("Insufficient disk space for yt-dlp")


async def _authorize(proc):
    while line := await proc.stdout.readline():
        await resolve_and_validate_public_http_url(
            json.loads(line), fail_closed_on_dns_error=True
        )
        proc.stdin.write(b"ok\n")
        await proc.stdin.drain()
    return await proc.wait()


async def download(url, target, height=1080, *, cancelled=lambda: False):
    url, height = await validate(url, height)
    target = Path(target).absolute()
    reserve = max(0, int(float(conf.DISK_MIN_FREE_GB or 0) * (1 << 30)))
    await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
    await _guard(target.parent, reserve)
    folder = await asyncio.to_thread(tempfile.mkdtemp, dir=target.parent, prefix=".yt-")
    proc = reader = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(Path(__file__).with_name("ytdlp_worker.py").absolute()),
            cwd=folder,
            env={"PATH": os.defpath, "HOME": folder},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        proc.stdin.write(
            (
                json.dumps({"url": url, "height": height, "reserve": reserve}) + "\n"
            ).encode()
        )
        await proc.stdin.drain()
        reader = asyncio.create_task(_authorize(proc))
        async with asyncio.timeout(3600):
            while not reader.done():
                if cancelled():
                    raise asyncio.CancelledError
                await _guard(folder, reserve)
                await asyncio.wait({reader}, timeout=0.25)
            if await reader:
                raise RuntimeError(
                    "yt-dlp failed. Check the URL, height cap and available space."
                )
        await _guard(folder, reserve)
        source = Path(folder) / "media"
        if not (await asyncio.to_thread(source.stat)).st_size:
            raise RuntimeError("Empty video from yt-dlp")
        profile = await inspect_local_media(source)
        if not 0 < profile.get("height", 0) <= height:
            raise RuntimeError("Cannot verify video within the requested height cap")
        if cancelled():
            raise asyncio.CancelledError
        await asyncio.to_thread(os.replace, source, target)
        return str(target)
    finally:
        if proc is not None:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()
            proc.stdin.close()
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)
