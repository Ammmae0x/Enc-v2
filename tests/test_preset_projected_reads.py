"""Read the selected preset or selector names without building unused summaries."""
import json

from bot.utils import preset_utils as presets
from bot.web import api


async def test_preset_projected_reads_preserve_catalog_semantics(tmp_path, monkeypatch):
    path = str(tmp_path / "presets.json")
    one = 'ffmpeg -i "{}" -c:v libx265 -crf 21 "{}"'
    two = 'ffmpeg -i "{}" -c:v libx264 -crf 24 "{}"'
    with open(path, "w", encoding="utf-8") as fd:
        json.dump({"presets": {"own": {"command": one, "updated_at": 42},
                               "anime10": {"command": two, "updated_at": 7},
                               "legacy": two},
                   "deleted_builtins": ["anime10", "svtav1"]}, fd)
    monkeypatch.setattr(presets, "PRESETS_FILE", path)
    summarize = presets.summarize_preset_command
    calls = []

    def counted(cmd):
        calls.append(cmd)
        return summarize(cmd)

    monkeypatch.setattr(presets, "summarize_preset_command", counted)
    catalog = presets.load_presets()
    calls.clear()
    assert presets.get_preset("OWN") == catalog["own"]
    assert calls == [one]
    calls.clear()
    assert presets.get_preset("anime10") == catalog["anime10"]
    assert calls == [two]
    calls.clear()
    assert presets.get_preset("svtav1") is None
    assert not calls
    assert presets.list_preset_names() == list(catalog)
    assert not calls
    assert (await api.snapshot("/api/queue", {}))["presets"] == list(catalog)
    assert not calls
    # Changes are visible on the next read (no stale catalog cache).
    assert presets.delete_preset("own", path=path)
    assert presets.get_preset("own", path=path) is None
    assert "own" not in presets.list_preset_names(path=path)
