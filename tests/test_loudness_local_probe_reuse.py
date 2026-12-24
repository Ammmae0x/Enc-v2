"""Reuse exact successful loudness measurements of unchanged local audio."""
import os

import pytest

from bot.utils import audio_utils as audio

_STATS = '{"input_i":"-23.40","input_tp":"-3.20","input_lra":"8.50","input_thresh":"-34.20","target_offset":"0.15"}'


@pytest.fixture(autouse=True)
def reset_cache():
    cache = getattr(audio, "_LOUDNESS_CACHE", {})
    cache.clear()
    yield
    cache.clear()


@pytest.mark.asyncio
async def test_identical_loudness_analysis_reused_and_return_value_owned(tmp_path, monkeypatch):
    src = tmp_path / "local.mkv"
    src.write_bytes(b"one")
    calls = []

    async def run(argv, **kwargs):
        calls.append(argv)
        return 0, "", _STATS

    monkeypatch.setattr(audio, "run_subprocess_exec", run)
    first = await audio.analyze_loudness(str(src), audio_stream=0)
    expected = dict(first)
    first["input_i"] = 999
    assert await audio.analyze_loudness(str(src), audio_stream=0) == expected
    assert len(calls) == 1
    for options in ({"audio_stream": 1}, {"audio_stream": 0, "channels": 2},
                    {"audio_stream": 0, "target_i": -18}, {"audio_stream": 0, "target_tp": -2}):
        await audio.analyze_loudness(str(src), **options)
    assert len(calls) == 5
    old_stat = src.stat()
    src.write_bytes(b"two")
    os.utime(src, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert await audio.analyze_loudness(str(src), audio_stream=0) == expected
    assert len(calls) == 6, "same-size/same-mtime replacement must be remeasured"


@pytest.mark.asyncio
async def test_unsuccessful_or_changed_midscan_is_not_reused(tmp_path, monkeypatch):
    src = tmp_path / "local.mkv"
    src.write_bytes(b"one")
    calls = 0

    async def run(argv, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return 1, "", _STATS
        if calls == 2:
            return 0, "", _STATS.replace("-23.40", "-inf")
        if calls == 3:
            src.write_bytes(b"new data")
        return 0, "", _STATS

    monkeypatch.setattr(audio, "run_subprocess_exec", run)
    assert await audio.analyze_loudness(str(src)) is None
    assert await audio.analyze_loudness(str(src)) is None
    assert await audio.analyze_loudness(str(src)) is not None
    assert await audio.analyze_loudness(str(src)) is not None
    assert await audio.analyze_loudness(str(src)) is not None
    assert calls == 4


@pytest.mark.asyncio
async def test_ambiguous_maps_unchanged_and_cache_bounded(tmp_path, monkeypatch):
    src = tmp_path / "local.mkv"
    src.write_bytes(b"one")
    calls = []

    async def run(argv, **kwargs):
        calls.append(argv)
        return 0, "", _STATS

    monkeypatch.setattr(audio, "run_subprocess_exec", run)
    monkeypatch.setattr(audio, "_LOUDNESS_CACHE_MAX", 2)
    for _ in range(2):
        await audio.analyze_loudness(str(src), stream_spec="0:a")
    assert len(calls) == 2
    for idx in range(3):
        await audio.analyze_loudness(str(src), audio_stream=idx)
    assert len(audio._LOUDNESS_CACHE) == 2
    await audio.analyze_loudness(str(src), audio_stream=0)
    assert len(calls) == 6
