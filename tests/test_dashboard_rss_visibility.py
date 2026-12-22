"""Resume an interrupted RSS completion poll when the Dashboard becomes visible."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_rss_completion_poll_resumes_on_visibility():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard lifecycle test")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/rss_visibility_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
