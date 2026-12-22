"""The overview only needs the active command's summary and matching name."""
import json

from bot.utils import preset_utils
from bot.web import ops


def test_active_preset_matches_without_summarizing_unrelated_commands(tmp_path, monkeypatch):
    path = str(tmp_path / "presets.json")
    active = 'ffmpeg -i "{}" -c:v libx265 -crf 21 "{}"'
    other = 'ffmpeg -i "{}" -c:v libx264 -crf 24 "{}"'
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"presets": {"zzz": {"command": active}, "aaa": {"command": active},
                               "anime10": {"command": other}, "unused": {"command": other}},
                   "deleted_builtins": ["anime10", "svtav1"]}, f)
    monkeypatch.setattr(preset_utils, "PRESETS_FILE", path)
    monkeypatch.setattr(preset_utils, "get_active_ffmpeg_command", lambda: active)
    count = []
    original = preset_utils.summarize_preset_command

    def summary(cmd):
        count.append(cmd)
        return original(cmd)

    monkeypatch.setattr(preset_utils, "summarize_preset_command", summary)
    assert ops.active_preset_info() == {"name": "aaa", "command": active, "summary": "libx265 | crf=21"}
    assert count == [active]
    # Catalog ordering and the freshest custom/deleted entries are preserved.
    assert preset_utils.delete_preset("aaa", path=path)
    assert ops.active_preset_info()["name"] == "zzz"
    monkeypatch.setattr(preset_utils, "get_active_ffmpeg_command", lambda: other)
    assert ops.active_preset_info()["name"] == "anime10"
    monkeypatch.setattr(preset_utils, "get_active_ffmpeg_command",
                        lambda: preset_utils.BUILTIN_PRESETS["svtav1"]["command"])
    assert ops.active_preset_info()["name"] is None


def test_active_preset_uses_supplied_catalog_without_a_second_read(monkeypatch):
    command = 'ffmpeg -i "{}" -c:v libx264 "{}"'
    monkeypatch.setattr(preset_utils, "get_active_ffmpeg_command", lambda: command)
    def never(*args, **kwargs):
        raise AssertionError("unexpected catalog read")
    monkeypatch.setattr(preset_utils, "load_presets", never)
    assert ops.active_preset_info({"supplied": {"command": command}})["name"] == "supplied"
