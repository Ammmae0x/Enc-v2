"""Regressions for bounded AV1 probes, HDR output and subtitle handling."""
import asyncio
import shlex
import shutil
import subprocess
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import adaptive_brain, autosub_utils, av1_adaptive_preview, av1_probe_admission
from bot.utils import job_timeline, media_sampling, preprocess_studio
from bot.utils import sample_utils, telemetry, video_filters, web_subs
from bot.utils.av1_shared_scout import shared_scout_decision
from bot.utils.av1_trial import TRIAL_TEMPLATE
from bot.web.intake import _valid_subtitle
from bot.workers.auto import transcode_encode_exec, transcode_encode_policy
from bot.workers.downloaders import dl_helpers


@pytest.mark.asyncio
@pytest.mark.parametrize("source,limit", [("host", None), ("cgroup_v2", 2 * 1024**3)])
async def test_av1_trial_outside_small_cgroup_holds_prefetch(monkeypatch, source, limit):
    job = SimpleNamespace(queue_id="q", decisions={"av1_trial_choice": "av1"})
    profile = {"width": 1920, "height": 1080, "vcodec": "h264",
               "pix_fmt": "yuv420p", "bit_depth": 8, "fps": 30.0}
    cmd = shlex.split(TRIAL_TEMPLATE.format("source.mkv", "out.mkv"))
    held = []

    @asynccontextmanager
    async def hold(queue_id):
        held.append(queue_id)
        try:
            yield
        finally:
            held.remove(queue_id)

    monkeypatch.setattr(dl_helpers, "hold_background_prefetch", hold)
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {
        "source": source, "explicit_limit": limit is not None, "stat_complete": True,
        "effective_limit_bytes": limit,
    })
    deferred = AsyncMock()
    monkeypatch.setattr(transcode_encode_exec, "_defer_measured_av1", deferred)
    async with transcode_encode_exec._admit_measured_av1(job, cmd, profile) as allowed:
        assert allowed == cmd and held == ["q"]
    assert not held
    deferred.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("av1", [True, False])
async def test_preview_preserves_timing_and_bounds_filter_threads(monkeypatch, av1):
    recipe = {"fps": 24, "av1_crf": 36}
    argv = av1_adaptive_preview._encode_argv("in.mkv", "out.mkv", recipe, av1=av1)
    assert argv[argv.index("-fps_mode") + 1] == "passthrough"
    assert argv[argv.index("-enc_time_base") + 1] == "demux"
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: {
        "source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
        "effective_limit_bytes": 1024**3, "available_bytes": 900 * 1024**2,
    })

    async def run(bounded, **_):
        assert bounded[bounded.index("-filter_threads") + 1] == "1"
        return 0, "", ""

    await av1_adaptive_preview._run_bounded(argv, run)


@pytest.mark.asyncio
async def test_preview_deadline_covers_admission_wait(monkeypatch, tmp_path):
    source = tmp_path / "source.mkv"
    source.touch()
    semaphore = asyncio.Semaphore(0)
    probe = AsyncMock()
    monkeypatch.setattr(sample_utils, "get_media_tool_semaphore", lambda: semaphore)
    monkeypatch.setattr(av1_adaptive_preview, "_QUICK_PREVIEW_TIMEOUT_SECONDS", 0.1)
    result = await av1_adaptive_preview.run_av1_adaptive_preview(
        source, tmp_path, probe_profile=probe,
    )
    assert result["reason"] == "preview_deadline"
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_crf_sample_rejects_unverified_av1_before_using_size(monkeypatch):
    monkeypatch.setattr(av1_probe_admission, "prepare_av1_optional_probe", AsyncMock(
        side_effect=lambda argv: (argv, 1),
    ))
    monkeypatch.setattr(media_sampling, "run", AsyncMock())
    validate = AsyncMock(side_effect=RuntimeError("Invalid AV1 sample"))
    monkeypatch.setattr(av1_probe_admission, "validate_av1_probe_output", validate)
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libsvtav1", "out.mkv"]
    with pytest.raises(RuntimeError, match="Invalid AV1 sample"):
        await media_sampling.sample(cmd, "out.mkv", "sample.mkv", 0, 1)
    validate.assert_awaited_once_with("sample.mkv", sample_utils.run_subprocess_exec, expected_duration=1)


@pytest.mark.parametrize("candidate,status", [("37.15", "full_evidence_required"), ("37.14", "rejected")])
def test_exact_psnr_threshold(candidate, status):
    def stats(value):
        return "\n".join(
            f"n:{n} psnr_y:{value} psnr_u:{value} psnr_v:{value}" for n in range(1, 97)
        )

    result = shared_scout_decision(stats("37.20"), stats(candidate), 24)
    assert result["status"] == status
    assert result["worst_second_psnr_delta"]["psnr_y"] == (-0.05 if candidate == "37.15" else -0.06)


@pytest.mark.parametrize("indices,maps,position", [
    ([], ["0:s?"], 0),
    ([2, 3], ["0:s?"], 2),
    ([2, 3], ["0:s?", "-0:s"], 0),
    ([2, 3], ["0:s?", "-0:s:0"], 1),
    ([2, 3], ["0:3"], 1),
])
def test_autosub_soft_mux_leaves_bitmap_codecs_untouched(indices, maps, position):
    cmd = ["ffmpeg", "-i", "in.mkv", "-map", "0:v:0", "-c", "copy"]
    for mapping in maps:
        cmd.extend(["-map", mapping])
    cmd.append("out.mkv")
    inventory = [{"index": i, "codec_name": "hdmv_pgs_subtitle"} for i in indices]
    mux = autosub_utils.build_softsub_mux_args(
        cmd, "english.srt", "out.mkv", src_profile={"subtitle_streams": inventory},
    )
    assert autosub_utils._count_mapped_subtitle_streams(cmd[3:-1], {"subtitle_streams": inventory}) == position
    assert "-c:s" not in mux
    assert mux[mux.index(f"-c:s:{position}") + 1] == "srt"
    assert mux[mux.index(f"-metadata:s:s:{position}") + 1] == "language=eng"


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
async def test_hard_autosub_on_complex_watermark_handles_equals_path(tmp_path, monkeypatch):
    sub = tmp_path / "a=b.srt"
    sub.write_text("1\n00:00:00,000 --> 00:00:01,000\nNeutral cue\n", encoding="utf-8")
    filt = autosub_utils.build_hardsub_burn_filter(str(sub))
    assert filt.startswith("subtitles=filename=") and r"a\\=b.srt" in filt
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi",
        "-i", "color=s=160x96:r=10:d=1", "-filter_complex_threads", "1",
        "-filter_complex", "[0:v]drawbox=x=0:y=0:w=16:h=16:c=white:t=fill[vout]",
        "-map", "[vout]", "-f", "null", "-",
    ]
    for hook in (adaptive_brain, preprocess_studio, job_timeline):
        monkeypatch.setattr(hook, "is_enabled", lambda: False)
    monkeypatch.setattr(autosub_utils, "generate_auto_sub_srt", AsyncMock(return_value=(str(sub), None)))
    job = SimpleNamespace(
        policies={"studio_auto_sub_mode": "hard"}, decisions={}, _src_meta={"audio_streams": [{}]},
        dl=cmd[cmd.index("-i") + 1], out=cmd[-1],
    )
    merged = await transcode_encode_policy._apply_media_os_encode_hooks(job, cmd, False, False)
    assert job.decisions["auto_sub_attempt"]["status"] == "planned"
    assert "-vf" not in merged and merged[merged.index("-filter_complex") + 1].endswith("[vout]")
    subprocess.run(merged, check=True, capture_output=True, timeout=10)


@pytest.mark.parametrize("fmt,tonemap", [("yuv420p", True), ("yuv420p10le", False)])
def test_hdr_terminal_format_and_odd_dimension_crop(fmt, tonemap):
    profile = {"width": 1921, "height": 1081, "color_transfer": "smpte2084"}
    cmd = ["ffmpeg", "-i", "in.mkv", "-c:v", "libx265", "-vf", f"format={fmt}", "out.mkv"]
    converted, note = video_filters.maybe_apply_hdr_tonemap(cmd, profile)
    assert bool(note) is tonemap
    if tonemap:
        graph = converted[converted.index("-vf") + 1]
        assert graph.startswith("crop=trunc(iw/2)*2:trunc(ih/2)*2:exact=1,zscale=")
    else:
        assert converted == cmd


@pytest.mark.parametrize("encoding", ["cp1256", "utf-16", "utf-16-le", "utf-16-be"])
def test_dashboard_subtitle_upload_is_normalized(monkeypatch, tmp_path, encoding):
    monkeypatch.chdir(tmp_path)
    text = "1\r\n00:00:00,000 --> 00:00:01,000\r\nمرحبا بالعالم\r\n"
    data = text.encode(encoding)
    path = f"{web_subs.ROOT}/{'a' * 32}.srt"
    assert _valid_subtitle(data, ".srt")
    web_subs.store(path, data)
    assert (tmp_path / path).read_bytes() == text.encode("utf-8")
