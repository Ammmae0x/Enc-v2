"""Use only a disposable single-member m2 replica set on loopback."""

import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from pymongo import MongoClient
from driver import Driver, PORT, ROOT, load_action


def compact(x):
    return json.dumps(x, separators=(",", ":"))


def key(i):
    return compact(["tuple", [-10001, i]])


def fixture(root, n):
    path = root / f"jobs-{n}"
    with path.open("w") as out:

        def put(store, v, k="null", pos=0):
            print(
                compact(dict(store=store, key=k, pos=pos, value=compact(v))), file=out
            )

        put("batches", ["list", ["torrent", ["dict", [[1, True], [0, False]]]]], key(0))
        put("history", ["dict", []])
        put("overrides", ["dict", [["ffmpeg", ["dict", [["__enc_deleted__", True]]]]]])
        for i in range(n):
            put(
                "queue",
                [
                    "list",
                    [
                        f"sample-{i}.mkv",
                        ["tuple", [100, None]],
                        [
                            "tuple",
                            [
                                None,
                                None,
                                ["tuple", ["tg", ""]],
                                None,
                                ["tuple", [None, None]],
                            ],
                        ],
                    ],
                ],
                key(i),
                i,
            )
        for i in range(n):
            put(
                "queue_meta",
                [
                    "dict",
                    [
                        ["size_bytes", str(10**6 * (1 + i % 90))],
                        ["priority", i % 3],
                        ["enqueued_at", 10000 + i % 500],
                        ["media_seconds", i % 1300],
                    ],
                ],
                key(i),
                i,
            )
        put("rss", ["dict", []])
        put("users", ["list", [100, 101]])
    return path


def check(db, root):
    seed = fixture(root, 3)
    new = fixture(root, 4)
    results = {}
    for fault in ("pre_sql", "post_sql", "post_chunks", "post_cas"):
        with Driver() as d:
            assert d.apply(**load_action(seed))["generation"] == 1
            d.apply(**load_action(new), fault=fault, crash=True)
        with Driver(d.bot) as fresh:
            h = fresh.ask("hydrate")
            committed = fault == "post_cas"
            assert h["generation"] == 1 + committed
            assert (
                fresh.export().read_bytes() == (new if committed else seed).read_bytes()
            )
            results[fault] = dict(ack=1, restored=h["generation"], jobs=3 + committed)
    with Driver() as d:
        d.apply(**load_action(seed), fault="lost_reply")
        assert d.apply(**load_action(seed), base=0)["generation"] == 1
        d.apply(**load_action(new), fault="outage", reject=True)
        assert d.export().read_bytes() == seed.read_bytes()
        d.ask("hydrate")
        with Driver(d.bot) as rival:
            rival.ask("hydrate")
            d.apply(**load_action(new))
            rival.apply("drain", reject=True)
            assert rival.ask("hydrate")["generation"] == 2
            assert rival.export().read_bytes() == new.read_bytes()
        for bucket in ("users", "code", "rss", "filter"):
            assert db[bucket].count_documents({"bot": d.bot}) == 1
        for _ in range(3):
            d.apply("move", key=key(2), to=1 if _ % 2 == 0 else 2)
        d.apply(**load_action(new))
        d.ask("hydrate")
        assert (
            db.users.find_one({"bot": d.bot, "generation": 1})["data"].find(b"t_users")
            >= 0
        )
        assert db.rss.delete_one({"bot": d.bot, "generation": 1}).deleted_count == 1
        d.ask("hydrate", reject=True)
        d.apply(**load_action(seed), reject=True)
        assert d.export().read_bytes() == new.read_bytes()
    with Driver() as d:
        d.apply(**load_action(seed), fault="outage", reject=True)
        d.apply(**load_action(seed), reject=True)
        d.apply(**load_action(seed))
        d.apply(**load_action(new), fault="lost_reply")
        assert d.export().read_bytes() == new.read_bytes()
    # A single record can span multiple chunks. Never exceed 4 MiB BSON.
    large = root / "wide"
    lines = seed.read_text().splitlines()
    for i, line in enumerate(lines):
        record = json.loads(line)
        if record["store"] == "history":
            record["value"] = compact(["dict", [["fixture", "x" * (2**21)]]])
            lines[i] = compact(record)
    large.write_text("\n".join(lines) + "\n")
    with Driver() as d:
        d.apply(**load_action(large))
        chunks = list(db.filter.find({"bot": d.bot}))
        from bson import BSON

        assert len(chunks) == 3 and all(
            len(BSON.encode(c)) < 4 * 1024 * 1024 for c in chunks
        )
        d.ask("hydrate")
        assert d.export().read_bytes() == large.read_bytes()
    with Driver(port=1) as d:
        d.apply(**load_action(seed), reject=True)
        assert d.ask("head")["generation"] == 0
    with Driver() as d:
        d.apply(**load_action(new))
        d.apply("move", key=key(0), to=1, reject=True)
        d.apply("move", key=key(3), to=1)

        def order():
            return [
                r["key"]
                for r in map(json.loads, d.export().read_text().splitlines())
                if r["store"] == "queue"
            ]

        assert order() == list(map(key, [0, 3, 1, 2]))
        d.apply("move", key=key(1), to=3, base=1, reject=True)
        assert d.apply("claim", now=30000)["control"]["active"] == key(0)
        d.apply("claim", now=30000, reject=True)
        d.apply("arm")
        d.apply("deliver", key=key(0))
        d.apply("bulk", keys=[key(0)], kind="del", now=1, reject=True)
        d.apply("bulk", keys=[key(3)], kind="del", now=1)
        assert d.apply("complete", key=key(0))["control"]["paused"]
        d.apply("undo", now=2, pressure=10)
        assert key(0) not in order() and key(3) in order()
        d.apply("resume")
        d.apply("drain")
        assert d.ask("pick", now=30000)["pick"] is None
        for now, pressure in [(602, 10), (3, 80)]:
            d.apply("bulk", keys=[key(2)], kind="del", now=1)
            d.apply("clear_undo", now=now, pressure=pressure)
            d.apply("undo", now=3, pressure=0)
            assert key(2) not in order()
            d.apply(**load_action(new))
    return results


def sample(d):
    fields = {
        s.split(":")[0]: int(s.split()[1])
        for s in Path(f"/proc/{d.proc.pid}/status").read_text().splitlines()
        if s.startswith(("VmRSS:", "VmHWM:"))
    }
    return [
        fields["VmRSS"],
        fields["VmHWM"],
        (d.root / "state-v3.db-wal").stat().st_size,
    ]


def bench(root, n):
    path = fixture(root, n)
    with Driver() as seed:
        initial = seed.apply(**load_action(path))["ms"]
        initial_sample = sample(seed)
    data = {
        "import_ms": initial,
        "import_sample": initial_sample,
        "hydration": [],
        "policies": {},
        "selection_ms": {},
    }
    for mode in ["fifo", "sjf", "smart_hybrid"]:
        t = time.perf_counter()
        with Driver(seed.bot) as d:
            ms = d.ask("hydrate")["ms"]
            data["hydration"].append([ms, 1000 * (time.perf_counter() - t), *sample(d)])
            runs = []
            for _ in range(100):
                claim = d.apply("claim", now=30000, options={"mode": mode})
                release = d.apply("release", key=claim["control"]["active"])
                runs.append([claim["ms"], release["ms"], *sample(d)])
            data["policies"][mode] = runs
            data["selection_ms"][mode] = [
                d.ask("pick", now=30000, options={"mode": mode})["ms"]
                for _ in range(100)
            ]
            assert d.export().read_bytes() == path.read_bytes()
    return data


if __name__ == "__main__":
    import sys

    with (
        TemporaryDirectory() as tmp,
        MongoClient(
            f"mongodb://127.0.0.1:{PORT}/?directConnection=true&replicaSet=m2",
            serverSelectionTimeoutMS=3000,
        ) as m,
    ):
        folder = Path(tmp)
        result = {
            "mongo": m.server_info()["version"],
            "crashes": check(m.enc_m2_shadow, folder),
        }
        print(result, flush=True)
        if "--bench" in sys.argv:
            for n in [2500, 25000]:
                result[n] = bench(folder, n)
                print(n, result[n]["hydration"], flush=True)
            (ROOT / "results/raw.json").write_text(json.dumps(result, indent=1) + "\n")
