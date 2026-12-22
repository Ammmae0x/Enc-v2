import json
import shutil
import subprocess
from pathlib import Path

import pytest

from bot.utils import autorule_utils as ar
from bot.web import ops


def test_stale_dashboard_rule_delete_does_not_remove_successor(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "AUTORULES_FILE", str(tmp_path / "autorules.json"))
    ar.add_autorule("re:first -> preset=fast720")
    ar.add_autorule("re:second -> preset=fast720")
    displayed = ops.autorules_snapshot()
    ar.delete_autorule(1)
    # Older confirmation for first must not delete second.
    with pytest.raises(ops.APIError) as exc:
        ops.autorule_action("delete", {"index": 1, "confirm": True, "revision": displayed["revision"]})
    assert exc.value.status == 409
    fresh = ops.autorules_snapshot()
    assert fresh["total"] == 1 and "second" in fresh["items"][0]["summary"]
    assert ops.autorule_action("delete", {"index": 1, "confirm": True, "revision": fresh["revision"]})["ok"]
    assert not ar.load_autorules()


def test_legacy_rule_revision_stable_and_valid(tmp_path, monkeypatch):
    path = tmp_path / "autorules.json"
    path.write_text(json.dumps(["re:first -> preset=fast720", {"raw": "re:second -> preset=fast720", "created_at": "bad"}]))
    monkeypatch.setattr(ar, "AUTORULES_FILE", str(path))
    monkeypatch.setattr(ar.time, "time", lambda: 1234.0)
    first = ops.autorules_snapshot()
    monkeypatch.setattr(ar.time, "time", lambda: 5678.0)
    second = ops.autorules_snapshot()
    assert first["revision"] == second["revision"]
    assert first["total"] == 2
    assert [item["created_at"] for item in second["items"]] == [0.0, 0.0]
    assert ops.autorule_action("delete", {"index": 2, "confirm": True, "revision": first["revision"]})["ok"]
    assert "first" in ops.autorules_snapshot()["items"][0]["summary"]


def test_dashboard_delete_captures_displayed_revision():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run([node, str(root / "tests/autorule_revision_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=15)


def test_autorule_form_survives_poll_navigation_and_failed_submission():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run([node, str(root / "tests/autorule_form_refresh_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=15)
