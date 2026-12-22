"""Do not reserve disk space twice for already-generated Telegram split parts."""
import os

import pytest

from bot.config import _bot
from bot.workers.auto.pipeline import UploadJobContext, UploadPipelineManager
from bot.workers.uploaders import coordinator


GIB = 1024 ** 3


def _ctx(path, size=3 * GIB, msg=1):
    return UploadJobContext(
        queue_id=(-1001, msg), chat_id=-1001, target_chat_id=-1001,
        target_c_id=-1001, enc_id=f"-1001:{msg}", name=path.name,
        fname=path.name, out=str(path), out_size=size,
        upload_targets=("telegram",),
    )


@pytest.mark.parametrize(("invalid", "expected"), [
    (None, 0),
    ("missing_remaining", 3 * GIB),
    ("changed_source", 3 * GIB),
    ("wrong_chat", 3 * GIB),
    ("missing_completed", 0),
])
def test_stage3_reservation_counts_only_uncreated_split_parts(tmp_path, monkeypatch, invalid, expected):
    monkeypatch.setattr(_bot, "auto_split_2gb", True)
    out = tmp_path / "big.mkv"
    with out.open("wb") as stream:
        stream.truncate(3 * GIB)
    split_dir = tmp_path / "tgsplit"
    split_dir.mkdir()
    first, second = split_dir / "part1.mkv", split_dir / "part2.mkv"
    first.write_bytes(b"part one")
    second.write_bytes(b"part two")
    st = out.stat()
    fp = (st.st_size, st.st_mtime_ns)
    key = coordinator._split_state_key("job", str(out), -1002 if invalid == "wrong_chat" else -1001, file_fp=fp)
    monkeypatch.setitem(coordinator._SPLIT_UPLOAD_STATES, key, {
        "fingerprint": fp, "split_dir": str(split_dir),
        "parts": [str(first), str(second)], "completed_parts": {1: object()},
    })
    if invalid == "missing_remaining":
        second.unlink()
    elif invalid == "changed_source":
        os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    elif invalid == "missing_completed":
        first.unlink()

    manager = UploadPipelineManager()
    manager._active_ctx = _ctx(out)
    assert manager.estimated_split_scratch_bytes() == expected


def test_scratch_for_other_pending_split_is_still_reserved(tmp_path, monkeypatch):
    monkeypatch.setattr(_bot, "auto_split_2gb", True)
    active = tmp_path / "active.mkv"
    with active.open("wb") as stream:
        stream.truncate(4 * GIB)
    part = tmp_path / "ready.mkv"
    part.write_bytes(b"part")
    st = active.stat()
    fp = (st.st_size, st.st_mtime_ns)
    key = coordinator._split_state_key("job", str(active), -1001, file_fp=fp)
    monkeypatch.setitem(coordinator._SPLIT_UPLOAD_STATES, key, {
        "fingerprint": fp, "parts": [str(part)], "completed_parts": {},
    })
    manager = UploadPipelineManager()
    manager._active_ctx = _ctx(active, 4 * GIB)
    manager._queued_ctxs.append(_ctx(tmp_path / "later.mkv", 3 * GIB, msg=2))
    assert manager.estimated_split_scratch_bytes() == 3 * GIB
