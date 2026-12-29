"""Run only with the disposable m2 loopback replica. No external HTTP."""

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
import multiprocessing
import argparse
from contextlib import contextmanager
import gzip
import http.client
import json
import math
import os
import secrets
import select
import signal
import subprocess
import time
from threading import Barrier

root = Path(__file__).resolve().parent
exe = root.parent / "milestone2/target/release/daemon"
result = {"starts_ms": [], "idle_kib": [], "cases": {}}


def p95(data):
    return sorted(data)[math.ceil(0.95 * len(data)) - 1]


@contextmanager
def instance():
    key = secrets.token_hex(32)
    start = time.perf_counter_ns()
    p = subprocess.Popen(
        [exe, "--offline", "2500"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={},
        text=True,
        start_new_session=True,
    )
    try:

        def command(s):
            print(s, file=p.stdin, flush=True)
            assert select.select([p.stdout], [], [], 15)[0]
            return json.loads(p.stdout.readline())

        def mem():
            return {
                line.split(":")[0]: int(line.split()[1])
                for line in Path(f"/proc/{p.pid}/status").read_text().splitlines()
                if line.startswith(("VmRSS:", "VmHWM:"))
            }

        info = command(key)
        result["starts_ms"].append((time.perf_counter_ns() - start) / 1e6)
        result["idle_kib"].append(mem()["VmRSS"])
        yield (
            info["origin"].removeprefix("http://"),
            {"Authorization": "Bearer " + key},
            mem,
            command,
        )
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        assert p.returncode == 0 and p.stdout.read().strip() == "drained"


parser = argparse.ArgumentParser()
parser.add_argument("--processes", action="store_true")
parser.add_argument("--out", type=Path)
options = parser.parse_args()
independent = options.processes
ctx = multiprocessing.get_context("fork")
for _ in range(29):
    with instance():
        pass
print("ready p95", p95(result["starts_ms"]), flush=True)
with instance() as (address, headers, rss, send):

    def client(batch, path, conditional, encoding):
        conn = http.client.HTTPConnection(address, timeout=15)

        def read(url):
            start = time.perf_counter_ns()
            conn.request("GET", url, headers={**headers, "Accept-Encoding": encoding})
            r = conn.getresponse()
            b = r.read()
            elapsed = (time.perf_counter_ns() - start) / 1e6
            assert r.status == 200, r.status
            return b, elapsed

        payload = read(path)[0]
        token = json.loads(gzip.decompress(payload) if encoding == "gzip" else payload)[
            "snapshot_token"
        ]
        url = path + ("&since=" + token if conditional else "")
        if conditional:
            assert json.loads(read(url)[0])["unchanged"]
        barrier.wait(timeout=20)
        times = []
        for _ in range(batch):
            b, t = read(url)
            if conditional:
                assert json.loads(b)["unchanged"]
            else:
                assert b == payload
            times.append(t)
        conn.close()
        return times

    for workers in (1, 8):
        barrier = ctx.Barrier(workers) if independent else Barrier(workers)
        with (
            ProcessPoolExecutor(workers, mp_context=ctx)
            if independent
            else ThreadPoolExecutor(workers)
        ) as pool:
            for size in (0, 50):
                for encoding in ("gzip", "identity"):
                    for conditional in (False, True):
                        path = "/api/queue?" + (
                            f"page=1&page_size={size}" if size else ""
                        )
                        futures = [
                            pool.submit(
                                client,
                                1000 // workers,
                                path,
                                conditional,
                                encoding,
                            )
                            for _ in range(workers)
                        ]
                        times = [v for f in futures for v in f.result()]
                        k = f"{encoding}/{workers}/{size}/" + (
                            "conditional" if conditional else "content"
                        )
                        result["cases"][k] = dict(
                            ms=times, p95=p95(times), memory_kib=rss()
                        )
                        print(k, p95(times), rss(), flush=True)
result["ready_p95_ms"] = p95(result["starts_ms"])
target = options.out or root / ("processes.json" if independent else "bench.json")
target.write_text(json.dumps(result, indent=1) + "\n")
