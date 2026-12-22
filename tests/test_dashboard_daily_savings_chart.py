"""The dashboard chart can show output growth instead of hiding it as zero."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_daily_savings_chart_preserves_negative_values():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/daily_savings_chart_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
