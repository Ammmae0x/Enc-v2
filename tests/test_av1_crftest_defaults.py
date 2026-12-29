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
