#!/usr/bin/env python3
"""Full-stack 1 GB / 2 vCPU cgroup v2 endurance harness for Enc-v2 (Fedora 42 / Python 3.13 / FFmpeg 8.1).

Runs INSIDE Docker with:
  --memory=1000000000 --memory-swap=1000000000 --cpus=2 --network encv2-lab-net
with MongoDB 7 running OUTSIDE the cgroup (matching Railway production).
"""
from __future__ import annotations

import asyncio
import gc
import json
import os
import pathlib
import resource
import signal
import subprocess
import sys
import tempfile
import time
import uuid

def _require_disposable_lab(mongo_uri: str) -> None:
    """Refuse real deployments and any MongoDB target other than the dedicated lab endpoints."""
    if os.environ.get("ENCV2_LAB_ONLY") != "1":
        raise RuntimeError("Set ENCV2_LAB_ONLY=1 only in a disposable isolated lab.")
    if os.environ.get("DATABASE_URL") or any(key.startswith("RAILWAY_") for key in os.environ):
        raise RuntimeError("Production database or Railway environment is not supported by this harness.")
    if mongo_uri not in {"mongodb://127.0.0.1:27019", "mongodb://encv2-mongo-test:27017"}:
        raise RuntimeError("Only the dedicated disposable lab MongoDB endpoint is permitted.")
    os.environ.update(APP_ID="123", API_HASH="end_hash", BOT_TOKEN="123:end_token", OWNER="101")

FFMPEG = "/usr/local/bin/ffmpeg"
MEDIA = pathlib.Path("/media/tears_of_steel_1080p.webm")
OUT_JSON = pathlib.Path("/out/endurance_1gb_results.json")
CGROUP = pathlib.Path("/sys/fs/cgroup")


def _read_txt(p: pathlib.Path) -> str | None:
    try:
        return p.read_text().strip()
    except OSError:
        return None


def _read_kv(p: pathlib.Path) -> dict[str, int]:
    raw = _read_txt(p)
    if not raw:
        return {}
    out = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def _cgroup_snap() -> dict:
    st = _read_kv(CGROUP / "memory.stat")
    ev = _read_kv(CGROUP / "memory.events")
    cpu = _read_kv(CGROUP / "cpu.stat")
    return {
        "ts": time.monotonic(),
        "mem_current": int(_read_txt(CGROUP / "memory.current") or 0),
        "mem_peak": int(_read_txt(CGROUP / "memory.peak") or 0),
        "mem_anon": st.get("anon", 0),
        "mem_file": st.get("file", 0),
        "mem_shmem": st.get("shmem", 0),
        "mem_slab": st.get("slab", 0),
        "oom": ev.get("oom", 0),
        "oom_kill": ev.get("oom_kill", 0),
        "high": ev.get("high", 0),
        "max_ev": ev.get("max", 0),
        "nr_throttled": cpu.get("nr_throttled", 0),
        "throttled_usec": cpu.get("throttled_usec", 0),
    }


def _proc_rss_bytes(pid: int) -> int:
    try:
        for line in pathlib.Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def _fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


def _active_ffmpeg_pids() -> list[int]:
    pids = []
    for ent in os.listdir("/proc"):
        if not ent.isdigit():
            continue
        try:
            cmd = pathlib.Path(f"/proc/{ent}/cmdline").read_bytes()
            if b"ffmpeg" in cmd:
                pids.append(int(ent))
        except OSError:
            pass
    return pids


async def _run_phase(name: str, cmd: list[str] | None, dur_s: float, *, cancel_after_s: float | None = None) -> dict:
    samples = []
    ff_rss_peak = 0
    loop_lags = []
    start_snap = _cgroup_snap()
    t0 = time.monotonic()
    proc = None
    rc = None
    if cmd is not None:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

    async def read_stderr():
        if proc and proc.stderr:
            tail = bytearray()
            while chunk := await proc.stderr.read(4096):
                tail.extend(chunk)
                if len(tail) > 2048:
                    del tail[:-2048]
            return tail.decode("utf-8", errors="replace")
        return ""

    stderr_task = asyncio.create_task(read_stderr()) if proc else None
    cancelled = False
    while True:
        ta = time.perf_counter()
        await asyncio.sleep(0.5)
        lag_ms = max(0.0, (time.perf_counter() - ta - 0.5) * 1000.0)
        loop_lags.append(lag_ms)
        snap = _cgroup_snap()
        if proc and proc.returncode is None:
            rss = _proc_rss_bytes(proc.pid)
            if rss > ff_rss_peak:
                ff_rss_peak = rss
            snap["ffmpeg_rss"] = rss
        samples.append(snap)
        elapsed = time.monotonic() - t0
        if cancel_after_s is not None and elapsed >= cancel_after_s and proc and proc.returncode is None:
            cancelled = True
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            rc = await proc.wait()
            break
        if proc is not None and proc.returncode is not None:
            rc = proc.returncode
            break
        if proc is None and elapsed >= dur_s:
            break

    err_tail = await stderr_task if stderr_task else ""
    if proc and proc.returncode is None:
        rc = await proc.wait()
    end_snap = _cgroup_snap()
    mem_cur_vals = [s["mem_current"] for s in samples] or [end_snap["mem_current"]]
    anon_vals = [s["mem_anon"] for s in samples] or [end_snap["mem_anon"]]
    file_vals = [s["mem_file"] for s in samples] or [end_snap["mem_file"]]
    lags_s = sorted(loop_lags)
    p95 = lags_s[min(len(lags_s) - 1, int(0.95 * len(lags_s)))] if lags_s else 0.0
    return {
        "phase": name,
        "wall_s": round(time.monotonic() - t0, 2),
        "rc": rc,
        "cancelled": cancelled,
        "mem_current_peak_mib": round(max(mem_cur_vals) / (1024 * 1024), 1),
        "mem_anon_peak_mib": round(max(anon_vals) / (1024 * 1024), 1),
        "mem_file_peak_mib": round(max(file_vals) / (1024 * 1024), 1),
        "cgroup_mem_peak_mib": round(end_snap["mem_peak"] / (1024 * 1024), 1),
        "ffmpeg_rss_peak_mib": round(ff_rss_peak / (1024 * 1024), 1),
        "oom_delta": end_snap["oom"] - start_snap["oom"],
        "oom_kill_delta": end_snap["oom_kill"] - start_snap["oom_kill"],
        "high_delta": end_snap["high"] - start_snap["high"],
        "max_ev_delta": end_snap["max_ev"] - start_snap["max_ev"],
        "nr_throttled_delta": end_snap["nr_throttled"] - start_snap["nr_throttled"],
        "throttled_ms_delta": round((end_snap["throttled_usec"] - start_snap["throttled_usec"]) / 1000.0, 1),
        "loop_lag_p95_ms": round(p95, 2),
        "loop_lag_max_ms": round(max(loop_lags) if loop_lags else 0.0, 2),
        "leaked_ffmpeg_pids": _active_ffmpeg_pids(),
        "fd_count": _fd_count(),
        "stderr_tail": err_tail[-300:] if rc not in (0, None) and not cancelled else "",
    }


async def main():
    mongo_uri = os.environ.get("TEST_MONGO_URI", "mongodb://encv2-mongo-test:27017")
    _require_disposable_lab(mongo_uri)
    sys.path.insert(0, "/app")
    from aiohttp import ClientSession, ClientTimeout
    from aiohttp.test_utils import TestServer
    from pymongo import MongoClient
    from bot.config import _bot
    from bot.utils import db_utils, local_db_utils
    from bot.web import server

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="encv2_endurance_"))
    db_name = f"encv2_endurance_{uuid.uuid4().hex}"
    mc = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000, directConnection=True)
    db = mc[db_name]

    # Configure real SQLite WAL + real external MongoDB 7
    local_db_utils.close_local_db()
    local_db_utils.init_local_db(tmp / "bot_state.sqlite3")
    db_utils.database = mongo_uri
    db_utils._filter = {"_id": 990555}
    db_utils.queuedb = db["queuedb"]
    db_utils.filterdb = db["filterdb"]
    db_utils.rssdb = db["rssdb"]
    db_utils.userdb = db["userdb"]
    db_utils.ffmpegdb = db["ffmpegdb"]

    _bot.queue = {}
    _bot.queue_meta = {}
    for i in range(500):
        qid = (101, f"end_{i}")
        _bot.queue[qid] = [f"Clip_{i:03d}.mkv", (101, None), ("-c:v libx265", None, ("tg", "None"), None, (True, None))]
        _bot.queue_meta[qid] = {"source": "tg", "priority": 1, "size_bytes": 300_000_000}
    await db_utils.save2db()

    # Check cgroup limits & PSI truthfully
    env_info = {
        "python": sys.version.split()[0],
        "memory_max": _read_txt(CGROUP / "memory.max"),
        "memory_swap_max": _read_txt(CGROUP / "memory.swap.max"),
        "cpu_max": _read_txt(CGROUP / "cpu.max"),
        "cgroup_psi_exists": (CGROUP / "memory.pressure").exists(),
        "proc_psi_exists": pathlib.Path("/proc/pressure/memory").exists(),
        "malloc_arena_max": os.environ.get("MALLOC_ARENA_MAX"),
        "ffmpeg_version": subprocess.check_output([FFMPEG, "-version"], text=True).splitlines()[0],
        "media_exists": MEDIA.exists(),
        "media_bytes": MEDIA.stat().st_size if MEDIA.exists() else 0,
    }

    # Start full aiohttp dashboard + SSE + poller in background inside the SAME 1 GB cgroup
    app = server.create_app("end-token")
    srv = TestServer(app)
    await srv.start_server()
    base = str(srv.make_url("")).rstrip("/")
    hdr = {"Authorization": "Bearer end-token"}
    stop = asyncio.Event()
    http_ok = 0
    http_err = 0
    sse_msgs = 0

    async def poller(session: ClientSession):
        nonlocal http_ok, http_err
        while not stop.is_set():
            try:
                async with session.get(f"{base}/api/queue?page=1&page_size=25", headers=hdr, timeout=ClientTimeout(total=5)) as r:
                    await r.read()
                    if r.status == 200:
                        http_ok += 1
                    else:
                        http_err += 1
                async with session.get(f"{base}/api/overview", headers=hdr, timeout=ClientTimeout(total=5)) as r:
                    await r.read()
                    if r.status == 200:
                        http_ok += 1
                    else:
                        http_err += 1
            except Exception:
                http_err += 1
            await asyncio.sleep(1.0)

    async def sse(session: ClientSession):
        nonlocal sse_msgs
        try:
            async with session.get(f"{base}/api/stream", headers=hdr, timeout=ClientTimeout(total=900)) as r:
                async for line in r.content:
                    if stop.is_set():
                        break
                    if line.startswith(b"data:"):
                        sse_msgs += 1
        except Exception:
            pass

    def _checkpoint(phase_entry: dict | None = None):
        if phase_entry is not None:
            phases.append(phase_entry)
        snap = _cgroup_snap()
        OUT_JSON.write_text(json.dumps({
            "env": env_info,
            "http_ok": http_ok,
            "http_err": http_err,
            "sse_msgs": sse_msgs,
            "final_cgroup_mem_peak_mib": round(snap["mem_peak"] / (1024 * 1024), 1),
            "total_oom": snap["oom"],
            "total_oom_kill": snap["oom_kill"],
            "phases": phases,
        }, indent=2))

    phases = []
    async with ClientSession() as session:
        bg = [asyncio.create_task(poller(session)), asyncio.create_task(sse(session))]

        # Phase A: Idle dashboard + SSE baseline
        _checkpoint(await _run_phase("idle_dashboard_sse", None, 6.0))

        # Phase B: Continuous production-matched x265 720p (45s of Tears of Steel)
        out_x265 = tmp / "tos_x265_720.mp4"
        cmd_x265 = [
            FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-ss", "120", "-i", str(MEDIA), "-t", "45", "-map", "0:V:0", "-an",
            "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4,format=yuv420p10le",
            "-c:v", "libx265", "-preset", "fast", "-crf", "26",
            "-x265-params", "pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0",
            "-g", "96", "-pix_fmt", "yuv420p10le", str(out_x265),
        ]
        _checkpoint(await _run_phase("x265_fast_crf26_720p_45s", cmd_x265, 300.0))
        out_x265.unlink(missing_ok=True)
        gc.collect()

        # Phase C: 3x mid-encode SIGKILL cancellation storm -> 0 leaked FFmpeg PIDs
        for i in range(3):
            out_c = tmp / f"cancel_{i}.mp4"
            cmd_c = [
                FFMPEG, "-hide_banner", "-v", "error", "-y",
                "-ss", str(60 + i * 30), "-i", str(MEDIA), "-t", "60", "-map", "0:V:0", "-an",
                "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,format=yuv420p10le",
                "-c:v", "libsvtav1", "-preset", "4", "-crf", "32",
                "-svtav1-params", "lp=1:lookahead=8:hierarchical-levels=4",
                str(out_c),
            ]
            _checkpoint(await _run_phase(f"cancel_storm_{i+1}", cmd_c, 60.0, cancel_after_s=3.0))
            out_c.unlink(missing_ok=True)

        # Phase D: Continuous SVT-AV1 v4.3.0 P4 lp=1 720p (20s of Tears of Steel)
        out_av1_720 = tmp / "tos_av1_720.mp4"
        cmd_av1_720 = [
            FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-ss", "120", "-i", str(MEDIA), "-t", "20", "-map", "0:V:0", "-an",
            "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,hqdn3d=1.2:1.2:4:4,format=yuv420p10le",
            "-c:v", "libsvtav1", "-preset", "4", "-crf", "32",
            "-svtav1-params", "lp=1:lookahead=8:hierarchical-levels=4",
            "-g", "96", "-pix_fmt", "yuv420p10le", str(out_av1_720),
        ]
        _checkpoint(await _run_phase("svtav1_p4_lp1_720p_20s", cmd_av1_720, 300.0))
        out_av1_720.unlink(missing_ok=True)
        gc.collect()

        # Phase E: SVT-AV1 v4.3.0 P4 lp=1 native 800p (12s of Tears of Steel)
        out_av1_nat = tmp / "tos_av1_nat800.mp4"
        cmd_av1_nat = [
            FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-ss", "120", "-i", str(MEDIA), "-t", "12", "-map", "0:V:0", "-an",
            "-vf", "format=yuv420p10le",
            "-c:v", "libsvtav1", "-preset", "4", "-crf", "32",
            "-svtav1-params", "lp=1:lookahead=8:hierarchical-levels=4",
            "-g", "96", "-pix_fmt", "yuv420p10le", str(out_av1_nat),
        ]
        _checkpoint(await _run_phase("svtav1_p4_lp1_native800p_12s", cmd_av1_nat, 300.0))
        out_av1_nat.unlink(missing_ok=True)
        gc.collect()

        # Phase F: SVT-AV1 v4.3.0 P4 lp=2 720p (15s — full-stack RAM comparison vs lp=1!)
        out_av1_lp2 = tmp / "tos_av1_lp2_720.mp4"
        cmd_av1_lp2 = [
            FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-ss", "120", "-i", str(MEDIA), "-t", "15", "-map", "0:V:0", "-an",
            "-vf", "scale=-2:'trunc(min(720,ih)/2)*2':flags=lanczos,format=yuv420p10le",
            "-c:v", "libsvtav1", "-preset", "4", "-crf", "32",
            "-svtav1-params", "lp=2:lookahead=8:hierarchical-levels=4",
            "-g", "96", "-pix_fmt", "yuv420p10le", str(out_av1_lp2),
        ]
        _checkpoint(await _run_phase("svtav1_p4_lp2_720p_15s", cmd_av1_lp2, 300.0))
        out_av1_lp2.unlink(missing_ok=True)

        # Phase G: Verify encode_ram_governor no-PSI behavior truthfully
        try:
            from bot.utils import encode_ram_governor, host_resources

            snap_mem = host_resources.read_memory_snapshot() if hasattr(host_resources, "read_memory_snapshot") else None
            gov_plan = encode_ram_governor.plan_launch(
                snap_mem, 2, "libsvtav1", 1920, 800, "yuv420p10le", 10,
                out_width=1728, out_height=720, out_pix_fmt="yuv420p10le", encoder_preset="4",
            )
            gov_info = {"plan_launch_result": str(gov_plan)[:200]}
        except Exception as exc:
            gov_info = {"plan_launch_error": f"{type(exc).__name__}: {exc}"}

        stop.set()
        await asyncio.gather(*bg, return_exceptions=True)

    await srv.close()
    final_snap = _cgroup_snap()
    res = {
        "env": env_info,
        "http_ok": http_ok,
        "http_err": http_err,
        "sse_msgs": sse_msgs,
        "governor_no_psi": gov_info,
        "final_cgroup_mem_peak_mib": round(final_snap["mem_peak"] / (1024 * 1024), 1),
        "total_oom": final_snap["oom"],
        "total_oom_kill": final_snap["oom_kill"],
        "phases": phases,
    }
    OUT_JSON.write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    try:
        mc.drop_database(db_name)
    except Exception:
        pass
    mc.close()
    local_db_utils.close_local_db()
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
