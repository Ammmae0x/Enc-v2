"""CRF test input/filter resources are bounded without changing encoder tuning."""
from pathlib import Path

import pytest

from bot.utils import sample_utils, telemetry


@pytest.mark.parametrize("active,expected", [(0, "2"), (1, "1")])
async def test_crftest_bounds_input_and_filter_without_changing_output(monkeypatch, tmp_path, active, expected):
    monkeypatch.setattr(sample_utils, "_active_encode_count", lambda: active)
    monkeypatch.setattr(telemetry, "read_container_vcpus", lambda: 2.75)
    calls = []

    async def probe(*args, **kwargs):
        return {
            "duration": 10.0, "width": 1920, "height": 1080,
            "size_bytes": 10000, "has_audio": False, "audio_streams": [], "chapters": [],
        }

    async def execute(argv, **kwargs):
        calls.append(argv)
        Path(argv[-1]).write_bytes(b"fixture")
        return 0, "", ""

    monkeypatch.setattr(sample_utils, "probe_media_details", probe)
    monkeypatch.setattr(sample_utils, "run_subprocess_exec", execute)
    template = (
        'ffmpeg -i "{}" -c:v libx265 -preset fast -crf 28 -pix_fmt yuv420p10le '
        '-x265-params pools=2:frame-threads=1 -vf scale=-2:720 "{}"'
    )
    report = await sample_utils.run_crftest("source.mp4", str(tmp_path), [28], template, points=1, clip_s=2)
    assert report["results"][0]["sample_bytes"] == len(b"fixture")
    slices = [c for c in calls if str(c[-1]).endswith("slice_00.mkv")]
    assert len(slices) == 1
    assert "-filter_threads" not in slices[0]
    argv, = [c for c in calls if str(c[-1]).endswith("crf_28.mp4")]
    i = argv.index("-i")
    before, after = argv[:i], argv[i + 2:]
    assert before[before.index("-threads") + 1] == expected
    assert before[before.index("-filter_threads") + 1] == expected
    assert after[after.index("-x265-params") + 1] == "pools=2:frame-threads=1"
    assert after[after.index("-crf") + 1] == "28"
    if active:
        assert after[after.index("-threads") + 1] == "2"
    else:
        assert "-threads" not in after
