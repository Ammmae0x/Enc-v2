"""Offline on the m2 disposable loopback set only. One fresh namespace per run."""

from pathlib import Path
import argparse
import json
import os
import secrets
import signal
import subprocess
import time
import http.client
import resource
import select

root = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("--seconds", type=int, default=10)
parser.add_argument("--count", type=int, default=2500)
parser.add_argument("--profile", choices=["debug", "release"], default="release")
parser.add_argument("--out", type=Path, default=root / "raw.json")
parser.add_argument(
    "--sample-log", type=Path, help="Write samples incrementally as NDJSON"
)
a = parser.parse_args()
if a.seconds <= 0:
    parser.error("--seconds must be positive")
if a.seconds > 3600 and a.sample_log is None:
    parser.error("--sample-log is required for runs longer than one hour")
sample_file = a.sample_log.open("x", buffering=1) if a.sample_log else None
exe = root.parent / "milestone2" / "target" / a.profile / "daemon"
key = secrets.token_hex(32)


def no_core():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


t0 = time.monotonic()
proc = subprocess.Popen(
    [exe, "--offline", str(a.count)],
    env={},
    start_new_session=True,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    text=True,
    preexec_fn=no_core,
)


def send(command):
    print(command, file=proc.stdin, flush=True)
    assert select.select([proc.stdout], [], [], 60)[0], "no reply"
    return json.loads(proc.stdout.readline())


def rss():
    return {
        line.split(":")[0]: int(line.split()[1])
        for line in Path(f"/proc/{proc.pid}/status").read_text().splitlines()
        if line.startswith(("VmRSS:", "VmHWM:"))
    }


result = {"jobs": a.count, "profile": a.profile}
try:
    hello = send(key)
    result["ready_ms"] = (time.monotonic() - t0) * 1000
    result["idle_kib"] = rss()
    conn = http.client.HTTPConnection(
        hello["origin"].removeprefix("http://"), timeout=10
    )

    def get(path):
        start = time.monotonic()
        conn.request("GET", path, headers={"Authorization": "Bearer " + key})
        r = conn.getresponse()
        data = r.read()
        assert r.status == 200, (path, r.status)
        return json.loads(data), (time.monotonic() - start) * 1000

    assert send("/status_m1")["generation"] == 1
    assert send("/pause_m1")["generation"] == 2
    assert send("rehydrate") == {"paused": True, "restored": 2}
    assert get("/api/overview")[0]["paused"]
    assert send("/pause_m1 off")["generation"] == 3
    assert not get("/api/overview")[0]["paused"]
    assert send("backup") == {"backup": True}
    result["restored"] = 2
    samples = []
    sample_count = 0
    last_sample = None
    begin = time.monotonic()
    while time.monotonic() - begin < a.seconds:
        i = sample_count
        if i % 100 == 99:
            assert "generation" in send(
                "/pauseafter_m1" + (" off" if i % 200 == 199 else "")
            )
        url = "/api/queue?page=1&page_size=50" if i % 10 else "/api/queue"
        data, t = get(url)
        assert "snapshot_token" in data
        memory = rss()
        last_sample = [
            round(time.monotonic() - begin, 4),
            round(t, 4),
            memory["VmHWM"],
            memory["VmRSS"],
        ]
        if sample_file:
            print(json.dumps(last_sample), file=sample_file)
        else:
            samples.append(last_sample)
        sample_count += 1
        time.sleep(0.05)
    if not sample_file:
        result["samples_s_ms_peak_rss_kib"] = samples
    result["sample_count"] = sample_count
    if 4 <= a.count < 25000:
        assert "generation" in send("/add_m1 fixture")
        assert get("/api/overview")[0]["queue_size"] == a.count + 1
        assert "generation" in send("/move_m1 3 4")
        assert "generation" in send("/qundo_m1")
    conn.close()
finally:
    if sample_file:
        sample_file.close()
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    assert proc.returncode == 0, proc.returncode
    assert proc.stdout.read().strip() == "drained"
result["drained"] = True
a.out.write_text(json.dumps(result, indent=1) + "\n")
print(
    {k: v for k, v in result.items() if not isinstance(v, list)},
    sample_count,
    last_sample,
)
