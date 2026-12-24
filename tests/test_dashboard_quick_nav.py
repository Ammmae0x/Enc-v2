"""Quick navigation uses the existing section catalog and native dialog behavior."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_quick_navigation_keyboard_and_focus():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard quick navigation")
    script = Path(__file__).with_name("dashboard_quick_nav_regression.cjs")
    subprocess.run([node, str(script)], check=True, timeout=15)
