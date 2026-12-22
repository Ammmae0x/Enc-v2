"""History is legible as labeled cards on phones while preserving the desktop table."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_history_mobile_cards_keep_metrics_and_media_controls():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/history_mobile_cards_regression.cjs"),
         str(root / "bot/web/app.js"), str(root / "bot/web/app.css")],
        check=True,
        timeout=15,
    )
