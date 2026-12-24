"""Regression for an explicit, local, model-free smoke-test harness."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

from scripts import check_stt_runtime as smoke


class SttRuntimeSmokeTests(unittest.TestCase):
    def set_up_files(self, root):
        for name in ("whisper-cli", smoke.MODEL_NAME, smoke.VAD_NAME):
            (root / name).write_bytes(b"fixture")
        (root / "whisper-cli").chmod(0o700)

    def test_smoke_rejects_wrong_model_without_running_engine(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.set_up_files(root)
            with self.assertRaisesRegex(ValueError, "pinned SHA-256"):
                smoke.smoke_test(root, run=lambda _: self.fail("engine must not start"))

    def test_smoke_uses_silence_only_and_requires_measured_success(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.set_up_files(root)
            workspaces = []
            def run(args):
                source = Path(args[0])
                workspaces.append(source.parent)
                self.assertNotEqual(source.parent, root)
                self.assertIn("--memory-mib", args)
                self.assertEqual(args[args.index("--memory-mib") + 1], "512")
                self.assertEqual(args[args.index("--timeout") + 1], "90")
                with wave.open(str(source), "rb") as media:
                    self.assertEqual(media.getnframes(), 4 * 16000)
                    self.assertEqual(set(media.readframes(media.getnframes())), {0})
                source.with_suffix(".srt").touch()
                source.with_suffix(".txt").touch()
                print(json.dumps({"duration": 4, "cues": 0, "silent_windows_skipped": 0,
                                  "sampled_tree_peak_mib": 482.5}))
                return 0
            report = smoke.smoke_test(root, run=run, digest=lambda _: smoke.MODEL_SHA256)
            self.assertTrue(report["model_invoked"])
            self.assertFalse(report["automatic_available"])
            self.assertEqual(report["sampled_tree_peak_mib"], 482.5)
            self.assertFalse(workspaces[0].exists())

    def test_failed_or_incomplete_run_never_claims_ready(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.set_up_files(root)
            digest = lambda _: smoke.MODEL_SHA256
            with self.assertRaisesRegex(RuntimeError, "resource guard"):
                smoke.smoke_test(root, run=lambda _: 1, digest=digest)
            def incomplete(_):
                print(json.dumps({"duration": 4, "cues": 0, "silent_windows_skipped": 1}))
                return 0
            with self.assertRaisesRegex(RuntimeError, "silence result"):
                smoke.smoke_test(root, run=incomplete, digest=digest)


if __name__ == "__main__":
    unittest.main()
