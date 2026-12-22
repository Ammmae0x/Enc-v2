"""A queue configuration dialog should survive unrelated queue changes."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_queue_configure_reads_current_revision_without_overwriting_edits():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard interaction test")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/queue_configure_revision_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
