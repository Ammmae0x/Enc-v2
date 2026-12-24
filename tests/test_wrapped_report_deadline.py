"""Prevent a hung report image from leaving Wrapped stuck indefinitely."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_wrapped_image_request_deadline():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for Wrapped renderer regression")
    subprocess.run([node, str(Path(__file__).with_name("wrapped_report_deadline.cjs"))],
                   check=True, timeout=15)
