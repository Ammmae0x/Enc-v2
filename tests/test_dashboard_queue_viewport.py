"""Exercise the real Queue renderer with a phone-width DOM model."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_queue_refresh_preserves_scroll_and_live_actions():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/queue_viewport_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
