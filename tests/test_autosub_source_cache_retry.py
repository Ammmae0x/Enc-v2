"""File-cache advice is a best-effort recovery, never a memory admission credit."""
import json
import os
from unittest.mock import AsyncMock, patch

import pytest

from bot.utils import autosub_utils as a

LOW = (1, "", "Transcription failed: Insufficient container memory headroom (available 200.0 MiB; required 512.0 MiB)")


@pytest.mark.parametrize("model_profile, initial_low, expect_advice", [
    ("standard", True, False), ("low_ram", False, False),
    ("low_ram", True, True), ("ultra_low_ram", True, True),
])
async def test_cache_advice_only_on_explicit_low_memory_failed_admission(tmp_path, monkeypatch, model_profile, initial_low, expect_advice):
    source = tmp_path / "neutral.wav"
    source.write_bytes(b"local neutral data")
    dest = tmp_path / "out"
    dest.mkdir()
    monkeypatch.setenv("AUTOSUB_MODEL", "/model")
    monkeypatch.setenv("AUTOSUB_LOW_RAM_MODEL", "/tiny")
    monkeypatch.setenv("AUTOSUB_ULTRA_MODEL", "/ultra")
    monkeypatch.setenv("AUTOSUB_ULTRA_WHISPER_CLI", "/cli")
    monkeypatch.setenv("AUTOSUB_ULTRA_VAD_MODEL", "/vad")
    monkeypatch.setenv("AUTOSUB_MEMORY_MIB", "384")
    events = []
    async def run(argv, **kwargs):
        events.append("preflight" if "--preflight" in argv else "run")
        if "--preflight" in argv:
            if initial_low and len(events) == 1:
                return LOW
            return 0, json.dumps({"status": "preflight_passed", "wall_timeout_seconds": 90}), ""
        (dest / "neutral.srt").write_text("test")
        return 0, "", ""
    def advise(path):
        assert path == str(source)
        events.append("advice")
        return True
    runner = AsyncMock(side_effect=run)
    with patch.object(a, "run_subprocess_exec", runner), patch.object(
        a, "_advise_source_cache", side_effect=advise
    ) as cache, patch("bot.utils.telemetry.reclaim_memory", return_value={}):
        srt, cleanup = await a.generate_auto_sub_srt(str(source), model_profile=model_profile, out_dir=str(dest))
    assert bool(srt) and cleanup is None
    assert cache.call_count == int(expect_advice)
    if expect_advice:
        assert events == ["preflight", "advice", "preflight", "run"]
    if initial_low:
        assert runner.await_args_list[0].args[0] == runner.await_args_list[1].args[0]
    assert source.read_bytes() == b"local neutral data"


@pytest.mark.skipif(not hasattr(os, "posix_fadvise"), reason="POSIX cache advice unavailable")
def test_cache_advice_does_not_read_or_modify_regular_file(tmp_path):
    source = tmp_path / "neutral.wav"
    source.write_bytes(b"test")
    with patch.object(a.os, "posix_fadvise") as advise:
        assert a._advise_source_cache(str(source))
    assert advise.call_args.args[1:] == (0, 0, os.POSIX_FADV_DONTNEED)
    assert source.read_bytes() == b"test"
    with patch.object(a.os, "posix_fadvise", side_effect=OSError("unsupported")):
        assert not a._advise_source_cache(str(source))


@pytest.mark.skipif(not hasattr(os, "posix_fadvise"), reason="POSIX cache advice unavailable")
def test_cache_advice_skips_nonregular_and_symlinks(tmp_path):
    source = tmp_path / "neutral.wav"
    source.write_bytes(b"test")
    target = tmp_path / "link"
    target.symlink_to(source)
    with patch.object(a.os, "posix_fadvise") as advise:
        assert not a._advise_source_cache(str(tmp_path))
        if hasattr(os, "O_NOFOLLOW"):
            assert not a._advise_source_cache(str(target))
        assert not a._advise_source_cache(str(tmp_path / "missing"))
    advise.assert_not_called()
