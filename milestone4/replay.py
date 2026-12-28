"""Supply synthetic HTML over worker IPC. No DNS or real HTTP."""

import json, os, sys, time, signal, subprocess
from pathlib import Path

root = Path(__file__).resolve().parent


def check(request):
    start = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-I", root / "worker.py"],
        env={"LANG": "C.UTF-8"},
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    count = 0
    try:
        proc.stdin.write(json.dumps(request).encode() + b"\n")
        proc.stdin.flush()
        while True:
            msg = json.loads(proc.stdout.readline(262146))
            if "fetch" not in msg:
                break
            count += 1
            assert count <= 6 and msg["method"] in ("GET", "HEAD")
            url = msg["fetch"]
            raw = b'<html><title>Sample</title><video src="https://example.org/sample.mp4" controls></video></html>'
            mime = "text/html"
            if url.endswith(".mp4"):
                raw = b"\x00\x00\x00\x18ftypisom" + bytes(1024)
                mime = "video/mp4"
            if msg["method"] == "HEAD":
                raw = b""
            proc.stdin.write(
                json.dumps(dict(size=len(raw), mime=mime, url=url)).encode()
                + b"\n"
                + raw
            )
            proc.stdin.flush()
        proc.wait(timeout=10)
        return dict(result=msg, count=count, seconds=time.monotonic() - start)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        proc.stdin.close()
        proc.stdout.close()


runs = [check({"check": True}), check({"url": "https://example.org/fixture"})]
(root / "worker-results.json").write_text(json.dumps(runs, indent=1) + "\n")
assert (
    runs[0]["result"]["denied"] == 2
    and len(runs[0]["result"]["adapters"]) == 18
    and runs[0]["result"]["generic_last"]
)
assert runs[1]["result"]["entries"][0]["url"] == "https://example.org/sample.mp4"
