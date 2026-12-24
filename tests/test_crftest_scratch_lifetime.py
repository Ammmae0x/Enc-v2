"""CRF estimates only need the current disposable encode and one master clip."""
import asyncio
from pathlib import Path

import pytest

from bot.utils import sample_utils


TEMPLATE = 'ffmpeg -i "{}" -c:v libx264 -preset ultrafast -crf 24 "{}"'


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_crftest_releases_only_owned_scratch(tmp_path, monkeypatch, outcome):
    work = tmp_path / "work"
    work.mkdir()
    originals = {
        name: (name + " original").encode()
        for name in ("source.mkv", "slice_00.mkv", "crftest_input.mkv", "crf_24.mp4", "slices.txt")
    }
    for name, content in originals.items():
        (work / name).write_bytes(content)

    async def probe(path, **kwargs):
        return {
            "duration": 4.0 if Path(path).name.startswith("slice_") else 60.0,
            "size_bytes": 10_000_000, "width": 720, "height": 480,
            "audio_streams": [], "has_audio": False,
        }

    seen_samples = []

    async def execute(argv, **kwargs):
        dest = Path(argv[-1])
        if dest.name.startswith("slice_"):
            dest.write_bytes(b"s" * 100)
        elif dest.name == "crftest_input.mkv":
            dest.write_bytes(b"m" * 300)
        else:
            # All extraction chunks have been stitched; previous test
            # outputs no longer affect the report and must not consume disk.
            scratch = dest.parent
            assert scratch != work
            assert not list(scratch.glob("slice_*.mkv"))
            assert not (scratch / "slices.txt").exists()
            assert not list(scratch.glob("crf_*.mp4"))
            assert (scratch / "crftest_input.mkv").exists()
            seen_samples.append(dest.name)
            dest.write_bytes(b"v" * 500)
            if len(seen_samples) == 2:
                if outcome == "failure":
                    return 1, "", "synthetic encode failure"
                if outcome == "cancel":
                    raise asyncio.CancelledError
        return 0, "", ""

    monkeypatch.setattr(sample_utils, "probe_media_details", probe)
    monkeypatch.setattr(sample_utils, "run_subprocess_exec", execute)
    coro = sample_utils.run_crftest(str(work / "source.mkv"), str(work), [24, 27, 30], TEMPLATE)
    if outcome == "success":
        report = await coro
        assert [row["sample_bytes"] for row in report["results"]] == [500, 500, 500]
    elif outcome == "failure":
        with pytest.raises(RuntimeError, match="synthetic encode failure"):
            await coro
    else:
        with pytest.raises(asyncio.CancelledError):
            await coro
    assert len(seen_samples) == (3 if outcome == "success" else 2)
    assert {p.name: p.read_bytes() for p in work.iterdir()} == originals


async def test_crftest_keeps_single_slice_until_its_final_encode(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    async def probe(path, **kwargs):
        return {"duration": 4.0, "size_bytes": 4000, "audio_streams": []}

    async def execute(argv, **kwargs):
        dest = Path(argv[-1])
        if dest.name.startswith("crf_"):
            master = Path(argv[argv.index("-i") + 1])
            assert master.name == "slice_00.mkv" and master.exists()
            assert not list(dest.parent.glob("crf_*.mp4"))
        dest.write_bytes(b"fixture")
        return 0, "", ""

    monkeypatch.setattr(sample_utils, "probe_media_details", probe)
    monkeypatch.setattr(sample_utils, "run_subprocess_exec", execute)
    report = await sample_utils.run_crftest(str(source), str(tmp_path), [24, 27], TEMPLATE)
    assert len(report["results"]) == 2
    assert list(tmp_path.iterdir()) == [source]
