"""A successful local cache-only read should keep its profile hot."""

import shutil
import subprocess

import pytest

from bot.utils import media_profile as mp, os_utils


@pytest.fixture(scope="module")
def neutral_video(tmp_path_factory):
    path = tmp_path_factory.mktemp("neutral-lru") / "sample.mp4"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "color=c=blue:s=32x32:d=0.4:r=5", "-c:v", "mpeg4", str(path)],
        check=True,
    )
    return path


@pytest.mark.parametrize("pressure", ["count", "bytes"])
async def test_cache_only_read_retains_hot_profile(monkeypatch, tmp_path, neutral_video, pressure):
    paths = [tmp_path / f"neutral-{i}.mp4" for i in range(3)]
    for path in paths:
        shutil.copyfile(neutral_video, path)

    calls = []
    real_probe = os_utils.enshell

    async def observed_probe(cmd, *args, **kwargs):
        calls.append(cmd[-1])
        # Keep every real ffprobe invocation and its result intact.
        return await real_probe(cmd, *args, **kwargs)

    monkeypatch.setattr(os_utils, "enshell", observed_probe)
    mp.clear_media_profile_cache()
    try:
        monkeypatch.setattr(mp, "_CACHE_MAX", 2 if pressure == "count" else 64)
        hot = await mp.probe_media_profile(str(paths[0]))
        cold = await mp.probe_media_profile(str(paths[1]))
        assert hot["duration"] > 0 and cold["duration"] > 0
        if pressure == "bytes":
            monkeypatch.setattr(mp, "_CACHE_BYTES_MAX", sum(mp._PROFILE_CACHE_WEIGHTS.values()) + 200)
        assert await mp.cached_media_profile(str(paths[0])) is hot
        assert len(calls) == 2
        await mp.probe_media_profile(str(paths[2]))
        assert await mp.cached_media_profile(str(paths[1])) is None
        assert await mp.probe_media_profile(str(paths[0])) is hot
        assert calls == [str(path) for path in paths]
        assert len(mp._PROFILE_CACHE) == 2
        assert sum(mp._PROFILE_CACHE_WEIGHTS.values()) <= mp._CACHE_BYTES_MAX
    finally:
        mp.clear_media_profile_cache()
