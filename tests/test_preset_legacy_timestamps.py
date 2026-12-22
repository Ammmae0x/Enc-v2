"""Descriptive legacy metadata must not disable an otherwise valid preset."""
import json

import pytest

from bot.utils import preset_utils
from bot.web import api


COMMAND = 'ffmpeg -i "{}" -c:v libx265 -crf 28 "{}"'


@pytest.mark.parametrize("stamp", ["invalid", [], {}, "nan", "inf", -1, 10**500, True, None])
async def test_invalid_preset_timestamp_preserves_catalog(tmp_path, monkeypatch, stamp):
    path = str(tmp_path / "presets.json")
    with open(path, "w", encoding="utf-8") as fd:
        json.dump({"presets": {
            "own": {"command": COMMAND, "updated_at": stamp},
            "other": {"command": COMMAND, "updated_at": "42.5"},
        }, "deleted_builtins": ["anime10"]}, fd)
    monkeypatch.setattr(preset_utils, "PRESETS_FILE", path)
    presets = preset_utils.load_presets()
    assert presets["own"]["command"] == COMMAND
    assert presets["own"]["updated_at"] == 0.0
    assert presets["other"]["updated_at"] == 42.5
    assert "anime10" not in presets
    assert (await api.snapshot("/api/queue", {}))["presets"] == list(presets)
    saved = preset_utils.save_preset("new", COMMAND, path=path)
    assert saved["updated_at"] > 0
    assert preset_utils.get_preset("own", path=path)["command"] == COMMAND
