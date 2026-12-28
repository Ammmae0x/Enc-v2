"""Concurrent callers should share one valid local FFprobe result."""

import asyncio
import json
import os

import pytest

from bot.utils import media_profile, os_utils


def payload(duration):
    return (0, json.dumps({"format": {"duration": str(duration)}, "streams": []}), "")


@pytest.fixture
def local_source(monkeypatch, tmp_path):
    source = tmp_path / "sample.mkv"
    source.write_bytes(b"1")

    async def immediate_file_io(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(media_profile, "file_io", immediate_file_io)
    media_profile.clear_media_profile_cache()
    return source


async def test_simultaneous_local_probes_reuse_one_result(monkeypatch, local_source):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        entered.set()
        await release.wait()
        return payload(1)

    monkeypatch.setattr(os_utils, "enshell", probe)
    first = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    finally:
        release.set()
    results = await asyncio.gather(first, second)
    assert [row["duration"] for row in results] == [1, 1]
    assert len(calls) == 1, "identical concurrent cache misses must not spawn twice"
    assert not media_profile._PROFILE_PROBE_SLOTS


async def test_uncached_probes_remain_independent(monkeypatch, local_source):
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        return payload(1)

    monkeypatch.setattr(os_utils, "enshell", probe)
    await asyncio.gather(
        *(
            media_profile.probe_media_profile(str(local_source), use_cache=False)
            for _ in range(2)
        )
    )
    assert len(calls) == 2


async def test_cancelled_probe_releases_waiting_local_caller(monkeypatch, local_source):
    entered = asyncio.Event()
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        if len(calls) == 1:
            entered.set()
            await asyncio.Event().wait()
        return payload(1)

    monkeypatch.setattr(os_utils, "enshell", probe)
    first = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await asyncio.wait_for(second, 1))["duration"] == 1
    assert len(calls) == 2
    assert not media_profile._PROFILE_PROBE_SLOTS


async def test_waiting_probe_rechecks_file_identity(monkeypatch, local_source):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []
    old_stat = local_source.stat()

    async def probe(cmd):
        byte = local_source.read_bytes()
        calls.append(byte)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        return payload(int(byte))

    monkeypatch.setattr(os_utils, "enshell", probe)
    first = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        replacement = local_source.with_suffix(".replacement")
        replacement.write_bytes(b"2")
        replacement.replace(local_source)
        os.utime(local_source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    finally:
        release.set()
    results = await asyncio.gather(first, second)
    assert [row["duration"] for row in results] == [1, 2]
    assert (await media_profile.probe_media_profile(str(local_source)))["duration"] == 2
    assert calls == [b"1", b"2"]


async def test_probe_waiting_for_same_file_honors_its_timeout(
    monkeypatch, local_source
):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        entered.set()
        await release.wait()
        return payload(1)

    monkeypatch.setattr(os_utils, "enshell", probe)
    first = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    await asyncio.wait_for(entered.wait(), 1)
    try:
        fallback = await media_profile.probe_media_profile(
            str(local_source), timeout=0.01
        )
        assert fallback["duration"] == 0
        with pytest.raises(TimeoutError):
            await media_profile.probe_media_profile(
                str(local_source), timeout=0.01, raise_on_error=True
            )
        assert len(calls) == 1, (
            "waiters timing out must not spawn extra FFprobe processes"
        )
    finally:
        release.set()
        await first
    assert not media_profile._PROFILE_PROBE_SLOTS


async def test_real_ffprobe_is_spawned_once_for_concurrent_callers(
    monkeypatch, tmp_path
):
    import shutil
    import wave

    if not shutil.which("ffprobe"):
        pytest.skip("FFprobe is required")
    source = tmp_path / "one-second.wav"
    with wave.open(str(source), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(8000)
        writer.writeframes(bytes(16000))

    async def immediate_file_io(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(media_profile, "file_io", immediate_file_io)
    actual = os_utils.enshell
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        entered.set()
        await release.wait()
        return await actual(cmd)

    monkeypatch.setattr(os_utils, "enshell", probe)
    first = asyncio.create_task(media_profile.probe_media_profile(str(source)))
    await asyncio.wait_for(entered.wait(), timeout=2)
    second = asyncio.create_task(media_profile.probe_media_profile(str(source)))
    try:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    finally:
        release.set()
    results = await asyncio.gather(first, second)
    assert [row["duration"] for row in results] == [1, 1]
    assert len(calls) == 1
    assert not media_profile._PROFILE_PROBE_SLOTS


async def test_failed_leader_can_be_retried_by_waiter(monkeypatch, local_source):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        if len(calls) == 1:
            entered.set()
            await release.wait()
            raise OSError("fixture probe failure")
        return payload(1)

    monkeypatch.setattr(os_utils, "enshell", probe)
    first = asyncio.create_task(media_profile.probe_media_profile(str(local_source)))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(
        media_profile.probe_media_profile(str(local_source), raise_on_error=True)
    )
    try:
        await asyncio.sleep(0)
    finally:
        release.set()
    results = await asyncio.gather(first, second)
    assert [row["duration"] for row in results] == [0, 1]
    assert len(calls) == 2
    assert not media_profile._PROFILE_PROBE_SLOTS


async def test_warm_local_profile_needs_only_one_file_identity_lookup(monkeypatch, local_source):
    calls = []

    async def probe(cmd):
        calls.append("probe")
        return payload(1)

    async def file_io(fn, *args, **kwargs):
        calls.append("file")
        return fn(*args, **kwargs)

    monkeypatch.setattr(os_utils, "enshell", probe)
    monkeypatch.setattr(media_profile, "file_io", file_io)
    source = str(local_source)
    first = await media_profile.probe_media_profile(source)
    calls.clear()
    for _ in range(30):
        assert await media_profile.probe_media_profile(source) is first
    assert calls == ["file"] * 30


async def test_nonregular_local_paths_do_not_probe_with_or_without_cache(monkeypatch, local_source, tmp_path):
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        return payload(1)

    monkeypatch.setattr(os_utils, "enshell", probe)
    directory = tmp_path / "directory"
    directory.mkdir()
    missing = tmp_path / "absent.mkv"
    for use_cache in (True, False):
        for path in (directory, missing):
            assert not (await media_profile.probe_media_profile(str(path), use_cache=use_cache))["streams"]
    assert not calls


async def test_regular_symlink_preserves_exact_profile_identity(monkeypatch, local_source, tmp_path):
    calls = []

    async def probe(cmd):
        calls.append(cmd)
        return payload(1)

    monkeypatch.setattr(os_utils, "enshell", probe)
    link = tmp_path / "alias.mkv"
    try:
        link.symlink_to(local_source)
    except OSError:
        pytest.skip("Symlinks unavailable")
    profile = await media_profile.probe_media_profile(str(local_source))
    assert await media_profile.probe_media_profile(str(link)) is profile
    assert await media_profile.cached_media_profile(str(link)) is profile
    assert len(calls) == 1


async def test_rewritten_path_keeps_only_current_identity_without_evicting_unrelated_profile(
    monkeypatch, local_source, tmp_path,
):
    stable = tmp_path / "stable.mkv"
    stable.write_bytes(b"stable")
    calls = []

    async def probe(cmd):
        calls.append(cmd[-1])
        return payload(os.stat(cmd[-1]).st_size)

    monkeypatch.setattr(os_utils, "enshell", probe)
    stable_profile = await media_profile.probe_media_profile(str(stable))
    for version in range(media_profile._CACHE_MAX + 5):
        # Change the same file's size each time, ensuring a new cache identity
        # even on filesystems with coarse timestamp precision.
        local_source.write_bytes(b"x" * (version + 1))
        current = await media_profile.probe_media_profile(str(local_source))
        assert current["duration"] == version + 1
        assert await media_profile.cached_media_profile(str(local_source)) is current

    assert len(media_profile._PROFILE_CACHE) == 2
    assert await media_profile.probe_media_profile(str(stable)) is stable_profile
    assert calls.count(str(stable)) == 1
    assert await media_profile.probe_media_profile(str(local_source)) is current


async def test_distinct_file_profile_cache_stays_lru_bounded(monkeypatch, local_source, tmp_path):
    monkeypatch.setattr(media_profile, "_CACHE_MAX", 2)
    async def probe(cmd):
        return payload(os.stat(cmd[-1]).st_size)
    monkeypatch.setattr(os_utils, "enshell", probe)

    second = tmp_path / "second.mkv"
    third = tmp_path / "third.mkv"
    second.write_bytes(b"22")
    third.write_bytes(b"333")
    first = await media_profile.probe_media_profile(str(local_source))
    await media_profile.probe_media_profile(str(second))
    assert await media_profile.probe_media_profile(str(local_source)) is first
    await media_profile.probe_media_profile(str(third))
    assert len(media_profile._PROFILE_CACHE) == 2
    assert await media_profile.cached_media_profile(str(second)) is None
    assert await media_profile.cached_media_profile(str(local_source)) is first


@pytest.mark.parametrize("action", ["complete", "cancel", "timeout", "strict_timeout"])
async def test_replaced_file_waiter_joins_new_identity_slot(monkeypatch, local_source, action):
    """An old waiter must not launch a second probe of the replacement."""
    old_entered, new_entered = asyncio.Event(), asyncio.Event()
    old_release, new_release = asyncio.Event(), asyncio.Event()
    rechecked = asyncio.Event()
    calls = []
    waiter_stats = 0

    async def observed_file_io(fn, *args, **kwargs):
        nonlocal waiter_stats
        result = fn(*args, **kwargs)
        if fn is media_profile._cache_key and asyncio.current_task().get_name() == "old-waiter":
            waiter_stats += 1
            if waiter_stats == 2:
                rechecked.set()
        return result

    async def probe(cmd):
        value = local_source.read_bytes()
        calls.append(value)
        if value == b"1":
            old_entered.set()
            await old_release.wait()
        else:
            new_entered.set()
            await new_release.wait()
        return payload(int(value))

    monkeypatch.setattr(os_utils, "enshell", probe)
    monkeypatch.setattr(media_profile, "file_io", observed_file_io)
    source = str(local_source)
    first = asyncio.create_task(media_profile.probe_media_profile(source))
    tasks = [first]
    try:
        await asyncio.wait_for(old_entered.wait(), 1)
        waiter = asyncio.create_task(
            media_profile.probe_media_profile(
                source, timeout=0.25 if action in ("timeout", "strict_timeout") else 2,
                raise_on_error=action == "strict_timeout",
            ),
            name="old-waiter",
        )
        tasks.append(waiter)
        await asyncio.sleep(0)
        assert any(slot.users == 2 for slot in media_profile._PROFILE_PROBE_SLOTS.values())
        replacement = local_source.with_suffix(".replacement")
        replacement.write_bytes(b"2")
        replacement.replace(local_source)
        leader = asyncio.create_task(media_profile.probe_media_profile(source))
        tasks.append(leader)
        await asyncio.wait_for(new_entered.wait(), 1)
        old_release.set()
        assert (await first)["duration"] == 1
        await asyncio.wait_for(rechecked.wait(), 1)
        # Give the waiter a turn to register for the new slot or start a probe.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if action == "cancel":
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        elif action == "timeout":
            assert (await asyncio.wait_for(waiter, 1))["duration"] == 0
        elif action == "strict_timeout":
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(waiter, 1)
        new_release.set()
        assert (await asyncio.wait_for(leader, 1))["duration"] == 2
        if action == "complete":
            assert (await asyncio.wait_for(waiter, 1))["duration"] == 2
        assert calls == [b"1", b"2"], "replacement identity was probed concurrently twice"
        assert (await media_profile.probe_media_profile(source))["duration"] == 2
        assert not media_profile._PROFILE_PROBE_SLOTS
    finally:
        new_release.set()
        old_release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
