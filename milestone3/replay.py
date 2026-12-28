"""Pinned contract replay over real loopback HTTP, no live configuration."""

import hmac, http.client, json, os, secrets, signal, subprocess, time
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent
BINARY = (
    ROOT.parent
    / "milestone2/target"
    / os.environ.get("PROFILE", "release")
    / "dashboard"
)
ROUTES = json.loads((ROOT / "routes.json").read_text())
KEYS = {
    k: secrets.token_hex(24) for k in ("owner", "operator", "admin", "ingest", "viewer")
}


def replay(proc, routes):
    proc.stdin.write(json.dumps({v: k for k, v in KEYS.items()}) + "\n")
    proc.stdin.flush()
    origin = proc.stdout.readline().strip()
    assert origin.startswith("http://127.0.0.1:")
    client = http.client.HTTPConnection(origin[7:], timeout=10)

    def request(method, path, role=None, headers=None, data=None, expect=None):
        fields = dict(headers or {})
        if role:
            fields["Authorization"] = "Bearer " + KEYS[role]
        client.request(
            method,
            path,
            body=json.dumps(data) if data is not None else None,
            headers=fields,
        )
        response = client.getresponse()
        raw = response.read()
        assert "object-src 'none'" in response.headers["content-security-policy"]
        assert method != "HEAD" or not raw
        if expect:
            assert response.status == expect, (path, role, response.status, expect)
        return response.status, raw, response.headers

    post = {
        "Origin": origin,
        "X-Enc-Dashboard": "1",
        "Content-Type": "application/json",
    }
    rows = []
    for m, p, _, roles in routes:
        url = (
            p.replace("{module_path:.*}", "ui.js")
            .replace("{kind:stream|thumb}", "thumb")
            .replace("{history_id}", "abc")
        )
        if m == "POST":
            request(m, url, "owner", data={}, expect=403)
            request(
                m, url, "owner", post | {"Referer": "https://invalid.example/"}, {}, 403
            )
        status, _, _ = request(m, url, None, post if m == "POST" else {}, {})
        if url.startswith("/api/") and url != "/api/auth/telegram":
            assert status == 401, (p, status)
        # Protected endpoints only. Never grant a fixture principal fallback owner rights.
        by_role = {}
        if status == 401 and url.startswith("/api/") and url != "/api/auth/telegram":
            for role in KEYS:
                if url == "/api/stream" and role in roles:
                    continue
                result = request(m, url, role, post if m == "POST" else {}, {})[0]
                if role != "owner" and role not in roles:
                    assert result == 403, (p, role, result)
                by_role[role] = result
        rows.append([m, p, status, by_role])
    client.close()
    return rows


def timed(proc):
    proc.stdin.write(json.dumps({v: k for k, v in KEYS.items()}) + "\n")
    proc.stdin.flush()
    origin = proc.stdout.readline().strip()
    client = http.client.HTTPConnection(origin[7:], timeout=10)

    def fetch(path, method="GET", data=None, auth=False, status=200):
        headers = {
            "Origin": origin,
            "X-Enc-Dashboard": "1",
            "Content-Type": "application/json",
        }
        if auth:
            headers["Authorization"] = "Bearer " + KEYS["owner"]
        start = time.perf_counter_ns()
        client.request(
            method,
            path,
            body=json.dumps(data) if data is not None else None,
            headers=headers,
        )
        r = client.getresponse()
        b = r.read()
        elapsed = (time.perf_counter_ns() - start) / 1e6
        assert r.status == status, (path, r.status)
        return b, elapsed

    obj = json.loads(fetch("/login/request_code", "POST", {})[0])
    fetch("/login/poll", "POST", obj)
    fetch("/login/poll", "POST", obj, status=410)
    params = dict(auth_date=str(int(time.time())), user='{"id":101}')
    secret = hmac.digest(b"WebAppData", b"offline-fixture", "sha256")
    params["hash"] = hmac.digest(
        secret,
        "\n".join(f"{k}={v}" for k, v in sorted(params.items())).encode(),
        "sha256",
    ).hex()
    fetch("/api/auth/telegram", "POST", {"init_data": urlencode(params)})
    fetch(
        "/api/auth/telegram",
        "POST",
        {"init_data": urlencode(params) + "&user=1"},
        status=401,
    )
    golden = json.loads((ROOT / "projections.json").read_text())
    samples = {}
    for size in (0, 30, 50, 250):
        query = f"page=1&page_size={size}" if size else ""
        path = "/api/queue?" + query
        b, ms = fetch(path, auth=True)
        token = json.loads(b)["snapshot_token"]
        assert token == golden[str(size)]["snapshot_token"]
        for conditional in (False, True):
            url = path + ("&since=" + token if conditional else "")
            series = []
            for _ in range(103):
                raw, t = fetch(url, auth=True)
                if conditional:
                    assert json.loads(raw) == dict(unchanged=True, snapshot_token=token)
                else:
                    assert raw == b
                series.append(t)
            key = f"{size}-{'conditional' if conditional else 'content'}"
            samples[key] = dict(
                bytes=len(raw), cold_ms=ms, ms=series[3:], p95=sorted(series[3:])[94]
            )
            print(key, samples[key]["p95"])
    fetch("/api/queue/pause", "POST", {}, True)
    b, ms = fetch("/api/queue?since=" + golden["0"]["snapshot_token"], auth=True)
    assert json.loads(b)["paused"]
    samples["invalidated_full_ms"] = ms
    client.close()
    return samples


def run(fn):
    proc = subprocess.Popen(
        [BINARY],
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={"LANG": "C"},
    )
    try:
        return fn(proc)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        proc.stdin.close()
        proc.stdout.close()


if __name__ == "__main__":
    rows = []
    for start in range(0, len(ROUTES), 18):
        rows.extend(
            run(lambda proc, start=start: replay(proc, ROUTES[start : start + 18]))
        )
    assert len(rows) == 154
    (ROOT / "authorization.json").write_text(json.dumps(rows, indent=1) + "\n")
    (ROOT / "polls.json").write_text(json.dumps(run(timed), indent=1) + "\n")
