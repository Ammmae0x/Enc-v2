import importlib
import io
import logging
import pickle
import sys

LOGS = logging.getLogger("persistence_compat")


def attach_compat_setstate(cls):
    """
    Safely attaches a backward-compatible __setstate__ to slotted classes
    (such as wzgram's Str or other slotted types) that lack __setstate__.

    When an object was serialized from an unslotted class, Python's BUILD opcode
    expects inst.__dict__ to exist. If the runtime class only defines __slots__,
    accessing inst.__dict__ raises AttributeError.

    Defining __setstate__ intercepts the BUILD opcode so that state dictionaries
    are safely mapped to available slots/attributes without crashing.
    """
    if not isinstance(cls, type):
        return
    if "__setstate__" in dir(cls):
        return

    def _compat_setstate(self, state):
        if isinstance(state, dict):
            for k, v in state.items():
                try:
                    setattr(self, k, v)
                except (AttributeError, TypeError):
                    pass
        elif isinstance(state, tuple) and len(state) == 2:
            d_state, s_state = state
            if isinstance(d_state, dict):
                for k, v in d_state.items():
                    try:
                        setattr(self, k, v)
                    except (AttributeError, TypeError):
                        pass
            if isinstance(s_state, dict):
                for k, v in s_state.items():
                    try:
                        setattr(self, k, v)
                    except (AttributeError, TypeError):
                        pass
        elif hasattr(state, "items"):
            for k, v in state.items():
                try:
                    setattr(self, k, v)
                except (AttributeError, TypeError):
                    pass

    try:
        cls.__setstate__ = _compat_setstate
    except (TypeError, AttributeError):
        pass


def patch_str_compat():
    """
    Proactively attaches __setstate__ to Str and any slotted classes in pyrogram / wzgram.
    This guarantees that unpickling legacy objects will not fail with:
    AttributeError: 'Str' object has no attribute '__dict__'
    """
    target_modules = (
        "pyrogram.types.messages_and_media.message",
        "wzgram.types.messages_and_media.message",
        "pyrogram.types",
        "wzgram.types",
    )

    for mod_name in target_modules:
        try:
            mod = sys.modules.get(mod_name)
            if mod is None:
                mod = importlib.import_module(mod_name)
            str_cls = getattr(mod, "Str", None)
            if str_cls is not None:
                attach_compat_setstate(str_cls)

            # Also check any other classes exported by the module
            for attr_name in dir(mod):
                attr = getattr(mod, attr_name, None)
                if isinstance(attr, type) and hasattr(attr, "__slots__") and "__dict__" not in dir(attr):
                    attach_compat_setstate(attr)
        except Exception:
            pass


class CompatUnpickler(pickle.Unpickler):
    """
    Pickle Unpickler that handles:
    1. Cross-namespace translation between 'pyrogram' and 'wzgram'.
    2. Dynamic injection of __setstate__ on any slotted class lacking __dict__.
    """

    def find_class(self, module, name):
        cls = None
        try:
            cls = super().find_class(module, name)
        except (ImportError, AttributeError, ModuleNotFoundError):
            # Translate module namespace between pyrogram and wzgram
            alt_module = None
            if module.startswith("pyrogram"):
                alt_module = "wzgram" + module[len("pyrogram") :]
            elif module.startswith("wzgram"):
                alt_module = "pyrogram" + module[len("wzgram") :]

            if alt_module:
                try:
                    cls = super().find_class(alt_module, name)
                except (ImportError, AttributeError, ModuleNotFoundError):
                    cls = None

        if cls is None:
            # Fall back to default behavior (which raises the standard exception)
            return super().find_class(module, name)

        if isinstance(cls, type) and "__dict__" not in dir(cls) and "__setstate__" not in dir(cls):
            attach_compat_setstate(cls)

        return cls


def safe_pickle_loads(raw, default=None):
    """
    Safely deserializes pickled bytes using CompatUnpickler.
    Returns `default` if raw is empty or deserialization fails, logging forensic details.
    """
    if not raw:
        return default
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        if isinstance(raw, (dict, list, str, int, float, bool)):
            return raw
        return default

    patch_str_compat()

    try:
        buf = io.BytesIO(raw)
        unpickler = CompatUnpickler(buf)
        return unpickler.load()
    except Exception as e:
        LOGS.error(
            f"[persistence_compat] Failed to unpickle blob (size={len(raw)} bytes): "
            f"{type(e).__name__}: {e}",
            exc_info=True,
        )
        return default


def safe_pickle_load(file_obj, default=None):
    """
    Safely deserializes a pickled stream using CompatUnpickler.
    Returns `default` if deserialization fails, logging forensic details.
    """
    patch_str_compat()

    try:
        unpickler = CompatUnpickler(file_obj)
        return unpickler.load()
    except Exception as e:
        LOGS.error(
            f"[persistence_compat] Failed to unpickle stream: {type(e).__name__}: {e}",
            exc_info=True,
        )
        return default


def normalize_queue_item(key, val):
    """
    Normalizes a single queue entry into the modern format:
    Key: (int(chat_id), int(msg_id))
    Value: [name, (sender_id, message), (v, f, m, n, (ani, uri))]
    """
    # 1. Normalize key
    if isinstance(key, str) and " " in key:
        p = key.split(maxsplit=1)
        try:
            norm_key = (int(p[0]), int(p[1]))
        except ValueError:
            norm_key = (p[0], p[1])
    elif isinstance(key, (list, tuple)) and len(key) == 2:
        try:
            norm_key = (int(key[0]), int(key[1]))
        except (ValueError, TypeError):
            norm_key = tuple(key)
    else:
        norm_key = key

    # 2. Normalize value: [name, u_msg, v_f]
    if not isinstance(val, (list, tuple)) or len(val) < 2:
        return norm_key, val

    name = str(val[0])
    u_msg = val[1]

    # Normalize u_msg -> (sender_id, message)
    if isinstance(u_msg, (list, tuple)) and len(u_msg) >= 2:
        uid = u_msg[0]
        try:
            uid = int(uid) if uid is not None else 0
        except (ValueError, TypeError):
            uid = 0
        u_msg = (uid, u_msg[1])
    elif hasattr(u_msg, "from_user"):
        uid = getattr(u_msg.from_user, "id", 0) or 0
        u_msg = (int(uid), u_msg)
    else:
        u_msg = (0, u_msg)

    # Normalize v_f -> (v, f, m, n, (ani, uri))
    v_f = val[2] if len(val) > 2 else ()
    if not isinstance(v_f, (list, tuple)):
        v_f = (None, None, ("tg", ""), None, (None, None))
    else:
        v = v_f[0] if len(v_f) > 0 else None
        f = v_f[1] if len(v_f) > 1 else None
        m = v_f[2] if len(v_f) > 2 else ("tg", "")
        n = v_f[3] if len(v_f) > 3 else None
        au = v_f[4] if len(v_f) > 4 else (None, None)

        # Normalize mode m: ("tg", "") or ("aria2", mode)
        if isinstance(m, str):
            m = (m, "")
        elif not isinstance(m, (list, tuple)):
            m = (str(m) if m else "", "")
        elif len(m) == 1:
            m = (m[0], "")
        else:
            m = tuple(m[:2])

        # Normalize au: (ani, uri)
        if isinstance(au, (list, tuple)):
            ani = au[0] if len(au) > 0 else None
            uri = au[1] if len(au) > 1 else None
            au = (ani, uri)
        else:
            au = (None, None)

        v_f = (v, f, m, n, au)

    return norm_key, [name, u_msg, v_f]


def normalize_queue_dict(queue_dict):
    """
    Normalizes all items in a queue dictionary.
    Quarantines any severely corrupted item without discarding valid items.
    """
    if not isinstance(queue_dict, dict):
        LOGS.warning(f"[persistence_compat] Queue is not a dict (type={type(queue_dict).__name__})")
        return {}

    normalized = {}
    quarantined = {}
    for k, v in queue_dict.items():
        try:
            norm_k, norm_v = normalize_queue_item(k, v)
            normalized[norm_k] = norm_v
        except Exception as e:
            LOGS.warning(f"[persistence_compat] Quarantined invalid queue item {k}: {e}")
            quarantined[k] = v

    if quarantined:
        LOGS.warning(
            f"[persistence_compat] Preserved {len(normalized)} queue items; "
            f"quarantined {len(quarantined)} corrupt items."
        )
    return normalized


def normalize_batch_queue_dict(batch_dict):
    """
    Normalizes batch queue dictionary entries.
    Key: (int(chat_id), int(e_id))
    Value: [torrent, pre_queue]
    """
    if not isinstance(batch_dict, dict):
        return {}

    normalized = {}
    for k, v in batch_dict.items():
        try:
            if isinstance(k, str) and " " in k:
                p = k.split(maxsplit=1)
                norm_k = (int(p[0]), int(p[1]))
            elif isinstance(k, (list, tuple)) and len(k) == 2:
                norm_k = (int(k[0]), int(k[1]))
            else:
                norm_k = k

            if isinstance(v, (list, tuple)) and len(v) >= 2:
                normalized[norm_k] = [v[0], v[1]]
            else:
                normalized[norm_k] = v
        except Exception as e:
            LOGS.warning(f"[persistence_compat] Quarantined invalid batch queue item {k}: {e}")

    return normalized


def _normalize_qid_key(key):
    """Normalize a queue/queue_meta key to `(int(cid), int(mid))` or `(int(cid), str_mid)`."""
    if isinstance(key, str) and " " in key:
        p = key.split(maxsplit=1)
        try:
            cid = int(p[0])
        except ValueError:
            cid = p[0]
        try:
            mid = int(p[1])
        except ValueError:
            mid = p[1]
        return (cid, mid)
    if isinstance(key, (list, tuple)) and len(key) == 2:
        try:
            cid = int(key[0])
        except (ValueError, TypeError):
            cid = key[0]
        try:
            mid = int(key[1])
        except (ValueError, TypeError):
            mid = str(key[1]) if key[1] is not None else key[1]
        return (cid, mid)
    return key


def normalize_queue_meta_dict(meta_dict):
    """Normalize `queue_meta` keys from legacy `"cid mid"` / 2-list forms to canonical tuples."""
    if not isinstance(meta_dict, dict):
        return {}

    normalized = {}
    for k, v in meta_dict.items():
        try:
            norm_k = _normalize_qid_key(k)
            val = dict(v) if isinstance(v, dict) else v
            if norm_k in normalized and isinstance(normalized[norm_k], dict) and isinstance(val, dict):
                if isinstance(k, tuple):
                    merged = dict(normalized[norm_k])
                    merged.update(val)
                    normalized[norm_k] = merged
            else:
                normalized[norm_k] = val
        except Exception as e:
            LOGS.warning(f"[persistence_compat] Quarantined invalid queue_meta item {k}: {e}")

    return normalized


# Proactively run patch on module import
patch_str_compat()
