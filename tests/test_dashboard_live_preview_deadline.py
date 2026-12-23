"""Mobile preview requests and image decoding must not occupy a slot forever."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_live_preview_deadline_and_cancel_cleanup():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/live_preview_deadline_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )


def test_live_preview_refresh_mode_and_frame_age():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/live_preview_controls_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )
