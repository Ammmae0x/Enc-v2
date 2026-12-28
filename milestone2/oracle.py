"""Replay generated queues and actual V2 mutation handlers against enc-state."""

import asyncio
from contextlib import ExitStack
from datetime import date, datetime, timezone, timedelta
import json
import pickle
import random
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import bot.__main__  # noqa: F401
from bot.utils import queue_query as qq, preset_utils, target_size
from bot.startup import after, before
from bot.utils import queue_utils as qu
from bot.config import _bot as state
from bot.utils import (
    sqlite_state as ss,
    queue_scheduler as qs,
    quarantine_utils as qn,
    ytdlp_utils as yt,
)
from bot.workers.auto import transcode as tc
from bot.workers.handlers import queue as facade, queue_bulk as bulk
from bot.workers.downloaders import dl_helpers
from driver import Driver, load_action, namespace
import shadow

NOW = 30000
stats = {}


def check(label, actual, expected):
    assert actual == expected, (label, actual, expected)
    stats[label] = stats.get(label, 0) + 1


def entry(i, mode="tg", url=None):
    return [
        f"Title S01E{8 - i}.mkv",
        (101, None),
        (None, None, (mode, ""), None, (None, url)),
    ]


def write(d, stores):
    db = d.root / namespace()
    obj = ss.State(db, {s: d.root / (s + ".absent") for s in shadow.STORES})
    try:
        obj.write(**stores)
    finally:
        obj.close()
    data = d.root / namespace()
    shadow.sqlite(db, data)
    return data


def read(d):
    records = d.export()
    rows = {s: {} for s in ss.NORMALIZE}
    for row in map(json.loads, records.read_text().splitlines()):
        if row["store"] in rows:
            rows[row["store"]][ss.unpack(json.loads(row["key"]))] = ss.unpack(
                json.loads(row["value"])
            )
    return rows


def roundtrip(d):
    ids = [(-43, 33), (-43, 22), (-43, "a:9")]
    stores = {s: {"on": True, "perms": ["read", "write"]} for s in shadow.STORES}
    sentinel = {"__enc_deleted__": True}
    stores.update(
        queue={k: entry(i) for i, k in enumerate(ids)},
        queue_meta={
            ids[1]: {
                "media_seconds": "2.3",
                "priority": False,
                "size_bytes": 12345678901234567890,
            }
        },
        batches={ids[0]: [ss.Qbit_c(3, ["a", "b"]), {2: True, 1: False}]},
        users=[-101, "101", 22],
        thumb=sentinel,
        cus_rename=sentinel,
        overrides={"ffmpeg": sentinel},
        history={
            "raw": bytes(range(256)),
            "v": (
                bytearray(b"abc"),
                {1, 2},
                frozenset([4]),
                2 + 3j,
                SimpleNamespace(n=4),
                datetime(2020, 1, 1, tzinfo=timezone.utc),
                timedelta(seconds=7),
                date(2000, 1, 1),
            ),
        },
    )
    source = write(d, stores)
    for protocol in [2, 4, 5]:
        folder = d.root / namespace()
        folder.mkdir()
        for s, v in stores.items():
            name = "t_users" if s == "users" else s
            (folder / (name + ".pickle")).write_bytes(pickle.dumps(v, protocol))
        data = d.root / namespace()
        shadow.pickles(folder, data)
        check("pickle_codec", data.read_bytes() == source.read_bytes(), True)
    # Legacy string keys and collisions are normalized by V2 validation.
    folder = d.root / namespace()
    folder.mkdir()
    path = folder / "queue.pickle"
    path.write_bytes(pickle.dumps({"42 10": ["old", ("7", None)]}))
    target = d.root / namespace()
    shadow.pickles(folder, target)
    expected = ss.NORMALIZE["queue"]({"42 10": ["old", ("7", None)]})
    record = json.loads(target.read_text())
    check(
        "legacy_key",
        (record["key"], record["value"]),
        (ss.encode((42, 10)), ss.encode(expected[(42, 10)])),
    )
    path.write_bytes(pickle.dumps({"42 10": entry(1), (42, 10): entry(2)}))
    target = d.root / namespace()
    try:
        shadow.pickles(folder, target)
    except ValueError:
        check("collision_rejected", target.exists(), False)
    else:
        raise AssertionError("collision accepted")
    for raw in (
        b"cos\nsystem\n(S'false'\ntR.",
        b"\x80\x04]\x94h\x00a.",
        pickle.dumps(3) + b"trailing",
        b"\x80\x04\x82\x01.",
    ):
        try:
            shadow.decode(raw)
        except ValueError:
            check("forbidden", True, True)
        else:
            raise AssertionError("accepted forbidden pickle")
    for data in (source, data):
        d.apply(**load_action(data))
        with Driver(d.bot) as fresh:
            fresh.ask("hydrate")
            restored = fresh.export()
            check("exact_bytes", restored.read_bytes() == source.read_bytes(), True)
            db = d.root / namespace()
            shadow.reverse(restored, db)
            check("mode", db.stat().st_mode & 0o777, 0o600)
            v2 = ss.State(db, {})
            try:
                for s, v in stores.items():
                    check("V2_read", ss.encode(v2.read(s)), ss.encode(v))
            finally:
                v2.close()


def seed(d, queue, meta, batches=None, control=None):
    state.queue.clear()
    state.queue.update(queue)
    state.queue_meta = meta
    state.batch_queue = batches or {}
    state.draining = state.abtest_active = False
    state.paused = []
    state.quarantine = {}
    state.quick_streak = 0
    state.encode_history = {
        "speed_ewma": {"custom:720p": 0.01, "hevc:any": 4.0, "mbs/h264:any": 2.0}
    }
    file = write(
        d,
        dict(
            queue=queue,
            queue_meta=meta,
            batches=state.batch_queue,
            history=state.encode_history,
        ),
    )
    d.apply(**load_action(file, control))


def selections(d):
    rng = random.Random(821)
    keys = [(-1 - i % 2, i) for i in range(8)]
    for n in range(24):
        q = {k: entry(i) for i, k in enumerate(keys)}
        meta = {
            k: dict(
                priority=rng.choice([False, "2", 1, 0, "bad"]),
                media_seconds=rng.choice([0, "20", 0.5, None]),
                size_bytes=rng.choice([True, 12345, "500000000", None]),
                height="720",
                codec=rng.choice(["libx265", "avc"]),
                preset=rng.choice(["custom", ""]),
                enqueued_at=rng.choice([0, 1, 8400, 8401, 27000]),
                queue_front=rng.random() < 0.15,
                host_paused=rng.random() < 0.1,
            )
            for k in keys
        }
        if n == 0:
            meta = {
                keys[0]: dict(queue_front=True),
                keys[1]: dict(enqueued_at=8400),
                keys[2]: dict(media_seconds=1),
            }
        if n == 1:
            meta = {}
        if n == 2:
            meta = {
                keys[0]: dict(media_seconds=40, preset="custom", height=720),
                keys[1]: dict(media_seconds=1),
            }
        if n >= 3:
            q[keys[0]] = entry(0, "qbit", "magnet:fixture")
            q[keys[1]] = entry(1, "aria2", "magnet:fixture")
            q[keys[2]] = entry(2, "http", "https://example.org/file")
            meta[keys[3]]["retry"] = {"eligible_at": NOW + 1}
            meta[keys[4]]["dc_id"] = 4
            meta[keys[5]]["retry"] = {"scope": "dc:4", "scope_until": NOW + 2}
        excluded = [keys[6]] if n % 2 else []
        seed(d, q, meta, control={"uploads": list(map(ss.encode, excluded))})
        state.sqs = n % 3 == 0
        state.sas = n % 4 == 0
        for mode, group, quick in [
            ("fifo", False, False),
            ("sjf", False, False),
            ("smart_hybrid", False, False),
            ("fifo", False, True),
            ("fifo", True, False),
            ("sjf", True, False),
        ]:
            state.queue_scheduler = mode
            state.quick_wins_first = quick
            state.series_grouping_enabled = group
            state.day_night_size_split = False
            options = dict(
                mode=mode, grouping=group, quick=quick, qbit=state.sqs, aria=state.sas
            )
            with patch("time.time", return_value=NOW):
                expected = tc.get_next_processable_job(q, exclude_qids=excluded)[0]
            got = d.ask("pick", options=options, now=NOW)["pick"]
            check("pick_" + mode, got, ss.encode(expected) if expected else None)
        if n < 3:
            state.queue_scheduler = "smart_hybrid"
            state.series_grouping_enabled = False
            qs.stamp_missing(q, meta, NOW)
            with patch("time.time", return_value=NOW):
                chosen = tc.get_next_processable_job(q, claim=True)[0]
            h = d.apply("claim", now=NOW, options={"mode": "smart_hybrid"})
            check("hybrid_claim", h["control"]["active"], ss.encode(chosen))
            check("stamp", read(d)["queue_meta"], meta)
            d.apply("release", key=ss.encode(chosen))
        for k in excluded:
            d.apply("complete", key=ss.encode(k))


async def mutations(d):
    ids = [(42, i) for i in range(6)]
    q = {k: entry(i) for i, k in enumerate(ids)}
    meta = {k: {"file_unique_id": str(i % 4)} for i, k in enumerate(ids)}
    for i, k in enumerate(ids):
        meta[k].update(
            size_bytes=(i + 1) * 1048576, media_seconds=str(10 - i), spoiler=i % 2 == 0
        )
    meta[ids[2]].update(yt_url="https://www.example.org/file", preset="fast")
    batches = {
        ids[3]: [ss.Qbit_c(3, ["E10", "E2", "E1"]), {0: True, 1: False, 2: True}]
    }
    seed(d, q, meta, batches)
    state.queue_scheduler = "sjf"
    with ExitStack() as stack:

        def mock(obj, k, v):
            stack.enter_context(patch.object(obj, k, v))

        for attr in ("save2db_queue_and_batches", "save2db", "reply_message"):
            mock(facade, attr, AsyncMock(return_value=True))
        for attr in ("user_is_allowed", "user_is_owner"):
            mock(facade, attr, lambda *_: True)
        mock(facade, "_get_in_flight_upload_qids", lambda: set())
        mock(dl_helpers, "reconcile_prefetch_with_queue", lambda *_: None)

        async def clean_batch(key):
            state.batch_queue.pop(key, None)

        mock(facade, "clean_batch", clean_batch)

        def compare():
            rows = read(d)
            check("order", list(rows["queue"].items()), list(state.queue.items()))
            check("metadata", rows["queue_meta"], state.queue_meta)
            check("batches", ss.encode(rows["batches"]), ss.encode(state.batch_queue))

        for expr in (
            "title",
            "re:E[45]",
            "host:example.org",
            "status:queued",
            "status:pending",
            "pri:n",
            "range:4-2",
            "size>=3MiB",
            "spoiler:yes pre:none",
            "target:off",
        ):
            expect = qq.match_queue_items(
                list(state.queue.items()), state.queue_meta, expr
            )
            check(
                "filter",
                d.ask("filter", expr=expr)["keys"],
                [ss.encode(k) for _, k, _ in expect],
            )
        for mode, desc in (
            ("size", True),
            ("duration", True),
            ("natural", False),
            ("name", True),
            ("series", False),
        ):
            await bulk.sort_pending(mode, revision=state.queue_version, descending=desc)
            d.apply("sort", mode=mode, descending=desc, now=NOW)
            compare()
        await bulk.qundo_cmd(SimpleNamespace(sender_id=101), "")
        d.apply("undo", now=NOW + 1, pressure=10)
        compare()
        for kind, arg in (
            ("pri", "high"),
            ("pri", "normal"),
            ("target", "500M"),
            ("preset", "svtav1"),
        ):
            key = ids[4]
            ok, _, count = await bulk._execute_bulk_queue_action(
                kind, "fixture", action_arg=arg, reviewed_ids=frozenset([key])
            )
            check("V2_mutation", (ok, count), (True, 1))
            if kind == "pri":
                value = facade._PRIORITY_MAP[arg]
            elif kind == "target":
                size, label = target_size.parse_target_size_spec(arg)
                value = dict(bytes=size, label=label)
            else:
                value = preset_utils.get_preset(arg)["name"]
            d.apply("bulk", kind=kind, keys=[ss.encode(key)], value=value, now=NOW)
            compare()
        for kind, i in [
            ("top", 4),
            ("bottom", 2),
            ("pause", 3),
            ("resume", 3),
            ("del", 3),
        ]:
            key = ids[i]
            ok, _, count = await bulk._execute_bulk_queue_action(
                kind, "fixture", reviewed_ids=frozenset([key])
            )
            check("V2_mutation", (ok, count), (True, 1))
            d.apply("bulk", kind=kind, keys=[ss.encode(key)], mode="sjf", now=NOW)
            compare()
        await bulk.qundo_cmd(SimpleNamespace(sender_id=101), "")
        d.apply("undo", now=NOW + 1, pressure=10)
        compare()
        for offset, priority in enumerate((0, 2, 1)):
            key = (42, 100 + offset)
            item = entry(7)
            details = {"priority": priority, "size_bytes": "7000000"}
            batch = ["torrent", {2: False, 0: True}]
            facade._insert_queue_item_with_priority(
                state.queue, key, item, priority, state.queue_meta
            )
            state.queue_meta[key] = details
            state.batch_queue[key] = batch
            args = dict(
                key=ss.encode(key),
                entry=ss.encode(item),
                metadata=ss.encode(details),
                batch=ss.encode(batch),
            )
            d.apply("enqueue", **args)
            d.apply("enqueue", **args, reject=True)
            compare()
        with Driver(d.bot) as restored:
            restored.ask("hydrate")
            target = d.root / namespace()
            shadow.reverse(restored.export(), target)
            v2 = ss.State(target, {})
            try:
                check(
                    "post_mutation_queue",
                    list(v2.read("queue").items()),
                    list(state.queue.items()),
                )
                check("post_mutation_meta", v2.read("queue_meta"), state.queue_meta)
                check(
                    "post_mutation_batches",
                    ss.encode(v2.read("batches")),
                    ss.encode(state.batch_queue),
                )
            finally:
                v2.close()
        dup = set(
            yt.find_duplicate_queue_qids(
                state.queue,
                state.queue_meta,
                protected_qids={ids[0]},
                scope="queue_only",
            )
        )
        d.apply("dedup", scope="queue_only", now=NOW)
        check("dedup", list(read(d)["queue"]), [k for k in state.queue if k not in dup])
        state.quarantine_max_failures = 2
        mock(qn, "commit", lambda rows: setattr(state, "quarantine", rows))
        mock(tc, "_serialize_failed_job_record", lambda item: item)
        key = ids[0]
        for reason in ["timeout", "unsupported format", "incomplete mp4"]:
            record = dict(
                queue_id=key,
                reason=reason,
                category="CORRUPT_MEDIA",
                err_type="ENCODE",
                is_transient=False,
            )
            held = qn.record(record)
            h = d.apply("failure", key=ss.encode(key), threshold=2, record=record)
            check(
                "quarantine",
                h["control"]["quarantine"].get(ss.encode(key), {}).get("held", False),
                held,
            )
        qn.success(key)
        check(
            "reset",
            d.apply("success", key=ss.encode(key))["control"]["quarantine"],
            state.quarantine,
        )


def undo_limits(d):
    from bot.utils import telemetry

    for seconds, pressure in [(600, 79), (601, 10), (1, 80)]:
        q = {(9, 1): entry(0), (9, 2): entry(1)}
        seed(d, q, {})
        qq.save_queue_undo_snapshot(q, {}, "fixture", now=NOW)
        with patch.object(
            telemetry, "read_container_memory", return_value={"pressure_pct": pressure}
        ):
            available = qq.peek_queue_undo_snapshot(now=NOW + seconds) is not None
        d.apply("bulk", kind="del", keys=[ss.encode((9, 2))], now=NOW)
        d.apply("undo", now=NOW + seconds, pressure=pressure)
        check("undo_limits", (9, 2) in read(d)["queue"], available)
        qq.clear_queue_undo_snapshot()


async def boundaries(d):
    q = {(1, 1): entry(1), (1, 2): entry(2)}
    seed(d, q, {})
    state.pause_after_current = False
    state.queue_scheduler = "fifo"
    with (
        patch.object(dl_helpers, "reconcile_prefetch_with_queue"),
        patch.object(after.tele, "send_message", AsyncMock()),
        patch.object(before.entime, "pause_indefinitely"),
        patch.object(qu, "is_any_stage_active") as active,
    ):
        active.return_value = True
        owner = d.apply("claim", now=NOW)["control"]["active"]
        await after.set_pause_after_current(True)
        h = d.apply("arm")["control"]
        check("arm", h["pause_after_current"], state.pause_after_current)
        d.apply("deliver", key=owner)
        await after.maybe_complete_pause_after_current()
        check("upload_boundary", d.ask("head")["control"]["paused"], bool(state.paused))
        active.return_value = False
        await after.maybe_complete_pause_after_current()
        h = d.apply("complete", key=owner)["control"]
        check("pause", h["paused"], bool(state.paused))
        state.paused = []
        d.apply("resume")
        state.draining = True
        state.drain_owner = 101
        d.apply("drain")
        await after.finish_drain()
        h = d.apply("boundary", prefetch=False, abtest=False)["control"]
        check(
            "drain",
            (h["maintenance"], h["draining"]),
            ("maintenance" in state.paused, state.draining),
        )


with Driver() as d:
    roundtrip(d)
    selections(d)
    asyncio.run(mutations(d))
    undo_limits(d)
    asyncio.run(boundaries(d))
print(json.dumps(stats, sort_keys=True))
