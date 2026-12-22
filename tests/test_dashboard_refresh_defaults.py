"""A missing dashboard refresh preference must not turn off auto-refresh."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_refresh_defaults_preserve_explicit_off_only():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_refresh_defaults.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
