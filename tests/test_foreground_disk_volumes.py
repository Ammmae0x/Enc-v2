"""Disk admission allocates only future bytes to the device that will store them."""
from types import SimpleNamespace

import pytest

from bot.workers.auto.transcode_download import _disk_guard_plan


GIB = 1024 ** 3


def _stat(devices):
    def stat(path):
        if path not in devices:
            raise FileNotFoundError(path)
        return SimpleNamespace(st_dev=devices[path])
    return stat


def _plan(devices, **kwargs):
    needs = _disk_guard_plan(2.0, 4 * GIB, stat_fn=_stat(devices), **kwargs)
    return {n.path: (n.base_gb, n.overlap_extra_gb, n.required_gb) for n in needs}


def test_single_device_retains_existing_input_output_and_overlap_thresholds():
    devices = {".": 1, "downloads": 1, "encode": 1, "temp": 1}
    assert _plan(devices) == {".": (7.0, 0.0, 7.0)}
    assert _plan(devices, overlap_active=True, scratch_bytes=3 * GIB) == {
        ".": (7.0, 3.0, 10.0),
    }
    assert _plan(devices, overlap_active=True) == {".": (7.0, 1.5, 7.0)}


def test_distinct_devices_do_not_reserve_media_bytes_on_app_volume():
    devices = {".": 1, "downloads": 2, "encode": 3, "temp": 4}
    assert _plan(devices) == {".": (2.0, 0.0, 2.0), "downloads": (6.0, 0.0, 6.0),
                              "encode": (3.0, 0.0, 3.0)}
    assert _plan(devices, overlap_active=True, scratch_bytes=3 * GIB) == {
        ".": (2.0, 0.0, 2.0),
        "downloads": (6.0, 1.5, 6.0),
        "encode": (3.0, 1.5, 3.0),
        "temp": (2.0, 3.0, 5.0),
    }


@pytest.mark.parametrize("temp_device,expected", [
    (2, {"downloads": (7.0, 3.0, 10.0), ".": (2.0, 0.0, 2.0)}),
    (1, {"downloads": (7.0, 1.5, 7.0), ".": (2.0, 3.0, 5.0)}),
])
def test_shared_media_devices_reserve_one_floor_and_each_byte_once(temp_device, expected):
    devices = {".": 1, "downloads": 2, "encode": 2, "temp": temp_device}
    assert _plan(devices, overlap_active=True, scratch_bytes=3 * GIB) == expected


def test_missing_directories_fall_back_to_root_and_resume_does_not_need_input():
    assert _plan({".": 1}) == {".": (7.0, 0.0, 7.0)}
    devices = {".": 1, "downloads": 2, "encode": 3, "temp": 4}
    needs = _disk_guard_plan(2.0, 0, needs_download=False, stat_fn=_stat(devices))
    assert {n.path: n.required_gb for n in needs} == {".": 2.0, "encode": 2.0}
    needs = _disk_guard_plan(2.0, 0, needs_download=False, needs_output=False, stat_fn=_stat(devices))
    assert {n.path: n.required_gb for n in needs} == {".": 2.0}


def test_ready_credit_reduces_input_only_and_retains_output_reserve():
    same = _stat({".": 1, "downloads": 1, "encode": 1})
    separate = _stat({".": 1, "downloads": 2, "encode": 3})
    result = _disk_guard_plan(2.0, 4 * GIB, reusable_input_bytes=4 * GIB, stat_fn=same)
    assert {need.path: need.required_gb for need in result} == {".": 3.0}
    result = _disk_guard_plan(2.0, 4 * GIB, reusable_input_bytes=4 * GIB, stat_fn=separate)
    assert {need.path: need.required_gb for need in result} == {".": 2.0, "downloads": 2.0, "encode": 3.0}
