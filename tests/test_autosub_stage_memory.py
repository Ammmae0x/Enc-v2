"""Low-memory diagnostics must be bounded, optional and not expose worker text."""
import json
from unittest.mock import patch

import pytest

from bot.utils import autosub_utils as a


@pytest.mark.parametrize("profile", ["standard", "low_ram", "ultra_low_ram"])
def test_stage_memory_only_for_low_memory_execution(profile):
    cfg = a.resolve_stt_config(profile)
    assert "--stage-memory" not in a._build_transcribe_argv("a.wav", "/out", cfg, preflight=True)
    argv = a._build_transcribe_argv("a.wav", "/out", cfg)
    assert ("--stage-memory" in argv) == (profile != "standard")
    assert "--progress" not in argv


def test_stage_memory_logs_numeric_whitelist_only():
    row = {"sampled_tree_peak_mib": 48.2, "minimum_raw_headroom_mib": None, "samples": 7}
    report = {"sampled_stage_memory": {
        "audio_preparation": row, "model_load": dict(row, minimum_raw_headroom_mib=311.5),
        "invalid SECRET": row, "recognition": dict(row, samples=True),
        "finalize": dict(row, sampled_tree_peak_mib=float("nan")),
        "probe": dict(row, sampled_tree_peak_mib=10**400),
        "transition": dict(row, minimum_raw_headroom_mib="SECRET"),
    }}
    with patch.object(a.LOGS, "info") as log:
        a._log_stage_memory(json.dumps(report))
    log.assert_called_once_with(
        "[autosub] Sampled stage memory | %s",
        "audio_preparation: peak=48.2 MiB raw_headroom=unknown samples=7 | "
        "model_load: peak=48.2 MiB raw_headroom=311.5 samples=7",
    )


@pytest.mark.parametrize("stdout", [None, "", "garbage", "{}", "[]", " " * 8193, '{"sampled_stage_memory": []}'])
def test_bad_metrics_never_break_subtitles(stdout):
    with patch.object(a.LOGS, "info") as log:
        a._log_stage_memory(stdout)
    log.assert_not_called()


async def test_successful_low_memory_logs_without_changing_sidecar(tmp_path, monkeypatch):
    source = tmp_path / "neutral.wav"
    source.touch()
    dest = tmp_path / "out"
    dest.mkdir()
    monkeypatch.setenv("AUTOSUB_LOW_RAM_MODEL", "/local-tiny")
    row = {"sampled_tree_peak_mib": 355, "minimum_raw_headroom_mib": 200, "samples": 12}

    async def run(argv, **kwargs):
        if "--preflight" in argv:
            assert "--stage-memory" not in argv
            return 0, json.dumps({"status": "preflight_passed", "wall_timeout_seconds": 90}), ""
        assert "--stage-memory" in argv and "--progress" not in argv
        (dest / "neutral.srt").write_text("test")
        (dest / "neutral.txt").write_text("test")
        return 0, json.dumps({"sampled_stage_memory": {"recognition": row}}), ""

    with patch.object(a, "run_subprocess_exec", side_effect=run), patch.object(a, "_log_stage_memory", wraps=a._log_stage_memory) as logged:
        result, cleanup = await a.generate_auto_sub_srt(str(source), out_dir=str(dest), model_profile="low_ram")
    assert result == str(dest / "neutral.srt") and cleanup is None
    assert (dest / "neutral.srt").read_text() == "test"
    assert not (dest / "neutral.txt").exists()
    logged.assert_called_once()
