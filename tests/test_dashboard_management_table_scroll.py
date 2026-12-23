"""Management tables should retain horizontal reading position on refresh."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("view", ["rss", "rules", "quarantine"])
def test_management_table_scroll_survives_refresh(view):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/management_table_scroll_regression.cjs"), str(root / "bot/web/app.js"), view],
        check=True,
        timeout=15,
    )
