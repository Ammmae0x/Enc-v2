"""Browser-local display privacy never alters job controls or model settings."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_privacy_projection_and_persistence():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    root = Path(__file__).resolve().parents[1]
    subprocess.run([node, str(root / "tests/dashboard_privacy_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=15)
