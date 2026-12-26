"""Read-only preset projections use fresh identity without re-reading JSON on each poll."""
import json
import os

from bot.utils import preset_utils as presets


def _write(path, name, command, deleted=()):
    path.write_text(json.dumps({"presets": {name: command}, "deleted_builtins": list(deleted)}))


def test_projected_reads_share_exact_identity_cache(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    cmd = 'ffmpeg -i "{}" -c:v libx264 "{}"'
    _write(path, "first", cmd)
    calls = []
    original = presets.json.load

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(presets.json, "load", counted)
    names = presets.list_preset_names(path=str(path))
    names.append("not-in-store")
    for _ in range(10):
        assert "first" in presets.list_preset_names(str(path))
        assert "not-in-store" not in presets.list_preset_names(str(path))
        assert presets.find_matching_preset_name(cmd, str(path)) == "first"
    assert len(calls) == 1
    previous = path.stat()
    replacement = tmp_path / "replacement"
    _write(replacement, "other", cmd)
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    os.replace(replacement, path)
    assert "first" not in presets.list_preset_names(str(path))
    assert presets.find_matching_preset_name(cmd, str(path)) == "other"
    assert len(calls) == 2


def test_transient_projection_read_failure_is_not_cached(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    cmd = 'ffmpeg -i "{}" -c:v libx264 "{}"'
    _write(path, "custom", cmd)
    original = presets.json.load

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(presets.json, "load", original)
        raise OSError("temporary read error")

    monkeypatch.setattr(presets.json, "load", fail_once)
    assert "custom" not in presets.list_preset_names(str(path))
    assert presets.find_matching_preset_name(cmd, str(path)) == "custom"


def test_projected_name_cache_sees_same_length_in_place_edit_and_delete(tmp_path):
    path = tmp_path / "presets.json"
    cmd = 'ffmpeg -i "{}" -c:v libx264 "{}"'
    _write(path, "first", cmd, ["fast720"])
    assert presets.find_matching_preset_name(cmd, str(path)) == "first"
    assert "fast720" not in presets.list_preset_names(str(path))
    old = path.stat()
    _write(path, "other", cmd, ["fast720"])
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert presets.find_matching_preset_name(cmd, str(path)) == "other"
    path.unlink()
    assert "fast720" in presets.list_preset_names(str(path))
    assert presets.find_matching_preset_name(cmd, str(path)) is None


def test_execution_and_large_catalog_reads_never_reuse_display_cache(tmp_path, monkeypatch):
    path = tmp_path / "presets.json"
    cmd = 'ffmpeg -i "{}" -c:v libx264 "{}"'
    _write(path, "custom", cmd)
    assert presets.find_matching_preset_name(cmd, str(path)) == "custom"
    calls = []
    original = presets.json.load

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(presets.json, "load", counted)
    assert presets.get_preset("custom", str(path))["command"] == cmd
    assert calls == [1]
    monkeypatch.setattr(presets, "_PROJECTION_CACHE_MAX_BYTES", 1)
    assert "custom" in presets.list_preset_names(str(path))
    assert "custom" in presets.list_preset_names(str(path))
    assert calls == [1, 1, 1]
