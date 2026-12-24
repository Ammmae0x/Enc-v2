"""The real Composer renderer coalesces planner requests and ignores old results."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_studio_composer_request_lifecycle():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required")
    subprocess.run(
        [node, str(Path(__file__).with_name("studio_composer_requests.cjs"))],
        check=True, timeout=10,
    )
