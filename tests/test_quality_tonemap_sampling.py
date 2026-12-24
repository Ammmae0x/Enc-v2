"""HDR checks should tone-map only the frames included in the quality metrics."""
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

from bot.utils import quality_utils


@pytest.mark.parametrize("fps,early", [(0, False), (8, False), (12, False), (24, True), (60, True)])
async def test_quality_sample_clock_precedes_tonemap_only_at_high_fps(monkeypatch, fps, early):
    profile = {"duration": 4, "fps": fps}
    monkeypatch.setattr(quality_utils, "probe_media_profile", AsyncMock(return_value=profile))
    run = AsyncMock(return_value="SSIM All:0.95 PSNR average:32")
    monkeypatch.setattr(quality_utils, "run", run)
    assert await quality_utils.metrics("source", "output", 4, src_crop="crop=128:72:0:0", src_tonemap="hable") == {"ssim": 0.95, "psnr": 32.0}
    args = run.await_args.args
    graph = args[args.index("-filter_complex") + 1]
    source_chain = graph.split("[a][b]", 1)[0]
    assert source_chain.startswith("[0:V:0]crop=128:72:0:0,")
    assert (source_chain.index("fps=12") < source_chain.index("zscale=t=linear")) is early


@pytest.mark.parametrize("algorithm,vfr,crop", [("hable", False, ""), ("mobius", False, ""),
                                                   ("reinhard", False, ""), ("hable", True, "crop=144:80:8:8")])
async def test_hdr_tonemap_sample_order_preserves_real_quality_metrics(monkeypatch, tmp_path, algorithm, vfr, crop):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools unavailable")
    filters = subprocess.check_output(["ffmpeg", "-hide_banner", "-filters"], text=True)
    if "zscale" not in filters or "tonemap " not in filters:
        pytest.skip("FFmpeg HDR filters unavailable")
    src, out = tmp_path / "hdr.mkv", tmp_path / "sdr.mkv"
    rate = 60 if vfr else 30
    timing_options = ["-vf", "select='not(eq(mod(n,5),0))'", "-fps_mode", "vfr"] if vfr else []
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=160x96:r={rate}:d=2", *timing_options,
                    "-c:v", "libx264", "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020",
                    "-color_trc", "smpte2084", "-colorspace", "bt2020nc", "-threads", "1", str(src)], check=True, timeout=20)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x96:r=30:d=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1", str(out)], check=True, timeout=20)
    real_run = quality_utils.run
    actual_logs = []
    async def record(*args, **kwargs):
        log = await real_run(*args, **kwargs)
        actual_logs.append(log)
        return log
    monkeypatch.setattr(quality_utils, "run", record)
    candidate = await quality_utils.metrics(str(src), str(out), 2.0, src_tonemap=algorithm, src_crop=crop)
    baseline_logs = []
    async def prior_order(*args, **kwargs):
        argv = list(args)
        gi = argv.index("-filter_complex") + 1
        graph = argv[gi]
        clock = "setpts=PTS-STARTPTS,fps=12,"
        prefix = "[0:V:0]" + (crop + "," if crop else "")
        assert graph.startswith(prefix + clock + "zscale=")
        graph = graph.replace(prefix + clock, prefix, 1)
        argv[gi] = graph.replace("scale=480:270:flags=bilinear", clock + "scale=480:270:flags=bilinear", 1)
        log = await real_run(*argv, **kwargs)
        baseline_logs.append(log)
        return log
    monkeypatch.setattr(quality_utils, "run", prior_order)
    before = await quality_utils.metrics(str(src), str(out), 2.0, src_tonemap=algorithm, src_crop=crop)
    assert candidate == before
    assert candidate["ssim"] is not None and candidate["psnr"] is not None
    for actual, prior in zip(actual_logs, baseline_logs, strict=True):
        assert quality_utils.parse_ssim_stderr(actual) == quality_utils.parse_ssim_stderr(prior)
        assert quality_utils.parse_psnr_stderr(actual) == quality_utils.parse_psnr_stderr(prior)
