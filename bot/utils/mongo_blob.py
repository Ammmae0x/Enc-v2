import hashlib
import pickle
import uuid
import zlib
from typing import Any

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
    manifest = {"__enc_v2_blob__": 1, "codec": "zlib", "chunked": len(comp) > chunk_bytes}
    if not manifest["chunked"]:
        return {**manifest, "data": comp}, None

    gen = uuid.uuid4().hex
    owner = {"owner_id": owner_id} if owner_id is not None else {}
    digest = hashlib.sha256(comp).hexdigest()
    parts = range(0, len(comp), chunk_bytes)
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
    return {**manifest, "gen": gen, "count": len(parts), "sha256": digest, **owner}, gen


def prune_old_chunks(
    coll, field_name: str, keep_gen: str | None, *, owner_id: int | str | None = None,
) -> None:
    # The queue collection is shared by bot_id roots. Old unowned chunks
    # remain readable but must never be deleted by an owner-scoped prune.
    if type(owner_id) not in (int, str):
        return
    query = {"kind": "queue_chunk", "field": field_name, "owner_id": owner_id}
    if keep_gen is not None:
        query["gen"] = {"$ne": keep_gen}
    try:
        coll.delete_many(query)
    except Exception as exc:
        LOGS.warning("[mongo_blob] Failed pruning chunks for %s: %s", field_name, exc)


def decode_mongo_field(
    coll, field_name: str, stored: Any, *, default: Any = None,
    owner_id: int | str | None = None,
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
            stored_owner = stored.get("owner_id")
            if stored_owner is not None and (type(stored_owner) not in (int, str)
                    or (owner_id is not None and owner_id != stored_owner)):
                raise ValueError("chunk owner mismatch")
            if type(count) is not int or count <= 0:
                raise ValueError("invalid chunk count")
            chunks = coll.find(
                {"kind": "queue_chunk", "field": field_name, "gen": stored["gen"],
                 "owner_id": stored_owner},
                sort=[("idx", 1)],
            )
            # Keep one compressed buffer, not a list of documents plus a
            # duplicate joined allocation. Validate the digest before inflate.
            comp = bytearray()
            digest = hashlib.sha256()
            seen = 0
            try:
                for chunk in chunks:
                    if seen >= count or chunk.get("idx") != seen:
                        raise ValueError("missing or misordered chunks")
                    data = chunk["data"]
                    digest.update(data)
                    comp.extend(data)
                    seen += 1
            finally:
                close = getattr(chunks, "close", None)
                if callable(close):
                    close()
            if seen != count:
                raise ValueError("missing or misordered chunks")
            del chunks, close, chunk, data
            if digest.hexdigest() != stored["sha256"]:
                raise ValueError("chunk checksum mismatch")
        else:
            comp = stored["data"]
        raw = zlib.decompress(comp)
        del comp
    except (KeyError, TypeError, ValueError, zlib.error) as exc:
        raise ValueError(f"Invalid MongoDB blob for {field_name}: {exc}") from exc
    return safe_pickle_loads(raw, default=default)
