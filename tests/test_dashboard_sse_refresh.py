"""Exercise real polling/streaming lifecycle code without a network."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_fresh_sse_avoids_duplicate_rest_and_stale_repaint():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard lifecycle test")
    root = Path(__file__).resolve().parents[1]
    subprocess.run([node, str(root / "tests/dashboard_sse_refresh_regression.cjs"),
                    str(root / "bot/web/app.js")], check=True, timeout=15)
