"""Run the route inventory and exercise the durable effects in the disposable daemon."""

import argparse
import gzip
import http.client
import importlib.util
import json
from pathlib import Path
import secrets
import select
import signal
import subprocess

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--out", type=Path, required=True)
parser.add_argument("--scan-only", action="store_true")
args = parser.parse_args()

spec = importlib.util.spec_from_file_location("replay", root / "milestone3/replay.py")
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)
replay.BINARY = root / "milestone2/target/debug/dashboard"
observations = []
for offset in range(0, len(replay.ROUTES), 18):
    observations.extend(
        replay.run(
            lambda proc: replay.replay(proc, replay.ROUTES[offset : offset + 18])
        )
    )
assert len(observations) == 154
args.out.write_text(json.dumps(observations, indent=1) + "\n")
missing = [
    (method, path)
    for method, path, _, roles in observations
    if roles.get("owner") == 501
]
print(f"154 routes exercised, {len(missing)} standalone 501 responses")
for method, path in missing:
    print(method, path)
assert not missing, missing
if args.scan_only:
    raise SystemExit()

key = secrets.token_hex(32)
proc = subprocess.Popen(
    [root / "milestone2/target/debug/daemon", "--offline", "4", "--dashboard-writes"],
    env={},
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    text=True,
)
try:

    def send(command):
        print(command, file=proc.stdin, flush=True)
        assert select.select([proc.stdout], [], [], 20)[0]
        return json.loads(proc.stdout.readline())

    site = send(key)["origin"]
    client = http.client.HTTPConnection(site.removeprefix("http://"), timeout=10)

    def request(method, path, body=None, content_type="application/json", want=200):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        client.request(
            method,
            path,
            body=body,
            headers={
                "Authorization": "Bearer " + key,
                "X-Enc-Dashboard": "1",
                "Origin": site,
                "Content-Type": content_type,
            },
        )
        response = client.getresponse()
        data = response.read()
        assert response.status == want, (method, path, response.status, data[:100])
        if response.headers.get_content_type() == "application/json":
            return json.loads(data)
        return data

    overview = request("GET", "/api/overview")
    reviewed = request(
        "POST",
        "/api/queue/bulk",
        {
            "action": "pause",
            "revision": overview["revision"],
            "filters": {"q": "fixture-2"},
        },
    )
    assert request("POST", "/api/ops/cleanup", {})["reclaimed_bytes"] == 0
    assert (
        request("POST", "/api/settings/nsfw-test", {"mode": "balanced"})["status"]
        == "busy"
    )
    for action in ("start", "snapshot", "stop"):
        assert request("POST", "/api/ops/tracemalloc", {"action": action})["ok"]
    assert reviewed["count"] == 1
    result = request("POST", "/api/queue/bulk", {"review": reviewed["review"]})
    assert result["affected"] == 1
    request("POST", "/api/queue/bulk", {"review": reviewed["review"]}, want=409)

    queue = request("GET", "/api/queue")
    change = {
        "id": queue["items"][3]["id"],
        "revision": queue["revision"],
        "studio": {"height": 480},
        "trim_from": 0,
        "trim_to": 9,
        "ladder": "720p,480p",
        "target_size": "tg2g",
    }
    assert request("POST", "/api/queue/configure", change)["ok"]
    request("POST", "/api/queue/configure", change, want=409)
    assert request("GET", "/api/queue")["items"][3]["ladder"] == [720, 480]

    backup = json.loads(gzip.decompress(request("GET", "/api/backup/download")))
    assert backup["schema"] == "enc_v2_backup" and len(backup["queue"]) == 4
    new = {
        "schema": "enc_v2_backup",
        "version": 1,
        "queue": [
            {
                "queue_id": [1, 99],
                "queue_id_is_tuple": True,
                "entry": [
                    "restored.mkv",
                    [101, None],
                    [None, None, ["tg", ""], None, [False, None]],
                ],
            }
        ],
    }
    parts = [
        b'Content-Disposition: form-data; name="file"; filename="fixture.json"\r\n\r\n'
        + json.dumps(new).encode(),
        b'Content-Disposition: form-data; name="mode"\r\n\r\nmerge',
        b'Content-Disposition: form-data; name="dry_run"\r\n\r\nfalse',
        b'Content-Disposition: form-data; name="confirm"\r\n\r\ntrue',
    ]
    body = (
        b"".join(b"--fixture\r\n" + part + b"\r\n" for part in parts)
        + b"--fixture--\r\n"
    )
    result = request(
        "POST", "/api/backup/restore", body, "multipart/form-data; boundary=fixture"
    )
    assert result["summary"]["queue_added"] == 1
    assert request("GET", "/api/overview")["queue_size"] == 5
    failed = send("fixture-transient")
    retry = {"action": "retry_transient", "revision": failed["revision"]}
    request("POST", "/api/queue/bulk", dict(retry, ids=[]), want=400)
    review = request("POST", "/api/queue/bulk", retry)
    assert review["count"] == 1
    confirm = {"review": review["review"]}
    assert request("POST", "/api/queue/bulk", confirm)["affected"] == 1
    request("POST", "/api/queue/bulk", confirm, want=409)
    assert request("GET", "/api/overview")["queue_size"] == 5

    def torrent(blob, want):
        payload = (
            b'--aux\r\nContent-Disposition: form-data; name="file"; filename="public.torrent"\r\n\r\n'
            + blob
            + b"\r\n--aux--\r\n"
        )
        return request(
            "POST",
            "/api/queue/upload_aux",
            payload,
            "multipart/form-data; boundary=aux",
            want,
        )

    torrent(b"d4:infodee", 400)
    admitted = torrent(b"d8:announce9:localhost4:infod4:name1:xee", 200)
    assert admitted["ok"] and admitted["id"]
    assert any(
        row["id"] == admitted["id"] for row in request("GET", "/api/queue")["items"]
    )
    for command, expected in [
        ("telegram /spoiler_m1 on", "spoiler_mode = true"),
        ("callback cfg_tog_spoiler_media", "spoiler_mode = false"),
        ("callback cfg_stp_hdr_perf", "hdr_mode"),
        ("telegram /set_m1 -c:v libx265 -crf 23", "hevc"),
        ("telegram /get_m1", "23"),
        ("telegram /reset_m1", "null"),
        ("telegram /mset_m1 -map 0:a:0", "0:a:0"),
        ("telegram /mget_m1", "0:a:0"),
        ("telegram /wm_m1 text sample", "sample"),
        ("telegram /wm_m1 clear", "null"),
        ("telegram /window_m1 00:00-06:00", "06:00"),
        ("telegram /capfmt_m1 set {title}", "title"),
        ("telegram /capfmt_m1 test", "Sample"),
        ("callback qm_sel_" + admitted["id"] + "_1", "#"),
        ("callback fail_retry_trans", "No transient"),
    ]:
        assert expected in send(command)["reply"], command
    assert send("telegram /set_m1 -i https://invalid.invalid/")["error"] == "rejected"
    assert send("callback qm_del_missing_1")["reply"] is None
    assert "Saved" in send("telegram /permit_m1 314159")["reply"]
    assert "Saved" in send("telegram /pause_m1 0")["reply"]
    assert "paused" in send("telegram /pause_m1")["reply"]
    assert "quiet_mode = true" in send("telegram /quiet_m1 on")["reply"]
    assert "quiet_mode = false" in send("callback cfg_tog_quiet_pipeline")["reply"]
    assert "fixture" in send("callback qpage_1")["reply"]
    assert "Disk free" in send("callback hlth_ref")["reply"]
    assert "fixture" in send("telegram /qfilter_m1 fixture")["reply"]
    defaults = json.loads((root / "milestone3/settings.json").read_text())["values"]
    patch = {
        name: not value if isinstance(value, bool) else value
        for name, value in defaults.items()
    }
    patch["auto_crop"] = True
    applied = request("POST", "/api/settings", patch)["values"]
    assert all(applied[name] == value for name, value in patch.items())
    request(
        "POST", "/api/settings", {"auto_crop": False, "invalid_fixture": True}, want=400
    )
    assert send("rehydrate")["restored"] >= 5
    assert request("GET", "/api/overview")["queue_size"] == 6
    restored = request("GET", "/api/settings")["values"]
    assert all(restored[name] == value for name, value in patch.items())
    print(f"{len(patch)} dashboard settings round-tripped through Mongo")
    assert request("GET", "/api/overview")["paused"]
    print(
        "Durable review, one-time execution, backup/restore, Telegram permissions and pause, and Mongo hydration passed"
    )
    client.close()
finally:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    assert proc.returncode == 0, proc.returncode
