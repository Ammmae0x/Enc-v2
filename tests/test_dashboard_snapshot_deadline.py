"""A hung read snapshot must not leave the dashboard permanently stale."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_snapshot_deadline_and_recovery():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_snapshot_deadline_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )
