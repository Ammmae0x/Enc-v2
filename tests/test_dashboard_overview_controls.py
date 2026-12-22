"""Live Overview updates must keep native controls mounted."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_overview_keeps_poll_controls_mounted():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_overview_controls_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
