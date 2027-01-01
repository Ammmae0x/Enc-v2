"""Versioned configuration transfer with a revision-bound dry-run."""

import hashlib
import json
import math
import os
import re
from urllib.parse import unquote, urlsplit

from bot import config_lock, rss_dict_lock
from bot.config import _bot, conf
from bot.utils import autorule_utils, intel_settings, workflow_profiles
from bot.utils.file_io import await_worker_completion, file_io
from bot.utils.log_utils import scrub_log_secrets

MAX_BYTES = 256 * 1024
_MAX_ENTRIES = 256
_FORMAT = "enc-v2-config"
_SECTIONS = ("intel_settings", "workflow_profiles", "templates", "autorules", "rss_rules")
_TEMPLATES = ("filename_template", "caption_template")
_RSS_KEYS = {"link", "command", "direct", "paused", "chat", "inf", "exf", "allow_rss_spam"}
_SECRET_KEY = re.compile(
    r"(?:^|[_-])(?:tokens?|secrets?|passwords?|passwd|cookies?|session(?:_string)?|credentials?)"
    r"(?:$|[_-])|api[_-]?(?:hash|key)|mongo[_-]?uri|database[_-]?url", re.I,
)
_SECRET_TEXT = re.compile(
    r"(?:mongodb(?:\+srv)?|postgres(?:ql)?|redis(?:s)?)://|"
    r"\b(?:token|api[_ -]?(?:key|hash)|password|passwd|secret|session[_ -]?string|cookie|auth)"
    r"\s*[=:]\s*\S|"
    r"\b(?:https?://)[^/\s]+@|"
    r"\b[1][A-Za-z0-9_-]{250,}={0,2}\b|\b[0-9a-f]{32}\b|"
    r"\b[A-Za-z0-9+/=_-]{320,}\b",
    re.I,
)


class BackupConflict(ValueError):
    pass


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _canonical(value):
    return compact_json(value).encode()


def _secret_values():
    names = {
        "BOT_TOKEN", "MONGO_URI", "API_HASH", "WEB_DASHBOARD_TOKEN", "DATABASE_URL",
        "SESSION", "SESSION_STRING", "STRING_SESSION", "USER_SESSION", "TURBO_API_KEY",
    }
    names.update(key for key in os.environ if _SECRET_KEY.search(key))
    return tuple({
        item for key in names for item in (getattr(conf, key, None), os.environ.get(key))
        if isinstance(item, str) and len(item) >= 5
    })


def _safe(value, secrets, depth=0):
    if depth > 8:
        return False
    if isinstance(value, str):
        if len(value) > 4096:
            return False
        decoded = unquote(value)
        return all(
            not _SECRET_TEXT.search(text)
            and scrub_log_secrets(text) == text
            and not any(secret in text for secret in secrets)
            for text in (value, decoded)
        )
    if isinstance(value, dict):
        return len(value) <= _MAX_ENTRIES and all(
            isinstance(key, str) and not _SECRET_KEY.search(key) and _safe(key, secrets, depth + 1)
            and _safe(field, secrets, depth + 1)
            for key, field in value.items()
        )
    if isinstance(value, (list, tuple)):
        return len(value) <= _MAX_ENTRIES and all(_safe(item, secrets, depth + 1) for item in value)
    return value is None or type(value) in (bool, int) or (type(value) is float and math.isfinite(value))


def _intelligence(key, value):
    default = intel_settings.DEFAULTS[key]
    if type(value) is not type(default) and not (type(default) is float and type(value) is int):
        raise ValueError("Invalid intelligence setting type.")
    return intel_settings.validate(key, value)


def _template(key, value):
    if type(value) is not str:
        raise ValueError("Invalid template type.")
    return intel_settings.validate(key, value)


def _profiles(value):
    normalized = workflow_profiles.validate_library(value)
    for name, fields in normalized.items():
        for key, field in fields.items():
            # Delivery chat IDs accept the legacy numeric representation.
            supplied = value[name][key]
            if key != "workflow_delivery_chat" and type(supplied) is not type(field):
                raise ValueError("Invalid workflow setting type.")
    return normalized


def _rule(value):
    if not isinstance(value, dict) or set(value) != {"matchers", "actions", "created_at"}:
        raise ValueError("Invalid autorule fields.")
    if type(value["created_at"]) not in (int, float) or not math.isfinite(value["created_at"]):
        raise ValueError("Invalid autorule timestamp.")
    normalized = autorule_utils._normalize_loaded_rule(value)
    if normalized is None or any(normalized[key] != value[key] for key in ("matchers", "actions")):
        raise ValueError("Invalid or noncanonical autorule.")
    return {key: normalized[key] for key in ("matchers", "actions", "created_at")}


def _rss(title, value):
    from bot.web.intake import APIError, _ALLOWED_RSS_COMMANDS, validate_public_http_url

    if (
        not isinstance(title, str) or not 1 <= len(title) <= 80
        or title != title.strip() or not title.isprintable()
        or not isinstance(value, dict) or set(value) != _RSS_KEYS
    ):
        raise ValueError("Invalid RSS rule fields.")
    try:
        link = validate_public_http_url(value["link"])
    except APIError:
        raise ValueError("Invalid RSS link.") from None
    # Query strings, fragments and token-shaped path components can carry credentials.
    parsed = urlsplit(link)
    if parsed.query or parsed.fragment or re.search(r"[A-Za-z0-9_=-]{32,}", unquote(parsed.path)):
        raise ValueError("RSS links in backups must be public, credential-free feed URLs.")
    command = value["command"]
    suffix = str(getattr(conf, "CMD_SUFFIX", "") or "").casefold()
    head = command.split()[0].casefold() if isinstance(command, str) and command.split() else ""
    if head.removesuffix(suffix) not in _ALLOWED_RSS_COMMANDS or not command.isprintable() or len(command) > 512:
        raise ValueError("Invalid RSS command.")
    for key in ("direct", "paused", "allow_rss_spam"):
        if type(value[key]) is not bool:
            raise ValueError("Invalid RSS flag.")
    chats = value["chat"]
    chat = re.compile(r"-?[0-9]{1,16}(?::[0-9]{1,16})?")
    if not isinstance(chats, list) or len(chats) > 32 or any(
        item is not None and (type(item) not in (str, int) or not chat.fullmatch(str(item)))
        for item in chats
    ):
        raise ValueError("Invalid RSS destination.")
    for key in ("inf", "exf"):
        groups = value[key]
        if not isinstance(groups, list) or len(groups) > 32 or any(
            not isinstance(group, list) or len(group) > 32 or any(
                not isinstance(term, str) or not 1 <= len(term) <= 256 or not term.isprintable() for term in group
            ) for group in groups
        ):
            raise ValueError("Invalid RSS filters.")
    return {**value, "link": link}


def validate(snapshot):
    if (
        not isinstance(snapshot, dict) or set(snapshot) != {"format", "version", *_SECTIONS}
        or snapshot["format"] != _FORMAT or type(snapshot["version"]) is not int or snapshot["version"] != 1
        or not _safe(snapshot, _secret_values()) or len(_canonical(snapshot)) > MAX_BYTES
        or any(not isinstance(snapshot[key], dict) for key in _SECTIONS if key != "autorules")
        or not isinstance(snapshot["autorules"], list)
    ):
        raise ValueError("Invalid or credential-bearing configuration backup.")
    settings = snapshot["intel_settings"]
    templates = snapshot["templates"]
    if settings.keys() - (intel_settings.DEFAULTS.keys() - {"workflow_profiles", *_TEMPLATES}) or templates.keys() - set(_TEMPLATES):
        raise ValueError("Unsupported configuration keys.")
    clean = {
        "format": _FORMAT, "version": 1,
        "intel_settings": {key: _intelligence(key, value) for key, value in settings.items()},
        "workflow_profiles": _profiles(snapshot["workflow_profiles"]),
        "templates": {key: _template(key, value) for key, value in templates.items()},
        "autorules": [_rule(rule) for rule in snapshot["autorules"]],
        "rss_rules": {title: _rss(title, row) for title, row in snapshot["rss_rules"].items()},
    }
    if not _safe(clean, _secret_values()):
        raise ValueError("Configuration backup contains credentials.")
    return clean


def read_json(raw):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("Duplicate backup key.")
        return value

    if len(raw) > MAX_BYTES:
        raise ValueError("Configuration backup is too large.")
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError, UnicodeError):
        raise ValueError("Invalid configuration JSON.") from None


def _project_rss(row):
    chat = row.get("chat")
    return {
        "link": row.get("link", ""),
        "command": row.get("command") or "/l",
        "chat": list(chat) if isinstance(chat, (tuple, list)) else [chat],
        "inf": row.get("inf") or [], "exf": row.get("exf") or [],
        "direct": bool(row.get("direct", True)), "paused": bool(row.get("paused", False)),
        "allow_rss_spam": bool(row.get("allow_rss_spam", False)),
    }


def _export_locked():
    from bot.workers.handlers.settings import snapshot_runtime_settings

    secret_values = _secret_values()
    settings = snapshot_runtime_settings()
    snapshot = {
        "format": _FORMAT, "version": 1,
        "intel_settings": {}, "workflow_profiles": {}, "templates": {},
        "autorules": [], "rss_rules": {},
    }
    removed = 0

    def insert(section, key, value, validator):
        nonlocal removed
        group = snapshot[section]
        try:
            if len(group) >= _MAX_ENTRIES or not _safe(value, secret_values) or not _safe(key, secret_values):
                raise ValueError
            normalized = validator(key, value)
        except (ValueError, TypeError, OverflowError):
            removed += 1
        else:
            if isinstance(group, list):
                group.append(normalized)
            else:
                group[key] = normalized

    for key in intel_settings.DEFAULTS.keys() - {"workflow_profiles", *_TEMPLATES}:
        insert("intel_settings", key, settings[key], _intelligence)
    for key in _TEMPLATES:
        insert("templates", key, settings[key], _template)
    for name, profile in (settings.get("workflow_profiles") or {}).items():
        insert("workflow_profiles", name, profile, lambda name, fields: _profiles({name: fields})[name])
    for rule in autorule_utils.load_autorules():
        projected = {key: rule[key] for key in ("matchers", "actions", "created_at")}
        insert("autorules", None, projected, lambda _, row: _rule(row))
    for title, feed in _bot.rss_dict.items():
        if isinstance(feed, dict):
            insert("rss_rules", title, _project_rss(feed), _rss)
    if len(_canonical(snapshot)) > MAX_BYTES - 256 or not _safe(snapshot, secret_values):
        raise ValueError("Configuration is too large or contains credentials.")
    return snapshot, removed


async def export_config():
    async with config_lock, rss_dict_lock:
        return await file_io(_export_locked)


def _diff(before, after):
    result = {name: [] for name in ("added", "changed", "unchanged", "removed")}

    def compare(left, right, prefix, replace=False):
        for key, value in sorted(right.items()):
            path = [*prefix, str(key)]
            if key not in left:
                result["added"].append(path)
            elif left[key] == value:
                result["unchanged"].append(path)
            elif isinstance(left[key], dict) and isinstance(value, dict):
                compare(left[key], value, path, replace=True)
            else:
                result["changed"].append(path)
        if replace:
            result["removed"].extend([*prefix, str(key)] for key in sorted(left.keys() - right.keys()))

    for section in _SECTIONS:
        left, right = before[section], after[section]
        if section == "autorules":
            left = dict(enumerate(left, 1))
            right = dict(enumerate(right, 1))
        compare(left, right, [section], replace=section == "autorules")
    return result


def _write_config(values, rules):
    from bot.workers.handlers import settings

    if values:
        _, ignored = settings.apply_settings_dict(values)
        if ignored or settings.save_settings_store() is False:
            raise RuntimeError("Settings persistence failed.")
    if rules is not None:
        if len(autorule_utils.save_autorules(rules)) != len(rules):
            raise RuntimeError("Autorule persistence failed.")


def _merge_rss(before, proposed):
    updated = before.copy()
    for name, value in proposed.items():
        existing = before.get(name) or {}
        if isinstance(existing, dict) and existing.get("link") == value["link"]:
            updated[name] = {**existing, **value}
        else:
            updated[name] = {**value, "last_feed": "", "last_title": "", "init_cursor_only": True}
    return updated


def _retained_config_collisions(before, snapshot):
    existing = {
        "rss_rules": _bot.rss_dict,
        "workflow_profiles": _bot.workflow_profiles or {},
        "intel_settings": intel_settings.DEFAULTS,
        "templates": dict.fromkeys(_TEMPLATES),
    }
    return {
        section: sorted((rows.keys() & snapshot[section].keys()) - before[section].keys())
        for section, rows in existing.items()
    }


async def _restore(snapshot, review):
    from bot.utils import db_utils, operations_audit
    from bot.utils.backup_utils import _config_undo
    from bot.web.intake import _resume_rss_scheduler

    async with config_lock, rss_dict_lock:
        before, _ = await file_io(_export_locked)
        # An existing name absent from the portable export may carry private
        # configuration. Preserve it rather than treating a collision as new.
        retained = _retained_config_collisions(before, snapshot)
        revision = hashlib.sha256(_canonical([before, snapshot, retained])).hexdigest()
        snapshot = {
            **snapshot,
            **{
                section: {key: value for key, value in snapshot[section].items() if key not in names}
                for section, names in retained.items() if names
            },
        }
        diff = _diff(before, snapshot)
        for section, names in retained.items():
            diff["unchanged"].extend([section, name] for name in names)
        if review is None:
            return {"review": revision, "diff": diff, "applied": False}
        if review != revision:
            raise BackupConflict("Configuration changed. Preview the import again.")
        if _bot.shutting_down:
            raise RuntimeError("Configuration restore unavailable during shutdown.")
        changes_by_section = {section for status in ("added", "changed", "removed") for section, *_ in diff[status]}
        values = {
            key: value for section in ("intel_settings", "templates") for key, value in snapshot[section].items()
            if key not in before[section] or before[section][key] != value
        }
        if "workflow_profiles" in changes_by_section:
            values["workflow_profiles"] = {**(_bot.workflow_profiles or {}), **snapshot["workflow_profiles"]}
            workflow_profiles.validate_library(values["workflow_profiles"])
        rules = None
        if "autorules" in changes_by_section:
            rules = list(snapshot["autorules"])
            # Portable rules are ordered. Keep private rules in their relative
            # positions so restoring a redacted backup cannot erase them.
            secrets = _secret_values()
            for i, row in enumerate(await file_io(autorule_utils.load_autorules)):
                projected = {key: row[key] for key in ("matchers", "actions", "created_at")}
                if not _safe(projected, secrets):
                    rules.insert(min(i, len(rules)), row)
        current_rss = _bot.rss_dict.copy()
        changed_rss = {
            name: row for name, row in snapshot["rss_rules"].items()
            if before["rss_rules"].get(name) != row
        }
        updated_rss = _merge_rss(current_rss, changed_rss)
        changes = {"settings": bool(values), "autorules": rules is not None}
        undo = await file_io(_config_undo, changes, None, None, None)
        mirrors = []
        try:
            await file_io(db_utils.buffered_config_write, mirrors, _write_config, values, rules)
            if updated_rss != current_rss:
                if await db_utils.save2db2(updated_rss, "rss") is False:
                    raise RuntimeError("RSS persistence failed.")
                _bot.rss_dict.clear()
                _bot.rss_dict.update(updated_rss)
        except BaseException:
            await file_io(undo)
            raise
        for payload, store in mirrors:
            db_utils.schedule_mongo_mirror(payload, store)
        if updated_rss != current_rss and any(not row.get("paused") for row in updated_rss.values() if isinstance(row, dict)):
            _resume_rss_scheduler()
        operations_audit.record("config_imported")
        return {"diff": diff, "applied": True}


async def restore_config(document, review=None):
    clean = await file_io(validate, document)
    return await await_worker_completion(_restore(clean, review))
