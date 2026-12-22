"""Background RSS status refreshes must leave a typed subscription intact."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_rss_poll_keeps_subscription_draft():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/rss_form_poll_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )



def test_dashboard_rss_form_navigation_and_idempotent_status():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/rss_form_navigation_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
