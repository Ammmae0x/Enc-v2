"""Verify dashboard Media OS entrypoints and the ordinary workflow simulator."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_media_os_workflow_dashboard_entrypoints():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required")
    subprocess.run(
        [node, str(Path(__file__).with_name("workflow_media_os_entrypoints.cjs"))],
        check=True, timeout=10,
    )
