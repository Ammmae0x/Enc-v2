"""Settings mutations must keep drafts on failure and prevent concurrent edits."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_settings_save_keeps_pending_edits_on_failure():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/settings_save_draft_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )


def test_dashboard_settings_search_matches_visible_labels_and_categories():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for dashboard renderer tests")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/settings_search_visible_labels_regression.cjs"), str(root / "bot/web/app.js")],
        check=True,
        timeout=15,
    )
