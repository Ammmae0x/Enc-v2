from pathlib import Path
import shutil
import subprocess

import pytest


def test_nsfw_runtime_check_ui_preserves_unsaved_drafts():
    if not shutil.which("node"):
        pytest.skip("Node.js required")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(["node", str(root / "tests/nsfw_runtime_check_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=10)
