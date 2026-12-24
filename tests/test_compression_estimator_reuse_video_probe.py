"""Audio-only template variations need no duplicate local video encode."""
from unittest.mock import AsyncMock

import pytest

from bot.utils import history_utils, preset_utils, sample_utils, target_size


@pytest.mark.parametrize("variant,expected_calls", [
    ("audio", ["fast", "10bit"]),
    ("audio_10bit", ["fast", "10bit"]),
    ("missing", ["fast", "10bit", "active"]),
    ("video", ["fast", "10bit", "active"]),
    ("failed", ["fast", "10bit", "active"]),
    ("replaced", ["fast", "10bit", "active"]),
])
async def test_estimator_reuses_only_successful_identical_local_video_probe(
    tmp_path, monkeypatch, variant, expected_calls
):
    source = tmp_path / "input.mkv"
    if variant != "missing":
        source.write_bytes(b"synthetic video placeholder")
    meta = {
        "duration": 60.0, "width": 1280, "height": 720, "size_bytes": 8_000_000, "has_audio": True,
        "audio_streams": [{"index": 1, "codec_name": "aac", "channels": 2, "bit_rate": "192000"}],
    }
    monkeypatch.setattr(sample_utils, "probe_media_details", AsyncMock(return_value=meta))
    monkeypatch.setattr(history_utils, "estimate_job_seconds", lambda *a, **kw: (42.0, False))
    base_key = "10bit" if variant == "audio_10bit" else "fast"
    base = preset_utils.BUILTIN_PRESETS[f"hevc720_{base_key}"]["command"]
    active = base.replace("-b:a 96k", "-b:a 64k")
    if variant == "video":
        active = active.replace("-crf 28", "-crf 30")
    calls = []

    async def probe(_src, _args, _flag, _slices, _crf, _dir, tag, **_kw):
        calls.append(tag)
        if variant == "failed" and tag == "fast":
            raise RuntimeError("unavailable")
        if variant == "replaced" and tag == "10bit":
            source.write_bytes(b"replacement input with changed size")
        return 100_000 if tag == "10bit" or (tag == "active" and base_key == "10bit") else 120_000

    monkeypatch.setattr(target_size, "_run_probe_slices", probe)
    report = await sample_utils.run_compression_estimator(
        str(source), str(tmp_path / "est"), active_template=active
    )
    assert calls == expected_calls
    rows = {row["key"]: row for row in report["results"]}
    assert rows["active"]["eta_seconds"] == 42.0
    audio_bytes = target_size._estimate_audio_bytes(active, 60.0, meta)
    total = (100_000 if base_key == "10bit" else 120_000) * 10 + audio_bytes
    assert rows["active"]["projected_bytes"] == total + round(total * 0.02)
    if variant != "failed":
        assert rows["active"]["projected_bytes"] < rows[base_key]["projected_bytes"]
    else:
        assert report["failed_profiles"] == {"fast": "Fast (720p 8-bit)"}
    assert not list((tmp_path / "est").glob("est_*"))
