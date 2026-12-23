"""Local exported-media preview does not fetch or enqueue a remote list."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_exported_media_list_parser():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required for dashboard parser test")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_exported_media_list_regression.cjs"), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )
