"""Comparison failures must be visible and recoverable rather than look absent."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_comparison_load_and_decode_recovery():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_compare_recovery_regression.cjs"),
         str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
