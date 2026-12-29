"""A full audio tail must not hide a truncated quality retry."""
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import media_sampling, quality_utils


@pytest.fixture(scope="module")
def picture_templates(tmp_path_factory):
    # The same synthetic stream combinations are needed repeatedly. Generate
    # each exact command/container once, then give each test its own file.
    root = tmp_path_factory.mktemp("quality_picture_templates")
    templates = {}

    async def copy_fixture(destination, *args):
        destination = Path(destination)
        key = (destination.suffix, args)
        template = templates.get(key)
        if template is None:
            template = root / f"fixture_{len(templates)}{destination.suffix}"
            await media_sampling.run(*args, str(template))
            templates[key] = template
        shutil.copyfile(template, destination)

    return copy_fixture


@pytest.mark.parametrize("guard", ["auto_retry", "min_ssim"])
async def test_quality_retry_cannot_replace_complete_video_with_short_picture(tmp_path, monkeypatch, guard, picture_templates):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    original = tmp_path / "encoded.mkv"
    short = tmp_path / "short.mkv"
    for path, picture_seconds in ((original, 8), (short, 2)):
        await picture_templates(
            path, "-f", "lavfi", "-i", f"testsrc2=s=128x96:r=12:d={picture_seconds}",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=8", "-c:v", "libx264",
            "-threads", 1, "-c:a", "aac",
        )
        assert (await quality_utils.sanity(path, 8, True))[0]
    # An intentionally short video with a longer audio track is legitimate;
    # a retry preserving that actual picture length must remain acceptable.
    assert (await quality_utils.sanity(short, 8, True, reference=short))[0]
    original_bytes = original.read_bytes()

    async def execute(_args, path):
        shutil.copyfile(short, path)

    metric = AsyncMock(side_effect=[{"ssim": 0.80, "psnr": 27}, {"ssim": 0.96, "psnr": 35}])
    monkeypatch.setattr(quality_utils, "metrics", metric)
    cmd = ["ffmpeg", "-i", str(original), "-c:v", "libx264", "-crf", "26", str(original)]
    info = {"need_audio": True}
    if guard == "auto_retry":
        await quality_utils.measure_and_retry(
            str(original), str(original), 8, info,
            {"auto_quality_retry": True, "quality_ssim_threshold": 0.93}, cmd, execute,
        )
    else:
        await quality_utils.min_ssim_guard(
            str(original), str(original), 8, info,
            {"quality_guard_enabled": True, "min_ssim_threshold": 0.93}, cmd, execute, ram_pct=20,
        )
    assert original.read_bytes() == original_bytes
    assert metric.await_count == 1, "do not measure a retry that lost most of the picture"


@pytest.mark.parametrize("case", ["truncated", "full10", "tail", "trim", "delayed", "full8"])
async def test_first_validation_checks_selected_picture_span(tmp_path, case, picture_templates):
    from bot.utils.media_profile import probe_media_profile
    from bot.utils.os_utils import validate_output_file

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")

    async def fixture(name, picture, audio, *, delay=0, pixel="yuv420p"):
        path = str(tmp_path / name)
        await picture_templates(path, "-itsoffset", str(delay), "-f", "lavfi", "-i",
                                 f"testsrc2=s=128x96:r=12:d={picture}", "-f", "lavfi", "-i",
                                 f"sine=duration={audio}", "-c:v", "libx264", "-pix_fmt", pixel,
                                 "-threads", "1", "-c:a", "aac")
        return path

    picture, audio, delay, offset, expected = {
        "truncated": (1, 8, 0, 0, 8), "full10": (8, 8, 0, 0, 8),
        "tail": (3, 8, 0, 0, 8), "trim": (3, 3, 0, 2, 3),
        "delayed": (3, 8, 4, 0, 8), "full8": (8, 8, 0, 0, 8),
    }[case]
    source = await fixture("source.mp4", picture if case in {"tail", "delayed"} else 8, 8, delay=delay)
    out = await fixture("output.mp4", picture, audio, delay=delay, pixel="yuv420p10le" if case == "full10" else "yuv420p")
    if case == "truncated":
        assert not (await validate_output_file(out, source, expected, contract={"need_audio": True, "picture_duration": 8}))[0]
    profile = await probe_media_profile(source)
    from bot.utils.media_timing import expected_picture_duration

    span = expected_picture_duration(profile, ["ffmpeg", "-i", source, "-map", "0:v:0", out], offset, expected)
    valid, error = await validate_output_file(out, source, expected, picture_duration=span)
    assert valid == (case != "truncated"), error


def test_picture_contract_uses_alternate_stream_and_trim_window():
    from bot.utils.media_timing import expected_picture_duration

    profile = {"format": {"start_time": 0}, "video_streams": [
        {"index": 1, "duration": 8, "start_time": 0},
        {"index": 3, "duration": 4, "start_time": 2},
    ]}
    args = ["ffmpeg", "-i", "source.mp4", "-map", "0:3", "output.mp4"]
    assert expected_picture_duration(profile, args, 3, 2) == 2
    assert expected_picture_duration(profile, args, 0, 8) == 4
