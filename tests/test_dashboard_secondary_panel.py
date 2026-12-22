"""Optional dashboard panels must not block History playback or live logs."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize("script", [
    "dashboard_secondary_panel_regression.cjs",
    "audit_phase4_dashboard.cjs",
])
def test_independent_dashboard_secondary_panels(script):
    if not shutil.which("node"):
        pytest.skip("Node.js required for dashboard lifecycle test")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        ["node", str(root / "tests" / script), str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )
