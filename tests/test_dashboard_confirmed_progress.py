"""Smooth dashboard rendering must never predict beyond confirmed progress."""
import shutil
import subprocess
from pathlib import Path

import pytest

from bot.web import progress


def test_confirmed_progress_motion():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, str(root / "tests/dashboard_confirmed_progress_regression.cjs"),
         str(root / "bot/web/app.js")],
        check=True, timeout=15,
    )


def test_transfer_continuity_token_is_owner_bound_and_opaque(monkeypatch):
    monkeypatch.setattr(progress.conf, "WEB_DASHBOARD_ENABLED", True)
    monkeypatch.setattr(progress, "_samples", {})
    owner = progress.TransferSlot()
    other = progress.TransferSlot()
    # The string is only a local synthetic fixture, never a public identity.
    name = "test-private-staging/clip.mkv"
    progress.transfer("upload", name, 1, 20, start=10, slot=owner)
    first = progress.latest("upload", slot=owner)["progress_token"]
    progress.transfer("upload", name, 2, 20, start=10, slot=owner)
    assert progress.latest("upload", slot=owner)["progress_token"] == first
    assert len(first) == 32 and all(c in "0123456789abcdef" for c in first)
    assert name not in first
    progress.transfer("upload", name, 3, 20, start=10, slot=other)
    assert progress.latest("upload", slot=other)["progress_token"] != first
    # A new part or retry must not interpolate from the previous generation.
    progress.transfer("upload", name, 1, 20, start=11, slot=owner)
    second = progress.latest("upload", slot=owner)["progress_token"]
    assert second != first
    progress.transfer("upload", name, 20, 20, start=11, slot=owner)
    progress.transfer("upload", name, 1, 20, start=11, slot=owner)
    assert progress.latest("upload", slot=owner)["progress_token"] != second
    progress.transfer("upload", name, 1, 20)
    assert "progress_token" not in progress.latest("upload")
