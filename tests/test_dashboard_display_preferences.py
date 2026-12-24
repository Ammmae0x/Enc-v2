"""Browser-only display preferences never alter runtime settings or queue state."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_display_preferences():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard display preference tests")
    script = Path(__file__).with_name("dashboard_display_preferences_regression.cjs")
    subprocess.run([node, str(script)], check=True, timeout=15)
