"""Dashboard formatting preserves the difference between missing and measured values."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_numeric_formatters():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_numeric_formatters_regression.cjs"),
         str(root / "bot/web/js/ui.js")],
        check=True, timeout=15,
    )
