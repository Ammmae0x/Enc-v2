"""A temporary filesystem error should not discard a complete prefetch."""

from unittest.mock import Mock

import pytest

from bot.workers.downloaders import dl_helpers


def test_prefetch_can_retry_claim_after_a_temporary_move_failure(monkeypatch, tmp_path):
    manager = dl_helpers.PrefetchManager()
    task = (1, 2)
    ready = tmp_path / "cached.mkv"
    output = tmp_path / "clip.mkv"
    ready.write_bytes(b"complete file")
    manager.register_ready(task, str(ready), str(output), ready.stat().st_size)

    with monkeypatch.context() as failed:
        failed.setattr(dl_helpers.os, "replace", Mock(side_effect=OSError("move unavailable")))
        fallback = Mock(side_effect=OSError("fallback unavailable"))
        failed.setattr(dl_helpers.shutil, "copy2", fallback)
        with pytest.raises(OSError, match="move unavailable"):
            manager.claim_ready(task, str(output))
        fallback.assert_not_called()

    assert manager.has_ready(task)
    assert ready.read_bytes() == b"complete file"
    assert manager.claim_ready(task, str(output)) == str(output)
    assert not manager.has_ready(task)
    assert output.read_bytes() == b"complete file"
