"""Only the final sample needs faststart; intermediate media need not survive upload."""
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import sample_utils


@pytest.mark.parametrize("segments", [1, 3])
async def test_montage_faststart_only_final_and_releases_successful_scratch(monkeypatch, tmp_path, segments):
    work = tmp_path / "work"
    work.mkdir()
    unrelated = work / "keep.txt"
    unrelated.write_text("keep")
    src = tmp_path / "source.mp4"
    src.write_bytes(b"original")
    calls = []

    async def encode(argv, **kwargs):
        calls.append(argv)
        if "concat" in argv:
            assert len(list(work.glob("seg_*.mp4"))) == segments
        Path(argv[-1]).write_bytes(b"simulated output")
        return 0, "", ""

    meta = {"duration": 120, "width": 1920, "height": 1080, "has_audio": False}
    opts = sample_utils.SampleOptions(total_duration=12, segments=segments, stamp=False)
    monkeypatch.setattr(sample_utils, "run_subprocess_exec", encode)
    result, planned, _ = await sample_utils.generate_sample_montage(str(src), str(work), opts, prefetched_meta=meta)
    assert len(planned) == segments
    assert Path(result).read_bytes() == b"simulated output"
    assert src.read_bytes() == b"original"
    assert unrelated.read_text() == "keep"
    assert not list(work.glob("seg_*.mp4"))
    assert not (work / "concat.txt").exists()
    assert "+faststart" in calls[-1]
    assert all("+faststart" not in argv for argv in calls[:-1])


async def test_failed_sample_concat_keeps_scratch_for_caller_cleanup(monkeypatch, tmp_path):
    work = tmp_path / "work"
    src = tmp_path / "source.mp4"
    src.write_bytes(b"original")
    def side_effect(argv, **kwargs):
        if "concat" in argv:
            return 1, "", "fixture failure"
        Path(argv[-1]).write_bytes(b"simulated clip")
        return 0, "", ""
    monkeypatch.setattr(sample_utils, "run_subprocess_exec", AsyncMock(side_effect=side_effect))
    meta = {"duration": 120, "width": 1920, "height": 1080, "has_audio": False}
    opts = sample_utils.SampleOptions(total_duration=12, segments=3, stamp=False)
    with pytest.raises(RuntimeError, match="Sample concat failed"):
        await sample_utils.generate_sample_montage(str(src), str(work), opts, prefetched_meta=meta)
    assert len(list(work.glob("seg_*.mp4"))) == 3
    assert src.read_bytes() == b"original"


@pytest.mark.parametrize("segments,packaging", [
    (1, "copy"), (1, "aac"), (1, "mkv"),
    (3, "copy"), (3, "aac"), (3, "mkv"),
])
async def test_fast_montage_releases_scratch_after_success(monkeypatch, tmp_path, segments, packaging):
    work = tmp_path / "work"
    work.mkdir()
    src = tmp_path / "source.mp4"
    src.write_bytes(b"original")
    unrelated = work / "keep.txt"
    unrelated.write_text("keep")

    async def encode(argv, **kwargs):
        dest = Path(argv[-1])
        if dest.name.startswith("seg_"):
            dest.write_bytes(b"simulated clip")
            return 0, "", ""
        assert len(list(work.glob("seg_*.mkv"))) == segments
        if dest.suffix == ".mp4" and (packaging == "mkv" or packaging == "aac" and "aac" not in argv):
            return 1, "", "simulated unsupported mux"
        dest.write_bytes(b"finished montage")
        return 0, "", ""

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", encode)
    opts = sample_utils.SampleOptions(total_duration=12, segments=segments, stamp=False, fast=True)
    meta = {"duration": 120, "width": 1920, "height": 1080, "has_audio": True}
    result, planned, _ = await sample_utils.generate_sample_montage(str(src), str(work), opts, prefetched_meta=meta)
    assert len(planned) == segments
    assert Path(result).suffix == (".mkv" if packaging == "mkv" else ".mp4")
    assert Path(result).read_bytes() == (b"simulated clip" if packaging == "mkv" and segments == 1 else b"finished montage")
    assert src.read_bytes() == b"original"
    assert unrelated.read_text() == "keep"
    assert not list(work.glob("seg_*.mkv"))
    assert not (work / "concat.txt").exists()


async def test_fast_montage_failure_preserves_scratch(monkeypatch, tmp_path):
    work = tmp_path / "work"
    src = tmp_path / "source.mp4"
    src.write_bytes(b"original")

    async def encode(argv, **kwargs):
        dest = Path(argv[-1])
        if dest.name.startswith("seg_"):
            dest.write_bytes(b"simulated clip")
            return 0, "", ""
        return 1, "", "simulated concat failure"

    monkeypatch.setattr(sample_utils, "run_subprocess_exec", encode)
    opts = sample_utils.SampleOptions(total_duration=12, segments=3, stamp=False, fast=True)
    meta = {"duration": 120, "width": 1920, "height": 1080, "has_audio": True}
    with pytest.raises(RuntimeError, match="Sample concat failed"):
        await sample_utils.generate_sample_montage(str(src), str(work), opts, prefetched_meta=meta)
    assert len(list(work.glob("seg_*.mkv"))) == 3
    assert (work / "concat.txt").is_file()
    assert src.read_bytes() == b"original"
