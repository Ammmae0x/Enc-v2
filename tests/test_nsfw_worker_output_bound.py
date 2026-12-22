"""A failed model helper cannot buffer an unlimited response in the parent."""
import os

import pytest

from bot.utils import nsfw_visual


@pytest.mark.skipif(os.name != "posix", reason="Linux subprocess groups")
@pytest.mark.parametrize("operation", ["scan", "cache"])
async def test_worker_is_stopped_before_oversized_stdout_finishes(monkeypatch, tmp_path, operation):
    marker = tmp_path / "completed"
    script = tmp_path / "oversized-worker.py"
    script.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "for _ in range(2048):\n"
        "    os.write(1, b'x'*4096)\n"
        f"Path({str(marker)!r}).touch()\n"
    )
    monkeypatch.setattr(nsfw_visual, "_WORKER", script)
    monkeypatch.setattr(nsfw_visual, "_headroom", lambda _: True)
    if operation == "scan":
        assert await nsfw_visual._run_worker("synthetic", [0.5], 384) is None
    else:
        assert await nsfw_visual._prepare_model_cache("balanced", timeout=10) is False
    assert not marker.exists(), "an oversized response must stop the subprocess before buffering all its output"
