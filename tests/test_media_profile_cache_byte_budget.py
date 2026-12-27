"""Local MediaProfile retention must be bounded by data size as well as count."""
import gc
import json
import tracemalloc

import pytest

from bot.utils import media_profile as mp, os_utils


def payload(size, duration=1):
    # Valid synthetic metadata, not actual media or retrieval.
    return (0, json.dumps({"format": {"duration": str(duration),
                                  "tags": {"comment": "x" * size}},
                           "streams": []}), "")


@pytest.fixture
def local_probes(monkeypatch, tmp_path):
    calls = []
    sizes = {}
    async def probe(cmd):
        name = str(cmd[-1])
        calls.append(name)
        return payload(sizes[name])
    async def immediate_io(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(os_utils, "enshell", probe)
    monkeypatch.setattr(mp, "file_io", immediate_io)
    mp.clear_media_profile_cache()
    def create(name, size):
        path = tmp_path / name
        path.write_bytes(b"neutral")
        sizes[str(path)] = size
        return str(path)
    try:
        yield create, calls, sizes
    finally:
        mp.clear_media_profile_cache()


async def test_distinct_heavy_profiles_do_not_retain_sixty_four_large_payloads(local_probes):
    create, calls, _ = local_probes
    paths = [create(f"neutral-{i}.mkv", 480 * 1024) for i in range(64)]
    gc.collect()
    tracemalloc.start()
    try:
        for path in paths:
            row = await mp.probe_media_profile(path)
            assert len(row["raw"]["format"]["tags"]["comment"]) == 480 * 1024
        gc.collect()
        current = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert len(calls) == 64
    assert current < 17 * 1024 * 1024
    assert await mp.cached_media_profile(paths[0]) is None
    assert await mp.cached_media_profile(paths[-1]) is row


async def test_weighted_lru_retains_recent_small_profile_and_complete_payload(monkeypatch, local_probes):
    create, calls, _ = local_probes
    monkeypatch.setattr(mp, "_CACHE_BYTES_MAX", 100_000, raising=False)
    a, b, c = (create(f"{name}.mkv", 40_000) for name in ("a", "b", "c"))
    first = await mp.probe_media_profile(a)
    await mp.probe_media_profile(b)
    assert await mp.probe_media_profile(a) is first
    recent = await mp.probe_media_profile(c)
    assert await mp.cached_media_profile(b) is None
    assert await mp.cached_media_profile(a) is first
    assert await mp.cached_media_profile(c) is recent
    assert recent["raw"]["format"]["tags"]["comment"] == "x" * 40_000
    assert calls == [a, b, c]


async def test_overbudget_profile_does_not_evict_small_cache_or_truncate_result(monkeypatch, local_probes):
    create, calls, _ = local_probes
    monkeypatch.setattr(mp, "_CACHE_BYTES_MAX", 80_000, raising=False)
    a = create("small.mkv", 2000)
    b = create("large.mkv", 90_000)
    first = await mp.probe_media_profile(a)
    huge = await mp.probe_media_profile(b)
    assert huge["raw"]["format"]["tags"]["comment"] == "x" * 90_000
    assert await mp.cached_media_profile(b) is None
    assert await mp.probe_media_profile(a) is first
    assert calls == [a, b]


async def test_weight_released_by_invalidation_rewrite_and_clear(monkeypatch, local_probes):
    from pathlib import Path
    create, _, sizes = local_probes
    monkeypatch.setattr(mp, "_CACHE_BYTES_MAX", 100_000, raising=False)
    a, b, c = (create(f"{name}.mkv", 40_000) for name in ("a", "b", "c"))
    await mp.probe_media_profile(a)
    await mp.probe_media_profile(b)
    mp.invalidate_media_profile(a)
    recent = await mp.probe_media_profile(c)
    other = await mp.cached_media_profile(b)
    assert other is not None
    sizes[b] = 50_000
    Path(b).write_bytes(b"replacement")
    updated = await mp.probe_media_profile(b)
    assert await mp.cached_media_profile(b) is updated
    assert await mp.cached_media_profile(c) is recent
    mp.clear_media_profile_cache()
    assert not mp._PROFILE_CACHE
    assert await mp.cached_media_profile(b) is None
    assert await mp.cached_media_profile(c) is None
    await mp.probe_media_profile(a)
    assert await mp.cached_media_profile(a) is not None


async def test_smaller_distinct_profiles_keep_original_count_and_hot_identity(local_probes):
    create, calls, _ = local_probes
    paths = [create(f"small-{i}.mkv", 2048) for i in range(64)]
    rows = [await mp.probe_media_profile(path) for path in paths]
    assert len(mp._PROFILE_CACHE) == 64
    assert (set(mp._PROFILE_CACHE_WEIGHTS) == set(mp._PROFILE_CACHE))
    assert sum(mp._PROFILE_CACHE_WEIGHTS.values()) <= mp._CACHE_BYTES_MAX
    for path, row in zip(paths, rows):
        assert await mp.probe_media_profile(path) is row
    assert calls == paths
    mp.clear_media_profile_cache()
    assert not mp._PROFILE_CACHE and not mp._PROFILE_CACHE_WEIGHTS


async def test_oversized_replacement_evicts_stale_identity_not_unrelated_rows(monkeypatch, local_probes):
    from pathlib import Path
    create, calls, sizes = local_probes
    monkeypatch.setattr(mp, "_CACHE_BYTES_MAX", 80_000)
    a = create("first.mkv", 2000)
    b = create("unrelated.mkv", 2000)
    await mp.probe_media_profile(a)
    stable = await mp.probe_media_profile(b)
    sizes[a] = 90_000
    Path(a).write_bytes(b"replacement with larger metadata")
    replacement = await mp.probe_media_profile(a)
    assert len(replacement["raw"]["format"]["tags"]["comment"]) == 90_000
    assert not any(key[0] == a for key in mp._PROFILE_CACHE)
    assert len(mp._PROFILE_CACHE) == 1
    assert set(mp._PROFILE_CACHE_WEIGHTS) == set(mp._PROFILE_CACHE)
    assert await mp.probe_media_profile(b) is stable
    assert calls == [a, b, a]
