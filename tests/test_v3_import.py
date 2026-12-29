"""Run the production isolated decoder on synthetic legacy MongoDB fields."""

import json
import pickle
import subprocess
import sys
from pathlib import Path


def test_mongo_shadow_import(tmp_path):
    src = tmp_path / "input"
    src.mkdir()
    rows = {
        "queue.queue": {(7, 9): ["clip", (7, None), ()]},
        "queue.queue_meta": {(7, 9): {"priority": 2}},
        "users.t_users": [8, 9],
        "code.ffmpeg": {"__enc_deleted__": True},
        "filter.settings": '{"queue_scheduler":"sjf"}',
        "filter.thumb": b"fixture",
        "rss.rss": {},
    }
    for key, value in rows.items():
        (src / key).write_bytes(pickle.dumps(value))
    out = src / "import"
    script = Path(__file__).resolve().parents[1] / "milestone2" / "shadow.py"
    args = [sys.executable, "-I", str(script), "mongo", str(src), str(out)]
    subprocess.run(args, check=True, env={})
    records = [json.loads(line) for line in out.read_text().splitlines()]
    by_name = {row["store"]: row for row in records}
    assert set(by_name) == {"queue", "queue_meta", "users", "overrides", "thumb", "rss"}
    assert json.loads(by_name["queue"]["key"]) == ["tuple", [7, 9]]
    assert json.loads(by_name["users"]["value"]) == ["list", [8, 9]]
    assert json.loads(by_name["thumb"]["value"]) == ["bytes", "Zml4dHVyZQ=="]
    assert "__enc_deleted__" in by_name["overrides"]["value"]
    out.unlink()
    (src / "queue.queue").write_bytes(b"cos\nsystem\n.")
    assert subprocess.run(args, env={}, capture_output=True).returncode != 0
