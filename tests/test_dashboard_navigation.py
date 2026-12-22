"""View switches hide stale controls and restore per-view scroll only once."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_view_navigation_loading_retry_and_scroll():
    if not shutil.which("node"):
        pytest.skip("Node.js required for dashboard lifecycle test")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        ["node", str(root / "tests/dashboard_navigation_regression.cjs"),
         str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )
