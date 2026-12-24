"""Theme preferences and palette contrast are testable without a live dashboard."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_theme_cycle_persistence_and_palette():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard theme tests")
    test = Path(__file__).with_name("dashboard_theme_regression.cjs")
    subprocess.run([node, str(test)], check=True, timeout=15)
