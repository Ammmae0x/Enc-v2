from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from bot.utils import audio_utils, compare_utils, intel_settings, media_sampling, sub_utils, web_subs
from bot.utils.autorule_utils import apply_autorule_actions_to_meta, parse_autorule_spec
from bot.utils.workflow_profiles import validate_library
from bot.workers.auto.transcode_encode_exec import _size_guard_preserves_transformations


@pytest.mark.parametrize("mode,center", [("standard", "0.707"), ("dialogue_boost", "1.1")])
def test_surround_dialogue_and_loudness(mode, center):
    tracks = [{"channel_layout": "5.1(side)"}, {"channel_layout": "7.1"}]
    filters = audio_utils.build_studio_audio_filters(mode, "loudnorm", tracks)
    assert filters[0].startswith("pan=stereo")
    assert filters[0].count(f"{center}*FC") == 2
    assert "0.5*BL" in filters[0] and "0.5*SL" in filters[0]
    assert filters[1].startswith("loudnorm")
    assert audio_utils.build_studio_audio_filters(mode, "dynaudnorm", [{"channel_layout": "stereo"}]) == [
        "dynaudnorm=f=250:g=15:p=0.9",
    ]
    assert audio_utils.build_studio_audio_filters(mode, "loudnorm", []) == []


def test_studio_uses_existing_workflow_and_autorule_validation():
    fields = {"audio_stereo_downmix_mode": "dialogue_boost", "sub_delay_ms": -30000}
    assert validate_library({"mobile": fields}) == {"mobile": fields}
    rule = parse_autorule_spec("* -> audio_stereo_downmix_mode=dialogue_boost sub_delay_ms=-30000")
    meta = {}
    apply_autorule_actions_to_meta(meta, rule["actions"])
    assert meta == fields
    with pytest.raises(ValueError):
        intel_settings.validate("sub_delay_ms", 30001)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1256"])
def test_attached_subtitles_normalize_encoding(tmp_path, monkeypatch, encoding):
    monkeypatch.chdir(tmp_path)
    filename = "temp/web_subs/" + "a" * 32 + ".srt"
    text = "1\n00:00:01,000 --> 00:00:02,000\nمرحباً بكم\n"
    web_subs.store(filename, text.encode(encoding))
    assert Path(filename).read_bytes() == text.encode()


def test_subtitle_offset_and_burn_style_are_scoped(monkeypatch):
    monkeypatch.setattr(web_subs, "checked", lambda path: path)
    argv = ["ffmpeg", "-i", "source.mkv", "-c:v", "libx264", "out.mkv"]
    soft, _ = web_subs.inject(argv, {"web_subtitle": "a.srt", "subtitle_mode": "soft"}, delay_ms=-1250)
    assert soft[3:7] == ["-itsoffset", "-1.250", "-i", "a.srt"]
    graph = sub_utils.build_text_sub_filter("a.srt", style="high_contrast", delay_ms=1250)
    assert graph.startswith("setpts=PTS-round(1.250/TB),subtitles=")
    assert "Outline=3,Shadow=2,MarginV=24" in graph
    assert graph.endswith("setpts=PTS+round(1.250/TB)")


@pytest.mark.parametrize("policies,decisions,meta,template,expected", [
    ({}, {}, {}, "ffmpeg -i in.mkv out.mkv", False),
    ({"audio_loudness_mode": "dynaudnorm"}, {}, {}, "", True),
    ({}, {"trim": (1.0, 2.0)}, {}, "", True),
    ({}, {}, {}, "ffmpeg -i in.mkv -t 42 out.mkv", True),
    ({}, {}, {"web_subtitle": "x"}, "", True),
    ({}, {"studio_plan": {"audio_filters": ["pan=stereo"]}}, {}, "", True),
])
def test_size_guard_protects_transformations(policies, decisions, meta, template, expected):
    ctx = SimpleNamespace(policies=policies, decisions=decisions, _qmeta_job=meta, nani=template)
    assert _size_guard_preserves_transformations(ctx, template) is expected


def test_trim_edges_ignore_interiors_and_unmeasured_boundaries():
    log = """
    black_start:0 black_end:2.125 black_duration:2.125
    black_start:4 black_end:5 black_duration:1
    silence_start: 0
    silence_end: 3.25
    silence_start: 16
    silence_end: 20
    """
    assert media_sampling.parse_trim_edges(log, 20, tail=False) == {"black": 2.125, "silence": 3.25}
    assert media_sampling.parse_trim_edges(log, 20, tail=True) == {"silence": 16.0}
    assert not media_sampling.parse_trim_edges("black_start:0 black_end:20", 20, tail=False)


async def test_sheet_uses_matched_samples_and_cleans_frames(monkeypatch, tmp_path):
    metadata = {"duration": 20, "width": 320, "height": 180, "vcodec": "h264", "bitrate_bps": 500000}
    monkeypatch.setattr(compare_utils, "probe_media_details", AsyncMock(return_value=metadata))
    metrics = AsyncMock()
    monkeypatch.setattr(compare_utils, "run_subprocess_exec", metrics)
    seeks = []

    async def extract(path, timestamp, output, **kwargs):
        seeks.append((path, timestamp))
        with Image.new("RGB", (320, 180), "red" if path == "original" else "blue") as image:
            image.save(output)
        return True

    monkeypatch.setattr(compare_utils, "_extract_single_frame_png", extract)
    result = await compare_utils.run_quality_comparison(
        "original", "encoded", str(tmp_path), source_trim=2, measure=False, existing_metrics={"ssim": 0.95},
    )
    assert result["metrics"]["ssim"] == 0.95
    metrics.assert_not_called()
    assert len(seeks) == 4
    for (source, source_t), (output, output_t) in zip(seeks[::2], seeks[1::2]):
        assert (source, output) == ("original", "encoded")
        assert source_t - output_t == pytest.approx(2)
    with Image.open(result["png_path"]) as sheet:
        assert sheet.width > 1280
    assert list(tmp_path.iterdir()) == [Path(result["png_path"])]


@pytest.mark.parametrize("layout", ["5.1", "5.1(side)", "7.1"])
def test_ffmpeg_accepts_surround_pan(layout):
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("FFmpeg unavailable")
    filters = audio_utils.build_studio_audio_filters("dialogue_boost", "dynaudnorm", [{"channel_layout": layout}])
    result = subprocess.run(
        [ffmpeg, "-v", "error", "-threads", "1", "-filter_threads", "1", "-f", "lavfi",
         "-i", f"anullsrc=cl={layout}:r=48000", "-t", "0.1", "-af", ",".join(filters),
         "-f", "s16le", "-"],
        capture_output=True, timeout=8, check=True,
    )
    assert len(result.stdout) == 4800 * 2 * 2
