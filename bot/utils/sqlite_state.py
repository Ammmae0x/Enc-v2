"""Local state. One connection, serialized transactions, no speculative cache."""

import base64
import json
import logging
import math
import os
import pickle
import sqlite3
import threading
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

from .bot_utils import Qbit_c
from .persistence_compat import (
    CompatUnpickler,
    normalize_batch_queue_dict,
    normalize_queue_dict,
    normalize_queue_meta_dict,
)

NORMALIZE = {
    "queue": normalize_queue_dict,
    "batches": normalize_batch_queue_dict,
    "queue_meta": normalize_queue_meta_dict,
}
ALLOWED = (
    Qbit_c,
    SimpleNamespace,
    date,
    datetime,
    timedelta,
    timezone,
    set,
    frozenset,
    bytearray,
    bytes,
    complex,
)


class _CompatStr(str):
    def __setstate__(self, state):
        pass


class SnapshotReader(CompatUnpickler):
    def find_class(self, module, name):
        for cls in ALLOWED:
            if (module, name) == (cls.__module__, cls.__name__):
                return cls
        if module.startswith(("pyrogram.types.", "wzgram.types.")) and name == "Str":
            return _CompatStr
        raise pickle.UnpicklingError(f"Unsupported snapshot class {module}.{name}")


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


def unpack(x):
    if not isinstance(x, list):
        if isinstance(x, dict):
            raise TypeError("Untagged mapping")
        return x
    tag, data = x
    if tag == "dict":
        return {unpack(k): unpack(v) for k, v in data}
    if tag in ("Qbit_c", "SimpleNamespace"):
        obj = Qbit_c() if tag == "Qbit_c" else SimpleNamespace()
        vars(obj).update(unpack(data))
        return obj
    if tag in ("bytes", "bytearray"):
        raw = base64.b64decode(data, validate=True)
        return raw if tag == "bytes" else bytearray(raw)
    if tag == "datetime":
        return datetime.fromisoformat(data)
    if tag == "date":
        return date.fromisoformat(data)
    if tag == "timedelta":
        return timedelta(*data)
    if tag == "complex":
        return complex(*data)
    return {"list": list, "tuple": tuple, "set": set, "frozenset": frozenset}[tag](
        map(unpack, data)
    )


def encode(value):
    return json.dumps(pack(value), allow_nan=False, separators=(",", ":"))


def legacy(store, path):
    with path.open("rb") as stream:
        data = SnapshotReader(stream).load()
        if stream.read(1):
            raise ValueError("Unexpected trailing snapshot data")
    if store in NORMALIZE:
        result = NORMALIZE[store](data)
        if not isinstance(data, dict) or len(result) != len(data):
            raise ValueError("Missing or conflicting queue identities")
        for key, val in result.items():
            if (
                not isinstance(key, tuple)
                or len(key) != 2
                or not all(isinstance(i, (int, str)) and str(i) for i in key)
            ):
                raise ValueError(f"Invalid identity {key!r}")
            if store == "queue_meta":
                if not isinstance(val, dict):
                    raise ValueError("Invalid metadata")
            elif not isinstance(val, (list, tuple)) or len(val) < 2:
                raise ValueError(f"Invalid entry {key!r}")
        return result
    if store == "overrides" and (
        not isinstance(data, dict)
        or any(
            key not in {"ffmpeg", "ffmpeg2", "ffmpeg3", "ffmpeg4"}
            or (not isinstance(val, str) and val != {"__enc_deleted__": True})
            for key, val in data.items()
        )
    ):
        raise ValueError("Invalid FFmpeg overrides")
    if store in ("rss", "history") and not isinstance(data, dict):
        raise ValueError("Expected a mapping")
    if store == "users" and not isinstance(data, (str, list, set, tuple)):
        raise ValueError("Expected user list")
    if (
        store in ("thumb", "cus_rename")
        and data is not None
        and not isinstance(data, str)
        and data != {"__enc_deleted__": True}
    ):
        raise ValueError("Invalid override sentinel")
    return data


_receipt = ContextVar("sqlite_write_receipt", default=None)


class WriteReceipt:
    """Retain only changed rows until the async caller acknowledges a local write."""

    def __init__(self):
        self.changes = []

    def run(self, func, *args):
        token = _receipt.set(self)
        try:
            return func(*args)
        finally:
            _receipt.reset(token)

    def rollback(self):
        # The caller still owns the affected store locks. All stores from a
        # combined queue/batch save must be restored in one transaction.
        if not self.changes:
            return
        state = self.changes[0][0]
        with state.lock, state.db:
            state.db.execute("BEGIN IMMEDIATE")
            for _, store, key, previous in reversed(self.changes):
                if previous is None:
                    state.db.execute("DELETE FROM records WHERE store=? AND key=?", (store, key))
                else:
                    state.db.execute("INSERT OR REPLACE INTO records VALUES(?,?,?,?)", (store, key, *previous))


BUILTIN_STORES: tuple[str, ...] = (
    "webhooks",
    "web_sessions",
    "api_keys",
    "alerts_hub",
    "workflows",
    "history_manual_tags",
    "job_timelines",
    "adaptive_calibration",
    "memory_blackbox",
)


class State:
    def __init__(self, path, paths):
        if Path(path).exists() and Path(path).stat().st_size == 0:
            raise ValueError(
                f"Empty SQLite file {path}. Restore a known good database before migration."
            )
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, cached_statements=32)
        try:
            db = self.db
            db.execute("PRAGMA busy_timeout=5000")
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("WAL unavailable")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA cache_size=-1024")
            db.execute("PRAGMA mmap_size=0")
            db.execute("PRAGMA wal_autocheckpoint=250")
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("SQLite integrity check failed")
            migrated_sources: list[Path] = []
            with db:
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    db.execute("CREATE TABLE stores(name TEXT PRIMARY KEY)")
                    db.execute(
                        "CREATE TABLE records(store TEXT REFERENCES stores(name),key TEXT,pos INTEGER,value TEXT,PRIMARY KEY(store,key)) WITHOUT ROWID"
                    )
                    db.execute("PRAGMA user_version=1")
                elif version != 1:
                    raise ValueError(f"Unsupported state schema {version}")
                for store_name in BUILTIN_STORES:
                    db.execute("INSERT OR IGNORE INTO stores VALUES(?)", (store_name,))
                for name, filename in paths.items():
                    if db.execute(
                        "SELECT 1 FROM stores WHERE name=?", (name,)
                    ).fetchone():
                        continue
                    p = Path(filename)
                    aliases = {
                        "queue": "queue",
                        "queue_meta": "meta",
                        "batches": "batches",
                        "users": "users",
                    }
                    candidates = [
                        p,
                        p.with_suffix(".pickle"),
                        p.with_name(aliases.get(name, name) + ".pickle"),
                    ]
                    source = next((f for f in candidates if f.exists()), None)
                    db.execute("INSERT INTO stores VALUES(?)", (name,))
                    if source:
                        try:
                            data = legacy(name, source)
                            self._replace(name, data)
                            if encode(self.read(name)) != encode(data):
                                raise ValueError("Round-trip mismatch")
                            migrated_sources.append(source)
                        except Exception as exc:
                            raise ValueError(
                                f"Migration aborted for {source}: {exc}. Repair or restore snapshot."
                            ) from exc
            for source in migrated_sources:
                dest = source.with_name(source.name + ".migrated")
                try:
                    os.replace(source, dest)
                except OSError as exc:
                    logging.getLogger(__name__).warning(
                        "Could not retire migrated legacy snapshot %s: %s", source, exc
                    )
        except BaseException:
            self.close()
            raise

    def close(self):
        with self.lock:
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self.db.close()

    def read(self, name, default=None):
        with self.lock:
            rows = self.db.execute(
                "SELECT key,value FROM records WHERE store=? ORDER BY pos", (name,)
            )
            if name in NORMALIZE:
                return {unpack(json.loads(k)): unpack(json.loads(v)) for k, v in rows}
            row = rows.fetchone()
            return unpack(json.loads(row[1])) if row else default

    def _previous_rows(self, name, keys):
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        return {
            k: (pos, v)
            for k, pos, v in self.db.execute(
                f"SELECT key,pos,value FROM records WHERE store=? AND key IN ({placeholders})",
                (name, *keys),
            )
        }

    def _replace_mapping(self, name, data):
        # Keep all existing identities, not all their serialized values.
        # Under the same transaction compare 64 rows at a time and retain
        # old values only for rows actually changed/deleted in the receipt.
        old = dict.fromkeys(
            k for k, in self.db.execute("SELECT key FROM records WHERE store=?", (name,))
        )
        receipt = _receipt.get()
        items = iter(enumerate(data.items()))
        while batch := list(islice(items, 64)):
            encoded = [(pos, encode(key), value) for pos, (key, value) in batch]
            previous_rows = self._previous_rows(name, [k for _, k, _ in encoded if k in old])
            for pos, k, value in encoded:
                v = encode(value)
                previous = None
                if k in old:
                    del old[k]
                    previous = previous_rows.pop(k, None)
                if previous != (pos, v):
                    if receipt is not None:
                        receipt.changes.append((self, name, k, previous))
                    self.db.execute(
                        "INSERT OR REPLACE INTO records VALUES(?,?,?,?)", (name, k, pos, v)
                    )
        if receipt is not None:
            keys = iter(old)
            while batch := list(islice(keys, 64)):
                previous_rows = self._previous_rows(name, batch)
                receipt.changes.extend((self, name, k, previous_rows[k]) for k in batch)
        self.db.executemany(
            "DELETE FROM records WHERE store=? AND key=?", ((name, k) for k in old)
        )

    def _replace(self, name, data):
        if name in NORMALIZE:
            return self._replace_mapping(name, data)
        old = {
            k: (pos, v)
            for k, pos, v in self.db.execute(
                "SELECT key,pos,value FROM records WHERE store=?", (name,)
            )
        }
        receipt = _receipt.get()
        for pos, (key, value) in enumerate([(None, data)]):
            k, v = encode(key), encode(value)
            previous = old.pop(k, None)
            if previous != (pos, v):
                if receipt is not None:
                    receipt.changes.append((self, name, k, previous))
                self.db.execute(
                    "INSERT OR REPLACE INTO records VALUES(?,?,?,?)", (name, k, pos, v)
                )
        if receipt is not None:
            receipt.changes.extend((self, name, k, row) for k, row in old.items())
        self.db.executemany(
            "DELETE FROM records WHERE store=? AND key=?", ((name, k) for k in old)
        )

    def write(self, **stores):
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for name, value in stores.items():
                self._replace(name, value)
