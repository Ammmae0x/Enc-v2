"""Long Auto-Sub jobs keep a bounded duration-aware worker deadline."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.utils import autosub_utils
from scripts.transcribe_video import time_budget


class AutoSubLongDurationTest(unittest.IsolatedAsyncioTestCase):
    def test_default_admits_three_hours_and_honors_shorter_override(self):
        with patch.dict("os.environ", {}, clear=True), patch("bot.config.conf", SimpleNamespace()):
            self.assertEqual(autosub_utils.resolve_stt_config()["max_duration"], 14400)
            for value, expected in (("3600", 3600), ("36000", 14400), ("invalid", 14400)):
                with self.subTest(value=value), patch.dict("os.environ", {"AUTOSUB_MAX_DURATION": value}):
                    self.assertEqual(autosub_utils.resolve_stt_config()["max_duration"], expected)

    async def test_worker_uses_duration_budget_and_respects_explicit_cap(self):
        for plan, caller_timeout, expected in (
            (time_budget(10800), None, 10920),
            (time_budget(7200), None, 7320),
            (time_budget(30), None, 900),
            (time_budget(10800), 500, 500),
            (time_budget(30), 2000, 900),
            (None, None, 600),
            (True, None, 600),
            (float("inf"), None, 600),
            (43201, None, 600),
        ):
            with (
                self.subTest(plan=plan, caller_timeout=caller_timeout),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                source = root / "neutral.mp4"
                source.touch()
                dest = root / "sidecars"
                dest.mkdir()
                config = {
                    "backend": "faster-whisper",
                    "model": "/model",
                    "memory_mib": 416,
                    "max_duration": 14400,
                }

                async def run(argv, **kwargs):
                    if "--preflight" in argv:
                        return 0, json.dumps({"status": "preflight_passed", "wall_timeout_seconds": plan}), ""
                    (dest / "neutral.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
                    return 0, "", ""

                runner = AsyncMock(side_effect=run)
                extra = {} if caller_timeout is None else {"timeout": caller_timeout}
                with (
                    patch.object(autosub_utils, "resolve_stt_config", return_value=config),
                    patch.object(autosub_utils, "run_subprocess_exec", runner),
                ):
                    result, cleanup = await autosub_utils.generate_auto_sub_srt(
                        str(source), out_dir=str(dest), model_profile="low_ram", **extra
                    )
                self.assertIsNotNone(result)
                self.assertIsNone(cleanup)
                self.assertEqual(runner.await_count, 2)
                self.assertEqual(runner.await_args_list[1].kwargs["timeout"], expected)
                for call in runner.await_args_list:
                    argv = call.args[0]
                    self.assertEqual(argv[argv.index("--memory-mib") + 1], "416")
                    self.assertEqual(argv[argv.index("--max-duration") + 1], "14400")
