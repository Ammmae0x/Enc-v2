"""Live log refreshes must respect the disabled auto-scroll option."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_paused_log_viewport_tracks_retained_entry():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/ops_log_scroll_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
