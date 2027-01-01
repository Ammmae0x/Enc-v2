#!/usr/bin/env python3
"""Full-stack 1,000,000,000 B / 2 vCPU cgroup v2 endurance harness.

Runs inside Docker with --memory=1000000000 --memory-swap=1000000000 --cpus=2
against a real mongo:7 container OUTSIDE the bot cgroup.
Exercises real aiohttp web dashboard + SSE streams + real MongoDB + real SQLite WAL
+ real EncodeRamGovernor + real pinned FFmpeg/SVT-AV1/x265 + prefetch I/O +
serial stage admission + mid-encode cancellation/cleanup + pressure defer.
"""
from __future__ import annotations

import asyncio
import gc
import json
import os
import shutil
import signal
import sys
import tempfile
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

MIB = 1024 * 1024
RESULTS_PATH = Path("/results/endurance_results.json")
FFMPEG = "/usr/local/bin/ffmpeg"
FFPROBE = "/usr/local/bin/ffprobe"


def read_cgroup_snapshot() -> dict:
    cg = Path("/sys/fs/cgroup")
    def rint(name):
        p = cg / name
        if not p.exists():
            return None
        s = p.read_text().strip()
        return None if s == "max" else int(s)

    def rmap(name):
        p = cg / name
        out = {}
        if p.exists():
            for line in p.read_text().splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        out[parts[0]] = int(parts[1])
                    except ValueError:
                        pass
        return out

    stat = rmap("memory.stat")
    ev = rmap("memory.events")
    cpu = rmap("cpu.stat")
    return {
        "ts": round(time.monotonic(), 3),
        "mem_max": rint("memory.max"),
        "mem_current": rint("memory.current"),
        "mem_peak": rint("memory.peak"),
        "anon": stat.get("anon", 0),
        "file": stat.get("file", 0),
        "inactive_file": stat.get("inactive_file", 0),
        "active_file": stat.get("active_file", 0),
        "shmem": stat.get("shmem", 0),
        "slab_reclaimable": stat.get("slab_reclaimable", 0),
        "slab_unreclaimable": stat.get("slab_unreclaimable", 0),
        "oom": ev.get("oom", 0),
        "oom_kill": ev.get("oom_kill", 0),
        "high": ev.get("high", 0),
        "max_events": ev.get("max", 0),
        "cpu_usage_usec": cpu.get("usage_usec", 0),
        "cpu_nr_throttled": cpu.get("nr_throttled", 0),
        "cpu_throttled_usec": cpu.get("throttled_usec", 0),
        "fds": len(os.listdir("/proc/self/fd")),
    }


def proc_rss_bytes(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
            if line.startswith("Rss:"):
                return int(line.split()[1]) * 1024
    except Exception:
        pass
    return 0


def summarize_samples(samples: list[dict], lags_ms: list[float]) -> dict:
    if not samples:
        return {}
    peak_cur = max(s["mem_current"] or 0 for s in samples)
    peak_hw = max(s["mem_peak"] or 0 for s in samples)
    peak_anon = max(s["anon"] for s in samples)
    peak_file = max(s["file"] for s in samples)
    peak_shmem = max(s["shmem"] for s in samples)
    peak_fds = max(s["fds"] for s in samples)
    last = samples[-1]
    first = samples[0]
    ls = sorted(max(0.0, x) for x in lags_ms)
    p50 = ls[int(0.50 * (len(ls) - 1))] if ls else 0.0
    p95 = ls[int(0.95 * (len(ls) - 1))] if ls else 0.0
    p99 = ls[int(0.99 * (len(ls) - 1))] if ls else 0.0
    mx = ls[-1] if ls else 0.0
    dt = max(1e-6, last["ts"] - first["ts"])
    cpu_s = (last["cpu_usage_usec"] - first["cpu_usage_usec"]) / 1e6
    thr_s = (last["cpu_throttled_usec"] - first["cpu_throttled_usec"]) / 1e6
    thr_n = last["cpu_nr_throttled"] - first["cpu_nr_throttled"]
    return {
        "duration_s": round(dt, 2),
        "cgroup_peak_current_b": peak_cur,
        "cgroup_memory_peak_b": peak_hw,
        "cgroup_end_current_b": last["mem_current"],
        "peak_anon_b": peak_anon,
        "peak_file_b": peak_file,
        "peak_shmem_b": peak_shmem,
        "peak_fds": peak_fds,
        "end_fds": last["fds"],
        "oom": last["oom"],
        "oom_kill": last["oom_kill"],
        "mem_high_events": last["high"] - first["high"],
        "mem_max_events": last["max_events"] - first["max_events"],
        "cpu_s": round(cpu_s, 3),
        "cpu_avg_cores": round(cpu_s / dt, 3),
        "cpu_throttled_periods": thr_n,
        "cpu_throttled_s": round(thr_s, 3),
        "loop_lag_p50_ms": round(p50, 2),
        "loop_lag_p95_ms": round(p95, 2),
        "loop_lag_p99_ms": round(p99, 2),
        "loop_lag_max_ms": round(mx, 2),
        "samples": len(samples),
    }


async def main():
    import bot
    import bot.startup.before as before
    from bot.config import _bot
    from bot.utils import av1_probe_admission, db_utils, local_db_utils, telemetry
    from bot.utils.encode_ram_governor import EncodeRamGovernor, RuntimeHooks
    from bot.utils.encode_staging import maybe_stage_input_to_shm
    from bot.utils.sample_utils import get_media_tool_semaphore
    from bot.web import api, server
    from bot.web.auth import Auth
    from bot.workers.auto.transcode_prep import EncodeMemoryDeferred, _check_software_encode_headroom

    mongo_uri = os.environ["DATABASE_URL"]
    db_name = f"encv2_endurance_{int(time.time())}"
    mclient = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
    db = mclient[db_name]

    # Point bot persistence at disposable SQLite + Mongo
    local_dir = Path("/bot/temp/endurance_state")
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
    db_utils._filter = {"_id": 777001}
    db_utils.queuedb = db["queuedb"]
    db_utils.filterdb = db["filterdb"]
    db_utils.rssdb = db["rssdb"]
    db_utils.userdb = db["userdb"]
    db_utils.ffmpegdb = db["ffmpegdb"]
    before.queuedb, before.filterdb, before.rssdb, before.userdb, before.ffmpegdb = (
        db["queuedb"], db["filterdb"], db["rssdb"], db["userdb"], db["ffmpegdb"]
    )
    bot.bot_id = 777001

    # Seed realistic 1,000-job queue and persist to real MongoDB outside bot cgroup!
    for i in range(1000):
        qid = (900 + i // 200, i)
        _bot.queue[qid] = [f"Natural_Episode_{i:04d}.mkv", (i, None), (0, 0, ("yt-dlp", 720), 0, (True, f"https://example.invalid/ep/{i}"))]
        _bot.queue_meta[qid] = {
            "priority": i % 4,
            "file_unique_id": f"uid-end-{i}",
            "size": 150_000_000 + (i % 40) * 2_000_000,
            "media_seconds": 120 + (i % 600),
            "vcodec": "hevc" if i % 2 == 0 else "h264",
            "height": 1080,
        }
    await db_utils.save2db_queue_and_batches()

    # Boot real aiohttp dashboard server inside the 1 GB cgroup
    bearer_tok = "encv2-endurance-bearer-local-only"
    app = server.create_app(token=bearer_tok)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 18080)
    await site.start()

    headers = {"Authorization": f"Bearer {bearer_tok}"}

    # Background dashboard/SSE + prefetch I/O simulator
    stop_bg = False
    http_ok = 0
    http_err = 0
    sse_events = 0
    prefetch_paused = False
    prefetch_bytes_written = 0
    prefetch_path = Path("/bot/downloads/prefetch_sim.bin")

    async def _poll_dashboard():
        nonlocal http_ok, http_err
        async with aiohttp.ClientSession(headers=headers) as sess:
            while not stop_bg:
                for path in ("/healthz", "/readyz", "/api/overview", "/api/queue?page=1&page_size=50"):
                    try:
                        async with sess.get(f"http://127.0.0.1:18080{path}", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                            await resp.read()
                            if resp.status == 200:
                                http_ok += 1
                            else:
                                http_err += 1
                    except Exception:
                        http_err += 1
                await asyncio.sleep(1.5)

    async def _sse_client():
        nonlocal sse_events
        async with aiohttp.ClientSession(headers=headers) as sess:
            while not stop_bg:
                try:
                    async with sess.get("http://127.0.0.1:18080/api/stream", timeout=aiohttp.ClientTimeout(total=30)) as resp:
                        if resp.status != 200:
                            await asyncio.sleep(2.0)
                            continue
                        async for _line in resp.content:
                            if _line.startswith(b"event:") or _line.startswith(b"data:"):
                                sse_events += 1
                            if stop_bg:
                                break
                except Exception:
                    await asyncio.sleep(1.0)

    async def _prefetch_io():
        nonlocal prefetch_bytes_written
        chunk = b"\xab" * (512 * 1024)
        while not stop_bg:
            if not prefetch_paused:
                try:
                    def _write_cycle():
                        with prefetch_path.open("wb") as fh:
                            for _ in range(16):  # 8 MiB prefetch burst
                                fh.write(chunk)
                        return 16 * len(chunk)
                    prefetch_bytes_written += await asyncio.to_thread(_write_cycle)
                except OSError:
                    pass
            await asyncio.sleep(2.0)

    # Also test direct api.snapshot under load (in case HTTP auth blocks session)
    async def _api_snapshot_load():
        while not stop_bg:
            try:
                await api.snapshot("/api/queue", {"page": "1", "page_size": "50"})
                await api.snapshot("/api/overview", {})
            except Exception:
                pass
            await asyncio.sleep(2.0)

    bg_tasks = [
        asyncio.create_task(_poll_dashboard()),
        asyncio.create_task(_sse_client()),
        asyncio.create_task(_sse_client()),
        asyncio.create_task(_prefetch_io()),
        asyncio.create_task(_api_snapshot_load()),
    ]

    async def run_with_monitoring(name: str, coro_fn):
        samples = []
        lags = []
        ffmpeg_peaks = []
        done_flag = False

        async def _sampler():
            while not done_flag:
                s = read_cgroup_snapshot()
                samples.append(s)
                await asyncio.sleep(0.25)

        async def _lag():
            loop = asyncio.get_running_loop()
            while not done_flag:
                t0 = loop.time()
                await asyncio.sleep(0.02)
                lags.append((loop.time() - t0 - 0.02) * 1000.0)

        t_s = asyncio.create_task(_sampler())
        t_l = asyncio.create_task(_lag())
        t0 = time.monotonic()
        try:
            detail = await coro_fn(ffmpeg_peaks)
        finally:
            done_flag = True
            await asyncio.gather(t_s, t_l, return_exceptions=True)
        elapsed = time.monotonic() - t0
        summary = summarize_samples(samples, lags)
        summary["ffmpeg_peak_rss_b"] = max(ffmpeg_peaks) if ffmpeg_peaks else 0
        summary["detail"] = detail
        print(f"[SCENARIO {name}] wall={elapsed:.2f}s peak={summary.get('cgroup_peak_current_b',0)/MIB:.1f}MiB hw={summary.get('cgroup_memory_peak_b',0)/MIB:.1f}MiB anon={summary.get('peak_anon_b',0)/MIB:.1f}MiB file={summary.get('peak_file_b',0)/MIB:.1f}MiB ff_rss={summary['ffmpeg_peak_rss_b']/MIB:.1f}MiB oom={summary.get('oom')}/{summary.get('oom_kill')} lag_p95={summary.get('loop_lag_p95_ms')}ms max={summary.get('loop_lag_max_ms')}ms fds={summary.get('peak_fds')}", flush=True)
        return summary

    @asynccontextmanager
    async def _hold_prefetch():
        nonlocal prefetch_paused
        prefetch_paused = True
        try:
            yield
        finally:
            prefetch_paused = False

    async def run_ffmpeg_governed(argv: list[str], src_path: str, out_path: str, ffmpeg_peaks: list[int], cancel_after_s: float | None = None):
        decisions = {}
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        hooks = RuntimeHooks(
            decisions=decisions,
            hold=_hold_prefetch,
            sample=lambda mem, lag, pid: None,
            source=src_path,
            output=out_path,
        )
        gov = EncodeRamGovernor(proc.pid, hooks)
        gov_task = asyncio.create_task(gov.run())
        cancelled = False
        t0 = time.monotonic()
        try:
            while proc.returncode is None:
                rss = proc_rss_bytes(proc.pid)
                if rss > 0:
                    ffmpeg_peaks.append(rss)
                if cancel_after_s is not None and (time.monotonic() - t0) >= cancel_after_s:
                    cancelled = True
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                    break
                await asyncio.sleep(0.2)
            if proc.returncode is None:
                await proc.wait()
            stderr_b = await proc.stderr.read()
        finally:
            gov_task.cancel()
            await asyncio.gather(gov_task, return_exceptions=True)
        elapsed = time.monotonic() - t0
        return {
            "rc": proc.returncode,
            "cancelled": cancelled,
            "elapsed_s": round(elapsed, 2),
            "out_bytes": Path(out_path).stat().st_size if Path(out_path).exists() else 0,
            "gov_state_end": gov.state,
            "gov_pressure_events": gov.metrics.get("ram_pressure_events", 0),
            "stderr_tail": stderr_b.decode("utf-8", errors="replace")[-300:],
        }

    results = {
        "cgroup_initial": read_cgroup_snapshot(),
        "telemetry_read": telemetry.read_container_memory(require_explicit_limit=True, cache_ttl_s=0.0),
        "scenarios": {},
    }

    media_src = "/media/bbb_long_180s.mp4" if Path("/media/bbb_long_180s.mp4").exists() else "/media/tears_of_steel_1080p.webm"
    av1_src = "/media/bbb_60s.mp4" if Path("/media/bbb_60s.mp4").exists() else media_src

    try:
        # 1. Idle baseline with 1,000-job queue + dashboard/SSE + prefetch
        async def s_idle(_peaks):
            await asyncio.sleep(12.0)
            return {"queue_size": len(_bot.queue), "http_ok": http_ok, "http_err": http_err, "sse_events": sse_events}
        results["scenarios"]["idle_dashboard_sse"] = await run_with_monitoring("idle_dashboard_sse", s_idle)

        # 2. Long continuous x265 720p encode (production ref Q26/LA14) with full co-residency
        async def s_x265_long(peaks):
            out = "/bot/encode/x265_long.mp4"
            Path(out).unlink(missing_ok=True)
            argv = [
                FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
                "-threads", "2", "-protocol_whitelist", "file", "-noautorotate", "-i", media_src,
                "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
                "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4",
                "-filter_threads", "2", "-g", "96",
                "-c:v", "libx265", "-preset", "fast", "-crf", "26",
                "-x265-params", "pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0",
                "-threads", "2", "-f", "mp4", out,
            ]
            async with get_media_tool_semaphore():
                r = await run_ffmpeg_governed(argv, media_src, out, peaks)
            Path(out).unlink(missing_ok=True)
            return r
        results["scenarios"]["x265_720p_long_coresident"] = await run_with_monitoring("x265_720p_long_coresident", s_x265_long)

        # 3. SVT-AV1 P4 900p (lp=1, lookahead=8) with co-residency + serial stage admission verification
        async def s_svt_serial(peaks):
            out = "/bot/encode/svt_900p.mp4"
            Path(out).unlink(missing_ok=True)
            sem = get_media_tool_semaphore()
            argv = [
                FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-y",
                "-threads", "2", "-protocol_whitelist", "file", "-noautorotate", "-i", av1_src,
                "-map", "0:V:0", "-an", "-sn", "-dn", "-pix_fmt", "yuv420p10le",
                "-vf", "scale=1600:900:flags=lanczos", "-filter_threads", "1", "-g", "120",
                "-c:v", "libsvtav1", "-preset", "4",
                "-svtav1-params", "crf=40:lp=1:lookahead=8:hierarchical-levels=4:tune=1:qp-scale-compress-strength=3:luminance-qp-bias=10",
                "-threads", "2", "-f", "mp4", out,
            ]
            second_waited = False
            async def _first():
                async with sem:
                    return await run_ffmpeg_governed(argv, av1_src, out, peaks)
            async def _second():
                nonlocal second_waited
                await asyncio.sleep(3.0)
                if sem.locked():
                    second_waited = True
                # Also verify av1 optional probe headroom gate during active SVT encode!
                try:
                    mem_now = telemetry.read_container_memory(require_explicit_limit=True, cache_ttl_s=0.0)
                    await av1_probe_admission.require_fresh_av1_probe_headroom(768 * MIB)
                    probe_deferred = False
                except Exception as exc:
                    mem_now = telemetry.read_container_memory(require_explicit_limit=True, cache_ttl_s=0.0)
                    probe_deferred = f"{type(exc).__name__}: {exc}"
                return {"second_waited_on_semaphore": second_waited, "probe_gate_during_svt": probe_deferred, "avail_mb_during_svt": round((mem_now.get("available_bytes") or 0) / MIB, 1)}
            r1, r2 = await asyncio.gather(_first(), _second())
            Path(out).unlink(missing_ok=True)
            return {"encode": r1, "serial_admission": r2}
        results["scenarios"]["svtav1_p4_900p_serial_admission"] = await run_with_monitoring("svtav1_p4_900p_serial_admission", s_svt_serial)

        # 4. Mid-encode cancellation + shm staging cleanup + zero leaked FDs/zombies
        async def s_cancel_cleanup(peaks):
            out = "/bot/encode/cancel_test.mp4"
            Path(out).unlink(missing_ok=True)
            shm_before = sorted(p.name for p in Path("/dev/shm").iterdir()) if Path("/dev/shm").exists() else []
            staged_used = False
            async with maybe_stage_input_to_shm(av1_src, "cancel_job_1", minimum=300 * MIB) as staged:
                staged_used = (staged != av1_src)
                argv = [
                    FFMPEG, "-hide_banner", "-nostdin", "-v", "error", "-y",
                    "-threads", "2", "-protocol_whitelist", "file", "-i", staged,
                    "-map", "0:V:0", "-an", "-pix_fmt", "yuv420p10le",
                    "-vf", "scale=1600:900:flags=lanczos", "-filter_threads", "1",
                    "-c:v", "libsvtav1", "-preset", "4",
                    "-svtav1-params", "crf=40:lp=1:lookahead=8:hierarchical-levels=4:tune=1",
                    "-threads", "2", "-f", "mp4", out,
                ]
                r = await run_ffmpeg_governed(argv, staged, out, peaks, cancel_after_s=6.0)
            Path(out).unlink(missing_ok=True)
            shm_after = sorted(p.name for p in Path("/dev/shm").iterdir()) if Path("/dev/shm").exists() else []
            await asyncio.sleep(1.0)
            gc.collect()
            return {"staged_to_shm": staged_used, "shm_leaked": [x for x in shm_after if x not in shm_before], "encode": r}
        results["scenarios"]["cancel_and_cleanup"] = await run_with_monitoring("cancel_and_cleanup", s_cancel_cleanup)

        # 5. Memory pressure injection -> EncodeRamGovernor PRESSURE + safe defer (no OOM!)
        async def s_pressure(_peaks):
            mem0 = telemetry.read_container_memory(require_explicit_limit=True, cache_ttl_s=0.0)
            target_alloc = max(0, (mem0["available_bytes"] or 0) - 90 * MIB)
            bufs = []
            try:
                # Allocate in 16 MiB chunks stopping cleanly before OOM (leave ~85 MiB headroom!)
                chunk_b = 16 * MIB
                while len(bufs) * chunk_b < target_alloc:
                    m = telemetry.read_container_memory(require_explicit_limit=True, cache_ttl_s=0.0)
                    if (m["available_bytes"] or 0) < 95 * MIB:
                        break
                    bufs.append(bytearray(b"\x01") * chunk_b)
                mem_p = telemetry.read_container_memory(require_explicit_limit=True, cache_ttl_s=0.0)
                gov = EncodeRamGovernor(os.getpid(), RuntimeHooks({}, _hold_prefetch, lambda *a: None, "", ""))
                await gov.tick(mem_p)
                paused_on_pressure = prefetch_paused
                # Check x265 safe defer
                x265_deferred = False
                try:
                    await _check_software_encode_headroom(["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "out.mp4"])
                except EncodeMemoryDeferred as exc:
                    x265_deferred = str(exc)
                # Check AV1 probe safe defer
                av1_deferred = False
                try:
                    await av1_probe_admission.require_fresh_av1_probe_headroom(512 * MIB)
                except Exception as exc:
                    av1_deferred = f"{type(exc).__name__}: {exc}"
                await gov.release()
                return {
                    "allocated_mb": round(len(bufs) * chunk_b / MIB, 1),
                    "avail_mb_under_pressure": round((mem_p.get("available_bytes") or 0) / MIB, 1),
                    "gov_state": gov.state,
                    "prefetch_paused_hook_engaged": paused_on_pressure,
                    "x265_deferred": x265_deferred,
                    "av1_probe_deferred": av1_deferred,
                }
            finally:
                bufs.clear()
                gc.collect()
                telemetry.reclaim_memory(reason="endurance_test_cleanup")
                await asyncio.sleep(1.0)
        results["scenarios"]["memory_pressure_defer"] = await run_with_monitoring("memory_pressure_defer", s_pressure)

        results["http_ok"] = http_ok
        results["http_err"] = http_err
        results["sse_events"] = sse_events
        results["prefetch_bytes_written"] = prefetch_bytes_written
        results["cgroup_final"] = read_cgroup_snapshot()
    finally:
        stop_bg = True
        for t in bg_tasks:
            t.cancel()
        await asyncio.gather(*bg_tasks, return_exceptions=True)
        await runner.cleanup()
        prefetch_path.unlink(missing_ok=True)
        mclient.drop_database(db_name)
        mclient.close()
        local_db_utils.close_local_db()

    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(results, indent=2, default=str))
    print("ENDURANCE_DONE", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
