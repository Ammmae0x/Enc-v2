"""The Presets editor retains its draft through navigation and failed saves."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_preset_editor_keeps_draft_focus_and_save_state():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/preset_editor_draft_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )
