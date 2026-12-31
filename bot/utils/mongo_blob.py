import hashlib
import pickle
import uuid
import zlib
from contextlib import nullcontext
from typing import Any

from pymongo import timeout

from bot import LOGS

from .persistence_compat import safe_pickle_loads

DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024


def encode_mongo_field(
    coll, field_name: str, value: Any, *, chunk_bytes: int = DEFAULT_CHUNK_BYTES,
    owner_id: int | str | None = None,
) -> tuple[dict, str | None]:
    """Stage chunks before returning the manifest that makes them visible."""
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes must be positive")
    if owner_id is not None and type(owner_id) not in (int, str):
        raise ValueError("invalid MongoDB chunk owner")
    raw = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
    comp = zlib.compress(raw, level=1)
    del raw
    if len(comp) <= chunk_bytes:
        return {"__enc_v2_blob__": 1, "codec": "zlib", "chunked": False, "data": comp}, None
    return _stage_chunks(coll, field_name, comp, chunk_bytes, owner_id)


def stage_inline_mongo_field(coll, field_name, value, *, owner_id):
    """Convert an existing inline pickle or manifest without unpickling it."""
    comp = zlib.compress(value, level=1) if isinstance(value, bytes) else value["data"]
    manifest, _ = _stage_chunks(coll, field_name, comp, DEFAULT_CHUNK_BYTES, owner_id)
    return manifest


def _stage_chunks(coll, field_name, comp, chunk_bytes, owner_id):
    gen = uuid.uuid4().hex
    owner = {"owner_id": owner_id} if owner_id is not None else {}
    digest = hashlib.sha256(comp).hexdigest()
    parts = range(0, len(comp), chunk_bytes)
    try:
        for idx, offset in enumerate(parts):
            chunk_id = f"chunk:{field_name}:{gen}:{idx}"
            result = coll.replace_one(
                {"_id": chunk_id},
                {"_id": chunk_id, "kind": "queue_chunk", "field": field_name,
                 "gen": gen, "idx": idx, "data": comp[offset:offset + chunk_bytes], **owner},
                upsert=True,
            )
            if result is False or getattr(result, "acknowledged", True) is False:
                raise RuntimeError(f"MongoDB chunk write was not acknowledged for {field_name}")
    except BaseException:
        prune_chunk_generation(coll, field_name, gen, owner_id=owner_id)
        raise
    return {
        "__enc_v2_blob__": 1, "codec": "zlib", "chunked": True,
        "gen": gen, "count": len(parts), "sha256": digest, **owner,
    }, gen


def prune_chunk_generation(coll, field_name, gen, *, owner_id) -> None:
    # Old unowned chunks remain readable. A writer may only delete its
    # own staged generation or the exact owned generation it superseded.
    if type(owner_id) not in (int, str) or not isinstance(gen, str) or not gen:
        return
    try:
        coll.delete_many({"kind": "queue_chunk", "field": field_name, "owner_id": owner_id, "gen": gen})
    except Exception as exc:
        LOGS.warning("[mongo_blob] Failed pruning chunks for %s (%s)", field_name, type(exc).__name__)


def decode_mongo_field(
    coll, field_name: str, stored: Any, *, default: Any = None,
    owner_id: int | str | None = None, network_timeout: float | None = None,
) -> Any:
    if isinstance(stored, (bytes, bytearray)):
        return safe_pickle_loads(stored, default=default)
    if not isinstance(stored, dict) or stored.get("__enc_v2_blob__") != 1:
        return default

    try:
        if stored.get("codec") != "zlib":
            raise ValueError("unsupported codec")
        if stored.get("chunked"):
            count = stored["count"]
            gen = stored["gen"]
            stored_owner = stored.get("owner_id")
            if stored_owner is not None and (type(stored_owner) not in (int, str)
                    or (owner_id is not None and owner_id != stored_owner)):
                raise ValueError("chunk owner mismatch")
            if type(count) is not int or count <= 0 or not isinstance(gen, str) or not gen:
                raise ValueError("invalid chunk manifest")
            comp = bytearray()
            digest = hashlib.sha256()
            budget = timeout(network_timeout) if network_timeout is not None else nullcontext()
            with budget:
                for idx in range(count):
                    chunk = coll.find_one({"_id": f"chunk:{field_name}:{gen}:{idx}", "owner_id": stored_owner})
                    if (not chunk or chunk.get("idx") != idx or chunk.get("gen") != gen
                            or chunk.get("kind") != "queue_chunk" or chunk.get("field") != field_name):
                        raise ValueError("missing or misordered chunks")
                    data = chunk["data"]
                    digest.update(data)
                    comp.extend(data)
                    del chunk, data
            if digest.hexdigest() != stored["sha256"]:
                raise ValueError("chunk checksum mismatch")
        else:
            comp = stored["data"]
        raw = zlib.decompress(comp)
        del comp
    except (KeyError, TypeError, ValueError, zlib.error) as exc:
        raise ValueError(f"Invalid MongoDB blob for {field_name}: {exc}") from exc
    return safe_pickle_loads(raw, default=default)
