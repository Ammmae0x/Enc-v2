"""Exercise authenticated writes against the isolated m2 replica on loopback."""

from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import json
import os
import secrets
import signal
import subprocess

root = Path(__file__).resolve().parents[1]
key = secrets.token_hex(32)
child = subprocess.Popen(
    [root / "milestone2/target/release/daemon", "--offline", "3", "--dashboard-writes"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    env={},
    text=True,
    start_new_session=True,
)


def send(text):
    print(text, file=child.stdin, flush=True)
    return json.loads(child.stdout.readline())


try:
    origin = send(key)["origin"]

    def request(path, method="GET", *, token=key, csrf=True, code=200):
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
        }
        if csrf:
            headers.update({"Origin": origin, "X-Enc-Dashboard": "1"})
        req = Request(
            origin + path, b"{}" if method == "POST" else None, headers, method=method
        )
        try:
            with urlopen(req, timeout=10) as res:
                assert res.status == code
                return json.load(res)
        except HTTPError as exc:
            assert exc.code == code, (exc.code, code)

    request("/api/queue/dedup", "POST", csrf=False, code=403)
    request("/api/queue/drain", "POST", token="invalid", code=401)
    assert request("/api/overview")["queue_size"] == 3
    assert request("/api/queue/dedup", "POST") == {
        "ok": True,
        "removed": 1,
        "revision": 2,
    }
    assert request("/api/queue/dedup", "POST") == {
        "ok": True,
        "removed": 0,
        "revision": 2,
    }
    assert request("/api/overview")["queue_size"] == 2
    assert request("/api/queue/drain", "POST") == {"ok": True}
    assert send("/status_m1")["draining"]
    assert send("rehydrate")["restored"] == 3
    assert send("/status_m1")["draining"]
    assert request("/api/overview")["queue_size"] == 2
    print(
        "Authenticated drain and dedup, no-op revision, denials and Mongo recovery passed"
    )
finally:
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    assert child.returncode == 0
