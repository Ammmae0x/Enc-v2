#!/usr/bin/env python3
"""Isolated x265 720p long-video (120s natural Tears of Steel) 1 GB / 2 vCPU cgroup v2 endurance run."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_ONLY")
os.environ.setdefault("APP_ID", "123456")
os.environ.setdefault("API_HASH", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("OWNER", "123456789")
os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_MONGO_URI", "mongodb://encv2-mongo-test:27017"))
os.environ.setdefault("WEB_DASHBOARD_ENABLED", "true")

sys.path.insert(0, "/bot")

import aiohttp
from aiohttp import web
from pymongo import MongoClient

from endurance_runner import MIB, FFMPEG, proc_rss_bytes, read_cgroup_snapshot, summarize_samples


async def main():
    import bot
    import bot.startup.before as before
    from bot.config import _bot
    from bot.utils import db_utils, local_db_utils, telemetry
    from bot.utils.encode_ram_governor import EncodeRamGovernor, RuntimeHooks
    from bot.utils.sample_utils import get_media_tool_semaphore
    from bot.web import server

    mongo_uri = os.environ["DATABASE_URL"]
    db_name = f"encv2_end_x265_{int(time.time())}"
    mclient = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
    db = mclient[db_name]

    local_dir = Path("/bot/temp/end_x265_state")
    local_dir.mkdir(parents=True, exist_ok=True)
    local_db_utils.local_qdb = str(local_dir / "q.pkl")
    local_db_utils.local_qdb2 = str(local_dir / "b.pkl")
    local_db_utils.local_qmdb = str(local_dir / "m.pkl")
    local_db_utils.local_udb = str(local_dir / "u.pkl")
    local_db_utils.local_rdb = str(local_dir / "r.pkl")
    local_db_utils.local_hdb = str(local_dir / "h.pkl")
    local_db_utils.local_cdb = str(local_dir / "c.pkl")
    local_db_utils.local_tdb = str(local_dir / "t.pkl")
    local_db_utils.init_local_db(local_dir / "bot_state.sqlite3")

    db_utils.database = mongo_uri
    db_utils._filter = {"_id": 777002}
    db_utils.queuedb, db_utils.filterdb, db_utils.rssdb, db_utils.userdb, db_utils.ffmpegdb = (
        db["queuedb"], db["filterdb"], db["rssdb"], db["userdb"], db["ffmpegdb"]
    )
    before.queuedb, before.filterdb, before.rssdb, before.userdb, before.ffmpegdb = (
        db["queuedb"], db["filterdb"], db["rssdb"], db["userdb"], db["ffmpegdb"]
    )
    bot.bot_id = 777002

    for i in range(1000):
        qid = (900 + i // 200, i)
        _bot.queue[qid] = [f"Natural_Ep_{i:04d}.mkv", (i, None), (0, 0, ("yt-dlp", 720), 0, (True, f"https://example.invalid/ep/{i}"))]
        _bot.queue_meta[qid] = {"priority": i % 4, "file_unique_id": f"uid-x-{i}"}
    await db_utils.save2db_queue_and_batches()

    bearer_tok = "encv2-endurance-bearer-local-only"
    app = server.create_app(token=bearer_tok)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 18081)
    await site.start()
    headers = {"Authorization": f"Bearer {bearer_tok}"}

    stop_bg = False
    http_ok = 0
    http_err = 0
    sse_events = 0
    prefetch_bytes = 0
    prefetch_path = Path("/bot/downloads/prefetch_x265.bin")

    async def _poll():
        nonlocal http_ok, http_err
        async with aiohttp.ClientSession(headers=headers) as sess:
            while not stop_bg:
                for path in ("/healthz", "/readyz", "/api/overview", "/api/queue?page=1&page_size=50"):
                    try:
                        async with sess.get(f"http://127.0.0.1:18081{path}", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                            await resp.read()
                            if resp.status == 200:
                                http_ok += 1
                            else:
                                http_err += 1
                    except Exception:
                        http_err += 1
                await asyncio.sleep(1.5)

    async def _sse():
        nonlocal sse_events
        async with aiohttp.ClientSession(headers=headers) as sess:
            while not stop_bg:
                try:
                    async with sess.get("http://127.0.0.1:18081/api/stream", timeout=aiohttp.ClientTimeout(total=30)) as resp:
                        async for line in resp.content:
                            if line.startswith(b"event:") or line.startswith(b"data:"):
                                sse_events += 1
                            if stop_bg:
                                break
                except Exception:
                    await asyncio.sleep(1.0)

    async def _prefetch():
        nonlocal prefetch_bytes
        chunk = b"\xcd" * (512 * 1024)
        while not stop_bg:
            def _w():
                with prefetch_path.open("wb") as fh:
                    for _ in range(16):
                        fh.write(chunk)
                return 16 * len(chunk)
            prefetch_bytes += await asyncio.to_thread(_w)
            await asyncio.sleep(2.0)

    bg = [asyncio.create_task(_poll()), asyncio.create_task(_sse()), asyncio.create_task(_sse()), asyncio.create_task(_prefetch())]

    @asynccontextmanager
    async def _noop_hold():
        yield

    samples = []
    lags = []
    ff_peaks = []
    done = False

    async def _sampler():
        while not done:
            samples.append(read_cgroup_snapshot())
            await asyncio.sleep(0.25)

    async def _lag():
        loop = asyncio.get_running_loop()
        while not done:
            t0 = loop.time()
            await asyncio.sleep(0.02)
            lags.append((loop.time() - t0 - 0.02) * 1000.0)

    ts = asyncio.create_task(_sampler())
    tl = asyncio.create_task(_lag())
    src = "/media/tos_120s.webm"
    out = "/bot/encode/x265_120s.mp4"
    Path(out).unlink(missing_ok=True)
    try:
        argv = [
            FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
            "-threads", "2", "-protocol_whitelist", "file", "-noautorotate", "-i", src,
            "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
            "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4",
            "-filter_threads", "2", "-g", "96",
            "-c:v", "libx265", "-preset", "fast", "-crf", "26",
            "-x265-params", "pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0",
            "-threads", "2", "-f", "mp4", out,
        ]
        async with get_media_tool_semaphore():
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            gov = EncodeRamGovernor(proc.pid, RuntimeHooks({}, _noop_hold, lambda *a: None, src, out))
            gt = asyncio.create_task(gov.run())
            t0 = time.monotonic()
            try:
                while proc.returncode is None:
                    rss = proc_rss_bytes(proc.pid)
                    if rss > 0:
                        ff_peaks.append(rss)
                    await asyncio.sleep(0.25)
                stderr_b = await proc.stderr.read()
                elapsed = time.monotonic() - t0
            finally:
                gt.cancel()
                await asyncio.gather(gt, return_exceptions=True)
        out_bytes = Path(out).stat().st_size if Path(out).exists() else 0
        Path(out).unlink(missing_ok=True)
    finally:
        done = True
        stop_bg = True
        await asyncio.gather(ts, tl, *bg, return_exceptions=True)
        await runner.cleanup()
        prefetch_path.unlink(missing_ok=True)
        mclient.drop_database(db_name)
        mclient.close()
        local_db_utils.close_local_db()

    summary = summarize_samples(samples, lags)
    summary["ffmpeg_peak_rss_b"] = max(ff_peaks) if ff_peaks else 0
    summary["detail"] = {
        "rc": proc.returncode,
        "elapsed_s": round(elapsed, 2),
        "frames": 2880,
        "fps_encoded": round(2880 / max(elapsed, 1e-6), 2),
        "realtime_x": round(120.0 / max(elapsed, 1e-6), 3),
        "out_bytes": out_bytes,
        "http_ok": http_ok,
        "http_err": http_err,
        "sse_events": sse_events,
        "prefetch_bytes_written": prefetch_bytes,
        "stderr_tail": stderr_b.decode("utf-8", errors="replace")[-300:],
    }
    Path("/results/endurance_x265_120s.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
