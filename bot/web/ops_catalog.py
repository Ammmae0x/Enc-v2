"""Implementation for ops catalog."""

from __future__ import annotations

from datetime import datetime

from . import ops as facade


def presets_snapshot(records: list[dict[str, facade.Any]]) -> dict[str, facade.Any]:
    loaded = facade.preset_utils.load_presets()
    bench_items = facade.benchmarks(records)
    bench_by_name = {row["preset"]: row for row in bench_items}
    active = facade.active_preset_info(loaded)
    active_cmd = active["command"]
    catalog = [
        {
            "name": name,
            "command": entry["command"],
            "description": entry.get("description", ""),
            "summary": entry["summary"],
            "builtin": bool(entry.get("builtin")),
            "custom": bool(entry.get("custom")),
            "active": bool(active_cmd and entry["command"].strip() == active_cmd),
            "metrics": bench_by_name.get(name),
        }
        for name, entry in loaded.items()
    ]
    return {
        "presets": list(loaded),
        "items": bench_items,
        "active": active,
        "catalog": catalog,
    }


async def preset_action(action: str, data: dict[str, facade.Any]) -> dict[str, facade.Any]:
    if action == "activate":
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise facade.APIError("Preset name is required", 400)
        try:
            entry = await facade.preset_utils.activate_preset(name)
        except KeyError as exc:
            raise facade.APIError(str(exc), 404) from None
        return {"ok": True, "preset": entry}

    if action == "save":
        name = data.get("name")
        command = data.get("command")
        description = data.get("description")
        if description is None:
            description = ""
        if (
            not isinstance(name, str)
            or not isinstance(command, str)
            or not isinstance(description, str)
            or not command.strip()
        ):
            raise facade.APIError("Preset name and FFmpeg command are required", 400)
        try:
            norm_name = facade.preset_utils.normalize_preset_name(name)
        except ValueError as exc:
            raise facade.APIError(str(exc), 400) from None
        from bot.workers.encoders.encode import sanitize_ffmpeg_template

        norm_cmd = sanitize_ffmpeg_template(command)
        ok, _elapsed, detail = await facade.preset_utils.validate_ffmpeg_template(norm_cmd)
        if not ok:
            raise facade.APIError(detail, 400)
        try:
            entry = await facade.backup_utils.change_config(
                "presets", facade.preset_utils.save_preset, norm_name, norm_cmd, description=description.strip()
            )
        except ValueError as exc:
            raise facade.APIError(str(exc), 400) from None
        return {"ok": True, "preset": entry, "validation": detail, "durability": facade.db_utils.mongo_mirror_status("presets")}

    if action == "delete":
        if data.get("confirm") is not True:
            raise facade.APIError("Confirmation required", 400)
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise facade.APIError("Preset name is required", 400)
        try:
            norm_name = facade.preset_utils.normalize_preset_name(name)
        except ValueError as exc:
            raise facade.APIError(str(exc), 400) from None
        def delete():
            if not facade.preset_utils.delete_preset(norm_name):
                raise facade.APIError(f"Preset {norm_name!r} not found", 404)

        await facade.backup_utils.change_config("presets", delete)
        return {"ok": True, "name": norm_name, "durability": facade.db_utils.mongo_mirror_status("presets")}

    raise facade.web.HTTPNotFound()


def autorules_snapshot() -> dict[str, facade.Any]:
    rules = facade.autorule_utils.load_autorules()
    return {
        "revision": facade.autorule_utils.autorule_revision(rules),
        "total": len(rules),
        "items": [
            {
                "index": idx,
                "summary": facade.autorule_utils.format_rule_summary(rule),
                "raw": rule.get("raw") or facade.autorule_utils.format_rule_summary(rule),
                "matchers": rule.get("matchers") or {},
                "actions": rule.get("actions") or {},
                "needs_probe": facade.autorule_utils.rule_has_probe_matchers(rule),
                "created_at": rule.get("created_at"),
            }
            for idx, rule in enumerate(rules, start=1)
        ],
    }


def autorule_action(action: str, data: dict[str, facade.Any]) -> dict[str, facade.Any]:
    if action == "add":
        spec = data.get("spec")
        if not isinstance(spec, str) or not spec.strip():
            raise facade.APIError("Rule specification is required", 400)
        try:
            idx, rule = facade.autorule_utils.add_autorule(spec)
        except ValueError as exc:
            raise facade.APIError(str(exc), 400) from None
        return {
            "ok": True,
            "index": idx,
            "summary": facade.autorule_utils.format_rule_summary(rule),
            "needs_probe": facade.autorule_utils.rule_has_probe_matchers(rule),
        }

    if action == "delete":
        if data.get("confirm") is not True:
            raise facade.APIError("Confirmation required", 400)
        raw_idx = data.get("index")
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 1:
            raise facade.APIError("Valid 1-based rule index is required", 400)
        expected_revision = data.get("revision")
        if "revision" in data and (not isinstance(expected_revision, str) or not expected_revision):
            raise facade.APIError("Valid autorule revision is required", 400)
        try:
            removed = facade.autorule_utils.delete_autorule(raw_idx, expected_revision=expected_revision)
        except facade.autorule_utils.AutoruleRevisionConflict as exc:
            raise facade.APIError(str(exc), 409) from None
        except IndexError as exc:
            raise facade.APIError(str(exc), 404) from None
        return {
            "ok": True,
            "removed": facade.autorule_utils.format_rule_summary(removed),
        }

    raise facade.web.HTTPNotFound()


def quarantine_snapshot() -> dict[str, facade.Any]:
    from bot.workers.auto.transcode_retry import (
        _failed_record_timestamp,
        failure_playbook,
        is_source_access_blocked,
    )

    held = facade.quarantine_utils.held_rows()
    items = []
    for k, v in held.items():
        rec = v["record"]
        grp = facade.quarantine_utils.error_group(rec)
        timestamp = _failed_record_timestamp(rec.get("timestamp"))
        if timestamp is None:
            legacy = rec.get("failed_at")
            timestamp = _failed_record_timestamp(legacy)
            if timestamp is None and isinstance(legacy, str) and len(legacy) <= 64:
                try:
                    datetime.fromisoformat(legacy)
                except ValueError:
                    pass
                else:
                    timestamp = legacy
        items.append(
            {
                "id": k,
                "name": rec["name"],
                "count": v["count"],
                "reason": grp,
                "error_group": grp,
                **failure_playbook(rec),
                "source_access_blocked": is_source_access_blocked(rec),
                "error_message": str(rec.get("reason") or "")[:300],
                "err_type": rec.get("err_type"),
                "timestamp": timestamp,
            }
        )
    return {"revision": facade.quarantine_utils.revision(held), "items": items}


async def quarantine_action(action: str, data: dict[str, facade.Any]) -> dict[str, facade.Any]:
    held = facade.quarantine_utils.held_rows()
    rev = facade.quarantine_utils.revision(held)
    if action in ("replay_all", "clear_all"):
        if data.get("confirm") is not True:
            raise facade.web.HTTPBadRequest()
        if data.get("revision") != rev or not held:
            raise facade.web.HTTPConflict()
        args = (
            ["replay", "all"]
            if action == "replay_all"
            else ["quarantine", "clear", "all", "confirm"]
        )
        result = await facade.quarantine_utils.command(args)
        if str(result).startswith("Queue save failed"):
            raise facade.APIError(result, 503)
        return {"ok": True, "message": result}

    if action not in ("replay", "clear"):
        raise facade.web.HTTPNotFound()

    target = data.get("id")
    if data.get("revision") != rev or target not in held:
        raise facade.web.HTTPConflict()
    if action == "clear" and data.get("confirm") is not True:
        raise facade.web.HTTPBadRequest()
    if action == "replay":
        from bot.workers.auto.transcode_retry import is_source_access_blocked

        if is_source_access_blocked(held[target]["record"]):
            raise facade.APIError(
                "Source access required; record retained. Add an authorized public replacement or local file.",
                409,
            )
    args = (
        ["replay", target]
        if action == "replay"
        else ["quarantine", "clear", target]
    )
    result = await facade.quarantine_utils.command(args)
    if str(result).startswith("Queue save failed"):
        raise facade.APIError(result, 503)
    if target in facade.quarantine_utils.held_rows():
        raise facade.web.HTTPConflict()
    return {"message": result}
