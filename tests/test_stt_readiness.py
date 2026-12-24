"""Read-only STT prerequisites without invoking any model or input media."""

import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "stt_readiness", Path(__file__).resolve().parents[1] / "bot/utils/stt_readiness.py"
)
stt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stt)


class SttReadinessTests(unittest.TestCase):
    def test_unconfigured_and_missing(self):
        self.assertEqual(stt.local_stt_readiness(env={})["status"], "not_configured")
        with TemporaryDirectory() as tmp:
            result = stt.local_stt_readiness(env={"ENC_STT_RUNTIME_DIR": tmp})
            self.assertEqual(result["status"], "files_missing")
            self.assertNotIn(tmp, str(result))
            self.assertFalse(result["automatic_available"])

    def test_files_and_headroom_never_claim_inference_ready(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            volume = root / "runtime"
            volume.mkdir()
            cgroup = root / "cgroup"
            cgroup.mkdir()
            for name in stt.RUNTIME_FILES:
                (volume / name).write_text("synthetic fixture", encoding="utf-8")
            env = {"ENC_STT_RUNTIME_DIR": str(volume)}
            def check():
                return stt.local_stt_readiness(env=env, cgroup_root=cgroup)
            self.assertEqual(check()["status"], "files_unusable")
            (volume / stt.RUNTIME_FILES[0]).chmod(0o700)
            with patch.object(stt.shutil, "which", return_value=None):
                self.assertEqual(check()["status"], "ffmpeg_missing")
            with patch.object(stt.shutil, "which", return_value="/usr/bin/ffmpeg"):
                self.assertEqual(check()["status"], "memory_unknown")
                (cgroup / "memory.max").write_text(str(1024 * 1024**2))
                (cgroup / "memory.current").write_text(str(385 * 1024**2))
                self.assertEqual(check()["status"], "memory_low")
                (cgroup / "memory.current").write_text(str(384 * 1024**2))
                result = check()
                self.assertEqual(result["status"], "prerequisites_present")
                self.assertFalse(result["model_loaded"])
                self.assertFalse(result["automatic_available"])
                self.assertNotIn(str(volume), str(result))

    def test_v1_and_unlimited_budget(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "memory").mkdir()
            (root / "memory.max").write_text("max")
            (root / "memory/memory.limit_in_bytes").write_text(str(1024**3))
            (root / "memory/memory.usage_in_bytes").write_text(str(256 * 1024**2))
            self.assertEqual(stt._memory_headroom_mib(root), 768)
            (root / "memory/memory.limit_in_bytes").write_text(str(2**62))
            self.assertIsNone(stt._memory_headroom_mib(root))
