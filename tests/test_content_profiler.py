import asyncio
import subprocess

import pytest

from bot.utils import content_profiler as cp, media_sampling
from bot.utils.audio_utils import optimize_audio_args

META = dict(
    vcodec="hevc",
    width=1920,
    height=1080,
    fps=24,
    vbitrate_bps=1100000,
    pix_fmt="yuv420p",
    duration=60,
)
CMD = "ffmpeg -i in.mkv -c:v libx265 -crf 26 -c:a copy out.mkv".split()
ON = {"smart_skip_efficient": True}


@pytest.mark.parametrize(
    "field", ["fps", "width", "height", "vbitrate_bps", "duration"]
)
def test_bad_probe(field):
    assert (
        cp.profile_source(dict(META, **{field: float("nan")})).classification
        != "ALREADY_EFFICIENT"
    )


def test_guard():
    p = cp.profile_source(META)
    assert p.bppf == pytest.approx(1100000 / (1920 * 1080 * 24))
    assert not cp.decide(CMD, META, p, {})[1]
    result, copied, _ = cp.decide(CMD, META, p, ON)
    assert copied and result[4] == "copy" and "-crf" not in result
    for kw in (dict(savings=5), dict(locked=True), dict(blocked=True)):
        assert not cp.decide(CMD, META, p, ON, **kw)[1]
    for vf in ["crop=100:100", "scale=-2:720", "subtitles=x.srt", "drawtext=text=test"]:
        assert not cp.decide(CMD[:-1] + ["-vf", vf, CMD[-1]], META, p, ON)[1]
    avc = [*CMD]
    avc[4] = "libx264"
    assert not cp.decide(avc, META, p, ON)[1]
    assert cp.decide(avc, META, p, dict(ON, smart_skip_cross_codec=True))[1]


@pytest.mark.parametrize(("motion", "expected"), [(0, 27), (28, 25), (12, 26)])
def test_tuning(motion, expected):
    p = cp.profile_source(dict(META, vbitrate_bps=5500000), motion=motion)
    assert cp.decide(CMD, META, p, {"auto_content_tune": True})[0][6] == str(expected)


async def test_sample_times_out(monkeypatch):
    async def fail(*args, **kw):
        assert kw["timeout"] < 1.5
        raise asyncio.TimeoutError

    monkeypatch.setattr(media_sampling, "run", fail)
    assert await cp.sample_motion("in.mp4", META) is None


def test_stereo():
    tracks = [
        dict(codec_name="aac", channels=2, bit_rate=320000),
        dict(codec_name="opus", channels=2, bit_rate=96000),
    ]
    cmd = CMD[:-1] + ["-map", "0", CMD[-1]]
    out, _ = optimize_audio_args(cmd, tracks, "auto")
    assert "-b:a:0" in out and "96k" in out and "-b:a:1" not in out
    assert optimize_audio_args(cmd, tracks, "off")[0] == cmd


async def test_local_motion(tmp_path):
    path = tmp_path / "motion.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=128x72:duration=3",
            "-threads",
            "1",
            str(path),
        ],
        check=True,
    )
    assert await cp.sample_motion(path, {"duration": 3}) == 0


@pytest.mark.parametrize(("codec", "crf", "motion", "expected"), [
    ("libsvtav1", 55, 0, 56),
    ("libsvtav1", 55, 28, 54),
    ("libsvtav1", 62, 0, 63),
    ("libsvtav1", 63, 0, 63),
    ("libaom-av1", 55, 0, 56),
    ("libx265", 51, 0, 51),
])
def test_content_tuning_software_av1_crf_range(codec, crf, motion, expected):
    p = cp.profile_source(dict(META, vbitrate_bps=5500000), motion=motion)
    cmd = [*CMD]
    cmd[4], cmd[6] = codec, str(crf)
    result, copied, _ = cp.decide(cmd, META, p, {"auto_content_tune": True})
    assert not copied and result[6] == str(expected)
    assert cmd[6] == str(crf)
