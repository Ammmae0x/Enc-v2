"""Disconnected wzgram 3.1.7 comparison. Exercise save_file/get_file with fixture RPCs."""

import asyncio
import hashlib
import os
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from pyrogram import Client, raw
from pyrogram.file_id import FileType

PART = 512 * 1024
SIZE = 32 * 1024 * 1024 + 17
MOVIE = Path(__file__).with_name("fixtures").joinpath("test.mp4").read_bytes()


def block(offset):
    data = bytes([(offset // PART) % 256]) * min(SIZE - offset, PART)
    if offset == 0:
        prefix = MOVIE + (SIZE - len(MOVIE)).to_bytes(4, "big") + b"free"
        return prefix + data[len(prefix) :]
    return data


def mem():
    return {
        k: int(v.split()[0])
        for k, v in (
            line.split(":", 1)
            for line in Path("/proc/self/status").read_text().splitlines()
        )
        if k in ("VmRSS", "VmHWM")
    }


def report(phase, start):
    elapsed = time.monotonic() - start
    print(
        f"phase={phase} bytes={SIZE} seconds={elapsed:.4f} MiB_s={SIZE / 2**20 / elapsed:.3f}",
        mem(),
    )


async def run():
    os.environ.update(WZGRAM_UPLOAD_POOL_BOT="2", WZGRAM_UPLOAD_RATE_BOT="16")
    client = Client("fixture", api_id=1, api_hash="fixture", in_memory=True)
    client.me = SimpleNamespace(is_bot=True)
    sent = set()

    async def invoke(rpc, **kwargs):
        await asyncio.sleep(0.01)
        if isinstance(rpc, raw.functions.upload.SaveBigFilePart):
            assert rpc.file_part not in sent and rpc.bytes == block(
                rpc.file_part * PART
            )
            sent.add(rpc.file_part)
            return True
        assert isinstance(rpc, raw.functions.upload.GetFile)
        data = b"".join(
            block(i) for i in range(rpc.offset, min(SIZE, rpc.offset + rpc.limit), PART)
        )
        return raw.types.upload.File(
            type=raw.types.storage.FileUnknown(), mtime=1, bytes=data
        )

    async def dc():
        return 4

    async def session(*args, **kwargs):
        return SimpleNamespace(invoke=invoke)

    @asynccontextmanager
    async def pool(dc, n):
        yield asyncio.sleep(0, result=[await session() for _ in range(n)])

    client.storage.dc_id = dc
    client._media_pool = pool
    client.get_session = session
    await asyncio.sleep(3)
    print("mode=disconnected", mem())
    expected = hashlib.sha256()
    with tempfile.NamedTemporaryFile(suffix=".mp4") as file:
        for offset in range(0, SIZE, PART):
            data = block(offset)
            expected.update(data)
            file.write(data)
        file.flush()
        start = time.monotonic()
        assert await client.save_file(file.name)
        assert len(sent) == 65
        report("upload", start)
    file_id = SimpleNamespace(
        file_type=FileType.DOCUMENT,
        dc_id=4,
        media_id=99,
        access_hash=10,
        file_reference=b"fixture",
        thumbnail_size="",
    )
    received = hashlib.sha256()
    start = time.monotonic()
    async for chunk in client.get_file(file_id, SIZE):
        received.update(chunk)
    assert received.digest() == expected.digest()
    report("download", start)
    print("sha256_match=true")


if __name__ == "__main__":
    asyncio.run(run())
