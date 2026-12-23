"""The queue inspector must recover after a stalled network read."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_queue_inspect_deadline_and_stale_request_recovery():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_inspect_deadline_regression.cjs"),
         str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
