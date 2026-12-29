"""CRF tests use the selected software AV1 range without stale preset writes."""
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import sample_utils
from bot.workers.handlers import e_callbacks, media_tools, media_trim


def template(codec="libsvtav1", crf=38, codec_flag="-c:v"):
    return f'ffmpeg -i "{{}}" {codec_flag} {codec} -crf {crf} "{{}}"'


@pytest.mark.parametrize(("base", "expected"), [
    (template(), [36, 38, 40]),
    (template(crf=40), [38, 40, 42]),
    (template(crf=63), [59, 61, 63]),
    (template(crf=1), [0, 2, 4]),
    (template(codec_flag="-c:v:0"), [36, 38, 40]),
    (template(codec="libaom-av1"), [24, 27, 30]),
    (template(codec="libx265", crf=26), [24, 27, 30]),
    (None, [24, 27, 30]),
])
def test_av1_defaults_follow_selected_template(base, expected):
    assert sample_utils.parse_crftest_args("", base_template=base)[0] == expected


def test_explicit_values_are_not_replaced_and_codec_limits_apply():
    assert sample_utils.parse_crftest_args("55,63,55 -pre 9", base_template=template()) == (
        [55, 63], 3, 5.0, "9", [],
    )
    with pytest.raises(ValueError, match="0..63"):
        sample_utils.parse_crftest_args("64", base_template=template())
    with pytest.raises(ValueError, match="0..51"):
        sample_utils.parse_crftest_args("52", base_template=template(codec="libx265"))


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [None, "8"])
async def test_handler_uses_one_snapshot_and_binds_av1_apply_buttons(monkeypatch, override):
    active = template()
    event = SimpleNamespace(id=1)
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _: True)
    monkeypatch.setattr(media_tools, "_get_active_ffmpeg_template", lambda: active)
    monkeypatch.setattr(media_tools, "reply_message", AsyncMock(return_value=SimpleNamespace(id=2)))
    monkeypatch.setattr(media_tools, "_acquire_media_source",
                        AsyncMock(return_value=("neutral-source", "neutral", None, None)))
    run = AsyncMock(return_value={"vcodec": "libsvtav1", "results": [{"crf": 36}, {"crf": 38}, {"crf": 40}]})
    monkeypatch.setattr(media_tools, "run_crftest", run)
    monkeypatch.setattr(media_tools, "format_crftest_report", lambda *_: "report")
    edit = AsyncMock()
    monkeypatch.setattr(media_tools, "edit_message", edit)
    monkeypatch.setattr(media_tools, "async_rmtree", AsyncMock())
    monkeypatch.setattr(media_tools, "ui_button", lambda label, data, style: data)

    await media_trim.crftest_cmd(event, f"-pre {override}" if override else "", None)
    assert run.await_args.args[2:4] == ([36, 38, 40], active)
    assert run.await_args.kwargs["preset_override"] == override
    buttons = edit.await_args.kwargs["buttons"]
    flattened = [data for row in buttons for data in row]
    if override:
        assert flattened == ["crfd"]
    else:
        assert flattened == [
            f"crfa_{q}_{media_trim._crftest_template_id(active)}" for q in (36, 38, 40)
        ] + ["crfd"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("active", "callback", "allowed"), [
    (template(), "matched", True),
    (template(crf=40), "matched", False),
    (template(codec="libx265", crf=26), "matched", False),
    (template(), "legacy", False),
])
async def test_av1_apply_requires_same_tested_template(monkeypatch, active, callback, allowed):
    data = (f"crfa_57_{media_trim._crftest_template_id(template())}"
            if callback == "matched" else "crfa_38")
    monkeypatch.setattr(media_tools, "extract_callback_identity", lambda _: (1, 1, 1, data))
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _: True)
    monkeypatch.setattr(media_tools, "_get_active_ffmpeg_template", lambda: active)
    monkeypatch.setattr(media_tools, "ejob", SimpleNamespace(busy=True))
    answer = AsyncMock()
    monkeypatch.setattr(media_tools, "safe_callback_answer", answer)
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(media_trim, "persist_override", persist)
    await media_trim.apply_crftest_callback(None, SimpleNamespace())
    if allowed:
        persist.assert_awaited_once()
        assert "-crf 57" in persist.await_args.args[1]
        assert "CRF 57" in answer.await_args.args[1]
    else:
        persist.assert_not_awaited()
        assert "run /crftest again" in answer.await_args.args[1].lower()


@pytest.mark.asyncio
async def test_invalid_programmatic_crf_test_fails_before_source_probe(monkeypatch, tmp_path):
    probe = AsyncMock(side_effect=AssertionError("invalid range must not probe"))
    monkeypatch.setattr(sample_utils, "probe_media_details", probe)
    with pytest.raises(ValueError, match="0..63"):
        await sample_utils.run_crftest("not-acquired", str(tmp_path), [64], template())
    probe.assert_not_awaited()



def test_new_av1_callback_uses_existing_dispatch_and_explicit_gop():
    data = f"crfa_57_{media_trim._crftest_template_id(template())}"
    assert len(data.encode()) < 64
    assert e_callbacks._resolve_callback_handler(data) is e_callbacks.crftest_apply_callback
    base = 'ffmpeg -i "{}" -c:v:0 libsvtav1 -preset 9 -crf:v 42 -g:v 240 "{}"'
    settings = sample_utils.extract_base_encoder_settings(base)
    assert settings["vcodec"] == "libsvtav1"
    assert settings["extra_v_args"] == ["-g", "240"]
    assert sample_utils.parse_crftest_args("", base_template=base)[0] == [40, 42, 44]


@pytest.mark.asyncio
async def test_real_neutral_svt_high_crf_sample_test(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], check=True,
                              capture_output=True, text=True, timeout=10)
    if "libsvtav1" not in encoders.stdout:
        pytest.skip("SVT-AV1 unavailable on host")
    source = tmp_path / "neutral.mkv"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=240x136:rate=24:duration=2",
                    "-c:v", "libx264", "-threads", "1", str(source)],
                   check=True, capture_output=True, timeout=15)
    base = ('ffmpeg -threads 1 -i "{}" -c:v libsvtav1 -preset 9 -crf 55 '
            '-pix_fmt yuv420p10le -svtav1-params lp=1:lookahead=8 -g 96 "{}"')
    report = await sample_utils.run_crftest(str(source), str(tmp_path / "work"), [53, 57],
                                           base, points=1, clip_s=2)
    assert report["vcodec"] == "libsvtav1"
    assert [r["crf"] for r in report["results"]] == [53, 57]
    assert all(r["sample_bytes"] > 0 for r in report["results"])


@pytest.mark.parametrize(('name', 'expected'), [
    ('av1_railway720_uhd8', {'decoder_threads': 1, 'filter_threads': 1, 'encoder_threads': 2}),
    ('av1_railway720_fast', {'decoder_threads': 2, 'filter_threads': 2, 'encoder_threads': 2}),
])
def test_stock_av1_preview_preserves_explicit_lower_thread_caps(name, expected):
    from bot.utils.preset_utils import BUILTIN_PRESETS

    settings = sample_utils.extract_base_encoder_settings(BUILTIN_PRESETS[name]['command'])
    assert settings['thread_caps'] == expected


def test_av1_thread_caps_do_not_promote_legacy_or_automatic_values():
    base = ('ffmpeg -threads 0 -threads:v 1 -i "{}" -filter_threads 0 '
            '-c:v libsvtav1 -threads:v 1 -threads 8 -crf 38 "{}"')
    assert sample_utils.extract_base_encoder_settings(base)['thread_caps'] == {
        'decoder_threads': 1, 'encoder_threads': 1,
    }
    assert sample_utils.extract_base_encoder_settings(base.replace('libsvtav1', 'libx265'))['thread_caps'] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(('active', 'name', 'expected'), [
    (0, 'av1_railway720_uhd8', ('1', '1', '2')),
    (0, 'av1_railway720_fast', ('2', '2', '2')),
    (1, 'av1_railway720_fast', ('1', '1', '2')),
])
async def test_real_named_av1_sample_respects_resource_ceilings(monkeypatch, tmp_path, active, name, expected):
    from bot.utils import telemetry
    from bot.utils.preset_utils import BUILTIN_PRESETS

    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg required')
    encoders = subprocess.run([ffmpeg, '-hide_banner', '-encoders'], check=True,
                              capture_output=True, text=True, timeout=10)
    if 'libsvtav1' not in encoders.stdout:
        pytest.skip('SVT-AV1 unavailable on host')
    source = tmp_path / 'neutral.mkv'
    subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=240x136:rate=24:duration=2',
                    '-c:v', 'libx264', '-threads', '1', str(source)],
                   check=True, capture_output=True, timeout=15)
    monkeypatch.setattr(sample_utils, '_active_encode_count', lambda: active)
    monkeypatch.setattr(telemetry, 'read_container_vcpus', lambda: 2.0)
    calls = []
    real_run = sample_utils._run_crftest_encoder

    async def record(argv):
        calls.append(list(argv))
        return await real_run(argv)

    monkeypatch.setattr(sample_utils, '_run_crftest_encoder', record)
    report = await sample_utils.run_crftest(str(source), str(tmp_path / 'work'), [38],
                                           BUILTIN_PRESETS[name]['command'], points=1, clip_s=2)
    assert report['results'][0]['sample_bytes'] > 0
    argv, = calls
    i = argv.index('-i')
    before, after = argv[:i], argv[i + 2:]
    assert (before[before.index('-threads') + 1], before[before.index('-filter_threads') + 1],
            after[after.index('-threads') + 1]) == expected
    assert after[after.index('-crf') + 1] == '38'
    assert after[after.index('-preset') + 1] == '9'


@pytest.mark.asyncio
async def test_real_stock_av1_sample_uses_enabled_streaming_gop(monkeypatch, tmp_path):
    from bot.utils import intel_settings
    from bot.utils.preset_utils import BUILTIN_PRESETS

    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg or not shutil.which('ffprobe'):
        pytest.skip('FFmpeg required')
    encoders = subprocess.run([ffmpeg, '-hide_banner', '-encoders'], check=True,
                              capture_output=True, text=True, timeout=10)
    if 'libsvtav1' not in encoders.stdout:
        pytest.skip('SVT-AV1 unavailable on host')
    source = tmp_path / 'neutral.mkv'
    subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=240x136:rate=24:duration=2',
                    '-c:v', 'libx264', '-threads', '1', str(source)],
                   check=True, capture_output=True, timeout=15)
    monkeypatch.setattr(intel_settings, 'get_runtime_flag', lambda key: key == 'stream_faststart_gop')
    calls = []
    real_run = sample_utils._run_crftest_encoder

    async def record(argv):
        calls.append(list(argv))
        return await real_run(argv)

    monkeypatch.setattr(sample_utils, '_run_crftest_encoder', record)
    report = await sample_utils.run_crftest(
        str(source), str(tmp_path / 'work'), [38],
        BUILTIN_PRESETS['av1_railway720_hq_lowmem']['command'], points=1, clip_s=2,
    )
    argv, = calls
    assert argv[argv.index('-g') + 1] == '96'
    assert report['sample_gop'] == 96
    assert 'GOP: 96 frames' in sample_utils.format_crftest_report(report, 'neutral.mkv')
    assert report['results'][0]['sample_bytes'] > 0


@pytest.mark.parametrize(('fps', 'streaming', 'cap_enabled', 'cap', 'expected'), [
    (24, True, False, 60, 96),
    (30, True, True, 30, 120),
    (60, True, False, 30, 240),
    (120, True, False, 60, 300),
    (1e308, True, False, 60, 300),
    (5, True, False, 60, 24),
    (30, False, False, 60, None),
    (60, True, True, 30, None),
    (30, True, True, None, None),
    (None, True, False, 60, None),
    (float('nan'), True, False, 60, None),
])
def test_stock_sample_gop_matches_known_unchanged_cadence(
    monkeypatch, fps, streaming, cap_enabled, cap, expected,
):
    from bot.utils import intel_settings
    from bot.utils.preset_utils import BUILTIN_PRESETS

    flags = {'stream_faststart_gop': streaming, 'smart_fps_cap': cap_enabled}
    monkeypatch.setattr(intel_settings, 'get_runtime_flag', flags.__getitem__)
    monkeypatch.setattr(intel_settings, 'get_runtime_media_setting', lambda *_: cap)
    stock = BUILTIN_PRESETS['av1_railway720_fast']['command']
    assert sample_utils._stock_av1_sample_gop(stock, {'fps': fps}) == expected
    custom = stock.replace('-preset 9', '-preset 9 -g 48')
    assert sample_utils._stock_av1_sample_gop(custom, {'fps': fps}) is None
