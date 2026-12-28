"""Read-only batch display projections over synthetic local path strings."""
import os
import tracemalloc
from types import SimpleNamespace

import pytest

from bot.utils import batch_utils


def local_batch(monkeypatch, files, flags):
    key = (1, 2)
    monkeypatch.setattr(batch_utils, 'get_bqueue', lambda: {key: [SimpleNamespace(file_list=files), flags]})
    return key


@pytest.mark.parametrize('limit', [0, 1, 3, 20, -1, -9, None])
@pytest.mark.parametrize('get_nleft', [False, True])
@pytest.mark.parametrize('exclude_index', [None, 2])
async def test_batch_projection_matches_original_slicing(monkeypatch, limit, get_nleft, exclude_index):
    files = ['a/First.mkv', 'b/Repeat.mkv', 'c/Repeat.mkv', 'd/Fourth.mkv', 'last/Last.mkv']
    flags = {2: 1, 4: 0, -1: 1, 0: 1, 5: 1, 1: 1, 3: 1}
    key = local_batch(monkeypatch, files, flags)
    names = [os.path.split(files[i])[1] for i, state in flags.items()
             if state == 1 and i != exclude_index and 0 <= i < len(files)
             and (exclude_index is not None or os.path.split(files[i])[1] != 'Repeat.mkv')]
    if get_nleft and limit is None:
        expected = ([], None)  # Legacy nonnumeric count behavior is retained.
    elif get_nleft:
        expected = (names[:limit], len(names) - limit if len(names) > limit else None)
    else:
        expected = names[:limit]
    assert await batch_utils.get_batch_list('Repeat.mkv', limit, get_nleft=get_nleft,
                                            parse=False, queue_id=key, exclude_index=exclude_index) == expected
    assert flags == {2: 1, 4: 0, -1: 1, 0: 1, 5: 1, 1: 1, 3: 1}


async def test_batch_projection_detects_late_invalid_path_before_return(monkeypatch):
    key = local_batch(monkeypatch, ['good.mkv', None], {0: 1, 1: 1})
    assert await batch_utils.get_batch_list(limit=1, parse=False, queue_id=key) == []
    assert await batch_utils.get_batch_list(limit=1, get_nleft=True, parse=False, queue_id=key) == ([], None)


async def test_batch_projection_releases_lock_before_parsing(monkeypatch):
    files = ['first.mkv', 'second.mkv', 'third.mkv']
    flags = {0: 1, 1: 1, 2: 1}
    key = local_batch(monkeypatch, files, flags)
    async def parse(name, **_):
        assert not batch_utils.batch_lock.owned_by_current_task()
        files[:] = ['changed.mkv']
        flags.clear()
        return name.upper()
    monkeypatch.setattr(batch_utils, 'qparse', parse)
    assert await batch_utils.get_batch_list(limit=2, get_nleft=True, queue_id=key) == (['FIRST.MKV', 'SECOND.MKV'], 1)


@pytest.mark.parametrize('limit', [0, 1, 6])
async def test_batch_projection_bounds_temporary_names(monkeypatch, limit):
    size = 10000
    files = [f'group/neutral_synthetic_scene_{i:06d}_long_filename.mkv' for i in range(size)]
    flags = dict.fromkeys(range(size), 1)
    key = local_batch(monkeypatch, files, flags)
    tracemalloc.start()
    try:
        result = await batch_utils.get_batch_list(limit=limit, get_nleft=True, parse=False, queue_id=key)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result == ([os.path.basename(p) for p in files[:limit]], size-limit)
    # Neither full container snapshots nor 10k temporary basenames are
    # needed to compute the displayed count and names.
    assert peak < 20_000


async def test_batch_status_does_not_copy_full_selection_or_file_list(monkeypatch):
    size = 10_000
    files = [f"folder/fixture_{i}.mkv" for i in range(size)]
    flags = dict.fromkeys(range(size), 1)
    key = local_batch(monkeypatch, files, flags)
    tracemalloc.start()
    try:
        output = await batch_utils.get_batch_list(limit=6, get_nleft=True, parse=False, queue_id=key)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert output == ([os.path.basename(p) for p in files[:6]], size - 6)
    assert peak < 20_000


async def test_batch_projection_preserves_legacy_iterable_containers(monkeypatch):
    files = iter(["folder/first.mkv", "folder/second.mkv", "folder/third.mkv"])
    flags = [(2, 1), (0, 1), (1, 0)]
    key = local_batch(monkeypatch, files, flags)
    assert await batch_utils.get_batch_list(limit=1, get_nleft=True, parse=False, queue_id=key) == (["third.mkv"], 1)
