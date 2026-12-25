"""An explicit operator flag enables the separate VAD only for staged Low RAM."""
import json
from unittest.mock import AsyncMock, patch

import pytest

from bot.utils import autosub_utils as a


@pytest.mark.parametrize("profile", ["standard", "low_ram", "ultra_low_ram"])
@pytest.mark.parametrize("env", [None, "0", "false", "true", "1"])
def test_separate_vad_request_is_explicit_and_profile_scoped(monkeypatch, profile, env):
    if env is None:
        monkeypatch.delenv("AUTOSUB_LOW_RAM_STAGED_VAD", raising=False)
    else:
        monkeypatch.setenv("AUTOSUB_LOW_RAM_STAGED_VAD", env)
    cfg = a.resolve_stt_config(profile)
    assert cfg["staged_vad_requested"] == (profile == "low_ram" and env == "1")
    assert "--staged-vad" not in a._build_transcribe_argv("neutral.wav", "/out", cfg)


@pytest.mark.parametrize("duration,env,ack,expected", [
    (30, "1", True, False), (180, "1", True, False),
    (181, "0", True, False), (181, "1", True, True),
    (10800, "1", True, True), (181, "1", False, None),
    (181, "1", "float_reserve", None),
])
async def test_separate_vad_exact_long_preflight_and_execution(tmp_path, monkeypatch, duration, env, ack, expected):
    source = tmp_path / "neutral.wav"
    source.touch()
    dest = tmp_path / "out"
    dest.mkdir()
    monkeypatch.setenv("AUTOSUB_LOW_RAM_MODEL", "/local-tiny")
    monkeypatch.setenv("AUTOSUB_MEMORY_MIB", "340")
    monkeypatch.setenv("AUTOSUB_LOW_RAM_STAGED_VAD", env)
    from bot.config import conf
    monkeypatch.setattr(conf, "DISK_MIN_FREE_GB", 3.5)

    async def run(argv, **kwargs):
        staged = "--staged-pcm" in argv
        vad = "--staged-vad" in argv
        if "--preflight" in argv:
            return 0, json.dumps({
                "status": "preflight_passed", "profile": "accurate",
                "duration": duration, "staged_pcm": staged,
                "staging_max_bytes": 1000 if staged else None,
                "staged_vad": bool(vad and ack),
                "vad_metadata_reserve_mib": (8.0 if ack == "float_reserve" else 8) if vad and ack else None,
                "wall_timeout_seconds": 900,
            }), ""
        (dest / "neutral.srt").write_text("test")
        return 0, "", ""

    runner = AsyncMock(side_effect=run)
    with patch.object(a, "run_subprocess_exec", runner):
        srt, cleanup = await a.generate_auto_sub_srt(str(source), out_dir=str(dest), model_profile="low_ram")
    assert cleanup is None
    commands = [c.args[0] for c in runner.await_args_list]
    assert "--staged-vad" not in commands[0]
    if expected is None:
        assert srt is None and len(commands) == 2 and all("--preflight" in c for c in commands)
    else:
        assert srt and (("--staged-vad" in commands[-1]) is expected)
        if expected:
            assert "--staged-vad" in commands[1] and "--staged-pcm" in commands[-1]
            assert commands[-1][commands[-1].index("--staging-reserve-mib")+1] == "3584"
            assert commands[-1][commands[-1].index("--memory-mib")+1] == "340"


def test_logs_include_only_known_numeric_vad_stage():
    row = {"sampled_tree_peak_mib": 129.4, "minimum_raw_headroom_mib": None, "samples": 7}
    with patch.object(a.LOGS, "info") as log:
        a._log_stage_memory(json.dumps({"sampled_stage_memory": {"vad_preparation": row, "bad": row}}))
    log.assert_called_once_with("[autosub] Sampled stage memory | %s",
                                "vad_preparation: peak=129.4 MiB raw_headroom=unknown samples=7")
