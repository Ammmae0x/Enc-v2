"""Offline V2 interchange. Run through oracle.sh for the pinned V2 codec.

Interpret pickle data opcodes only. No resolution of classes by name, dispatch to
a callable from the stream, object hooks, extensions or persistent references.
"""

from contextlib import closing
from functools import wraps
from tempfile import TemporaryDirectory
from datetime import date, datetime, timedelta, timezone
import base64
import math
import json
import os
from pathlib import Path
import pickletools
import sqlite3
from types import SimpleNamespace

STORES = "adaptive_calibration alerts_hub api_keys batches cus_rename history history_manual_tags job_timelines memory_blackbox overrides queue queue_meta rss thumb users web_sessions webhooks workflows".split()
MAX = 16 << 20


class Symbol:
    def __init__(self, module, name):
        if not isinstance(module, str) or not isinstance(name, str):
            raise ValueError("invalid symbol")
        if module in ("builtins", "__builtin__") and name in (
            "set",
            "frozenset",
            "bytearray",
            "bytes",
            "complex",
        ):
            pass
        elif module == "datetime" and name in (
            "date",
            "datetime",
            "timedelta",
            "timezone",
        ):
            pass
        elif module.startswith(("pyrogram.types.", "wzgram.types.")) and name == "Str":
            pass
        elif (module, name) not in {
            ("bot.utils.bot_utils", "Qbit_c"),
            ("types", "SimpleNamespace"),
            ("_codecs", "encode"),
        }:
            raise ValueError("forbidden global")
        self.name = name


class Qbit_c(SimpleNamespace):
    pass


class Str(str):
    pass


def construct(sym, args):
    if type(sym) is not Symbol or type(args) is not tuple or len(args) > 10:
        raise ValueError("invalid reduction")
    tag = sym.name
    if (
        tag == "encode"
        and len(args) == 2
        and type(args[0]) is str
        and args[1] == "latin1"
    ):
        return args[0].encode("latin1")
    if tag in ("SimpleNamespace", "Qbit_c") and not args:
        return Qbit_c() if tag == "Qbit_c" else SimpleNamespace()
    if tag == "Str" and len(args) == 1 and isinstance(args[0], str):
        return Str(args[0])
    if tag in ("bytes", "bytearray") and (
        not args or (len(args) == 1 and isinstance(args[0], (bytes, bytearray)))
    ):
        return bytes(*args) if tag == "bytes" else bytearray(*args)
    if (
        tag in ("set", "frozenset")
        and len(args) == 1
        and type(args[0]) in (list, tuple)
    ):
        return set(args[0]) if tag == "set" else frozenset(args[0])
    if (
        tag == "complex"
        and len(args) == 2
        and all(type(x) in (int, float) for x in args)
    ):
        return complex(*args)
    if tag == "timedelta" and len(args) == 3 and all(type(x) is int for x in args):
        return timedelta(*args)
    if tag == "date" and len(args) == 1 and type(args[0]) is bytes:
        return date(*args)
    if tag == "datetime" and args and type(args[0]) is bytes:
        return datetime(*args)
    if tag == "timezone" and args and type(args[0]) is timedelta:
        return timezone(*args)
    raise ValueError("unsupported reduction")


def check_tree(root):
    remaining = MAX

    def visit(x, depth):
        nonlocal remaining
        remaining -= 32 + (len(x) if isinstance(x, (str, bytes, bytearray)) else 0)
        if remaining < 0 or depth > 48 or isinstance(x, (Symbol, timezone)):
            raise ValueError("invalid or oversized tree")
        if isinstance(x, SimpleNamespace):
            visit(vars(x), depth + 1)
        if isinstance(x, dict):
            for k, v in x.items():
                visit(k, depth + 1)
                visit(v, depth + 1)
        elif isinstance(x, (list, tuple, frozenset, set)):
            for v in x:
                visit(v, depth + 1)

    visit(root, 0)


def decode(raw):
    if len(raw) > MAX:
        raise ValueError("pickle limit")
    stack, memo, marks = [], {}, []

    def group():
        i = marks.pop()
        if i > len(stack):
            raise ValueError("bad mark")
        items = stack[i:]
        del stack[i:]
        return items

    def pairs(items):
        return zip(items[::2], items[1::2], strict=True)

    for step, (code, a, pos) in enumerate(pickletools.genops(raw)):
        n = code.name
        if step > 1_000_000 or len(marks) > 64 or len(stack) > 250000:
            raise ValueError("pickle complexity")
        if n == "STOP":
            if len(stack) != 1 or marks or pos + 1 != len(raw):
                raise ValueError("bad terminator")
            check_tree(stack[0])
            return stack[0]
        if n in ("PROTO", "FRAME"):
            continue
        if n == "MARK":
            marks.append(len(stack))
        elif (
            n
            in "NONE BININT BININT1 BININT2 INT LONG LONG1 LONG4 BINFLOAT FLOAT BINUNICODE SHORT_BINUNICODE BINUNICODE8 UNICODE SHORT_BINBYTES BINBYTES BINBYTES8 BYTEARRAY8 STRING BINSTRING SHORT_BINSTRING".split()
        ):
            stack.append(a)
        elif n in ("NEWTRUE", "NEWFALSE"):
            stack.append(n == "NEWTRUE")
        elif n in ("BINPUT", "LONG_BINPUT", "PUT", "MEMOIZE"):
            memo[len(memo) if n == "MEMOIZE" else a] = stack[-1]
        elif n in ("BINGET", "LONG_BINGET", "GET"):
            stack.append(memo[a])
        elif n in ("EMPTY_LIST", "EMPTY_DICT", "EMPTY_TUPLE", "EMPTY_SET"):
            stack.append(
                {
                    "EMPTY_LIST": [],
                    "EMPTY_DICT": {},
                    "EMPTY_TUPLE": (),
                    "EMPTY_SET": set(),
                }[n]
            )
        elif n in ("TUPLE1", "TUPLE2", "TUPLE3"):
            count = int(n[-1])
            stack[-count:] = [tuple(stack[-count:])]
        elif n in ("LIST", "TUPLE", "DICT", "FROZENSET"):
            items = group()
            stack.append(
                dict(pairs(items))
                if n == "DICT"
                else {"LIST": list, "TUPLE": tuple, "FROZENSET": frozenset}[n](items)
            )
        elif n in ("APPENDS", "ADDITEMS", "SETITEMS"):
            items = group()
            if n == "APPENDS":
                list.extend(stack[-1], items)
            elif n == "ADDITEMS":
                set.update(stack[-1], items)
            else:
                dict.update(stack[-1], pairs(items))
        elif n == "APPEND":
            item = stack.pop()
            list.append(stack[-1], item)
        elif n == "SETITEM":
            value, key = stack.pop(), stack.pop()
            dict.__setitem__(stack[-1], key, value)
        elif n == "GLOBAL":
            stack.append(Symbol(*a.split(" ")))
        elif n == "STACK_GLOBAL":
            name, module = stack.pop(), stack.pop()
            stack.append(Symbol(module, name))
        elif n in ("REDUCE", "NEWOBJ"):
            args, sym = stack.pop(), stack.pop()
            stack.append(construct(sym, args))
        elif n == "BUILD":
            state = stack.pop()
            if type(stack[-1]) is Str:
                continue
            if (
                not isinstance(stack[-1], SimpleNamespace)
                or type(state) is not dict
                or not all(type(k) is str and not k.startswith("__") for k in state)
            ):
                raise ValueError("invalid state")
            vars(stack[-1]).update(state)
        else:
            raise ValueError("forbidden opcode")
    raise ValueError("truncated pickle")


def output(path):
    return open(path, "x", opener=lambda p, f: os.open(p, f, 0o600))


def emit(f, store, key, pos, value):
    if store not in STORES:
        raise ValueError("unknown store")
    print(
        json.dumps(
            dict(store=store, key=key, pos=pos, value=value), separators=(",", ":")
        ),
        file=f,
    )


def atomic(fn):
    """Leave no partial output even on late validation errors. Never replace."""

    @wraps(fn)
    def run(source, target):
        with TemporaryDirectory(dir=target.parent) as tmp:
            staged = Path(tmp) / "output"
            fn(source, staged)
            os.link(staged, target)

    return run


@atomic
def sqlite(source, target):
    # Offline, checkpointed files only. immutable avoids even creating -shm.
    source = source.resolve(strict=True)
    if any(
        Path(str(source) + suffix).exists()
        and Path(str(source) + suffix).stat().st_size
        for suffix in ("-wal", "-journal")
    ):
        raise ValueError("requires offline checkpointed snapshot")
    with closing(
        sqlite3.connect(source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        if db.execute("PRAGMA user_version").fetchone() != (1,) or db.execute(
            "PRAGMA quick_check"
        ).fetchone() != ("ok",):
            raise ValueError("invalid V2 database")
        if any(s not in STORES for (s,) in db.execute("SELECT name FROM stores")):
            raise ValueError("unknown store")
        with output(target) as f:
            for row in db.execute(
                "SELECT store,key,pos,value FROM records ORDER BY store,pos"
            ):
                emit(f, *row)


def store_name(path):
    return {"t_users": "users", "meta": "queue_meta"}.get(path.stem, path.stem)


@atomic
def pickles(source, target):
    from bot.utils import sqlite_state as ss
    from unittest.mock import patch

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def load(self):
            return decode(self.stream.read(MAX + 1))

    # Use V2 validation/normalization, substituting the data-only interpreter.
    with patch.object(ss, "SnapshotReader", Reader), output(target) as f:
        seen = set()
        for path in sorted(
            source.glob("*.pickle"),
            key=store_name,
        ):
            store = store_name(path)
            if store not in STORES or store in seen or path.is_symlink():
                raise ValueError("unexpected store")
            seen.add(store)
            data = ss.legacy(store, path)
            rows = data.items() if store in ss.NORMALIZE else [(None, data)]
            for pos, (k, v) in enumerate(rows):
                emit(f, store, ss.encode(k), pos, ss.encode(v))
        if not seen:
            raise ValueError("no fixtures")


@atomic
def reverse(source, target):
    output(target).close()
    with closing(sqlite3.connect(target)) as db, db, source.open() as rows:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE stores(name TEXT PRIMARY KEY)")
        db.execute(
            "CREATE TABLE records(store TEXT REFERENCES stores(name),key TEXT,pos INTEGER,value TEXT,PRIMARY KEY(store,key)) WITHOUT ROWID"
        )
        db.execute("PRAGMA user_version=1")
        db.executemany("INSERT INTO stores VALUES(?)", ((s,) for s in STORES))
        db.executemany(
            "INSERT INTO records VALUES(:store,:key,:pos,:value)", map(json.loads, rows)
        )


def pack(x):
    if isinstance(x, dict):
        return ["dict", [[pack(k), pack(v)] for k, v in x.items()]]
    if isinstance(x, (list, tuple, set, frozenset)):
        values = [pack(v) for v in x]
        if isinstance(x, (set, frozenset)):
            values.sort(key=repr)
        return [type(x).__name__, values]
    if isinstance(x, (bytes, bytearray)):
        return [type(x).__name__, base64.b64encode(x).decode()]
    if isinstance(x, (Qbit_c, SimpleNamespace)):
        return [type(x).__name__, pack(vars(x))]
    if isinstance(x, (date, datetime)):
        return [type(x).__name__, x.isoformat()]
    if isinstance(x, timedelta):
        return ["timedelta", [x.days, x.seconds, x.microseconds]]
    if isinstance(x, float) and not math.isfinite(x):
        return None
    if isinstance(x, complex):
        real = x.real if math.isfinite(x.real) else 0.0
        imag = x.imag if math.isfinite(x.imag) else 0.0
        return ["complex", [real, imag]]
    return x


def mongo(source, target):
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 << 20, 128 << 20))
    overrides = {}
    seen = set()

    def encoded(x):
        return json.dumps(pack(x), allow_nan=False, separators=(",", ":"))

    with output(target) as f:
        for path in sorted(source.iterdir()):
            if path == target:
                continue
            bucket, field = path.name.split(".", 1)
            data = decode(path.read_bytes())
            store = "users" if field == "t_users" else field
            if bucket == "code" or store not in STORES:
                overrides[field] = data
                if field == "settings":
                    patch = json.loads(data) if isinstance(data, (str, bytes)) else data
                    if isinstance(patch, dict):
                        overrides.update(patch)
                continue
            if store in seen:
                raise ValueError("ambiguous legacy store")
            seen.add(store)
            if store == "overrides":
                if not isinstance(data, dict):
                    raise ValueError("bad overrides")
                overrides.update(data)
            elif store in ("queue", "batches", "queue_meta"):
                if not isinstance(data, dict):
                    raise ValueError("bad queue")
                for pos, (k, v) in enumerate(data.items()):
                    emit(f, store, encoded(k), pos, encoded(v))
            else:
                emit(f, store, "null", 0, encoded(data))
        if overrides:
            emit(f, "overrides", "null", 0, encoded(overrides))


if __name__ == "__main__":
    import sys

    mode, src, dst = sys.argv[1:]
    {"mongo": mongo, "sqlite": sqlite, "pickles": pickles, "reverse": reverse}[mode](
        Path(src), Path(dst)
    )
