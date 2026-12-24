"""Pure regression coverage; no model, media download, or optional imports."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from scripts.transcribe_video import cgroup_available_mib, owned_cues, render_cues, windows


class OfflineTranscriptionTests(unittest.TestCase):
    def test_windows_cover_entire_source_with_bounded_context(self):
        plan = list(windows(103))
        self.assertEqual(plan, [(0, 48, 0, 45), (42, 93, 45, 90), (87, 103, 90, 103)])
        with self.assertRaises(ValueError):
            list(windows(float("nan")))

    def test_context_words_have_one_owner(self):
        word = lambda a, b, t: SimpleNamespace(start=a, end=b, word=t)
        # Same absolute words emitted by both overlapping model windows.
        first = SimpleNamespace(words=[word(43, 44, " good"), word(45, 46, " morning")])
        second = SimpleNamespace(words=[word(1, 2, " good"), word(3, 4, " morning")])
        cues = list(owned_cues([first], 0, 48, 0, 45))
        cues.extend(owned_cues([second], 42, 93, 45, 90))
        self.assertEqual(cues, [(43, 44, "good"), (45, 46, "morning")])

    def test_missing_and_invalid_word_timestamps_are_ignored(self):
        words = [SimpleNamespace(start=None, end=1, word="bad"),
                 SimpleNamespace(start=2, end=float("nan"), word="invalid"),
                 SimpleNamespace(start=4, end=3, word="bad")]
        self.assertEqual(list(owned_cues([SimpleNamespace(words=words)], 0, 5, 0, 5)), [])

    def test_monotonic_srt_and_plain_text(self):
        srt, text, count = render_cues([(0.2, 1.2, "Hello"), (1, 2, "world"), (1, 1.1, "skip")])
        self.assertIn("00:00:00,200 --> 00:00:01,200", srt)
        self.assertIn("00:00:01,200 --> 00:00:02,000", srt)
        self.assertEqual((text, count), ("Hello\nworld\n", 2))
        self.assertEqual(render_cues([]), ("", "", 0))

    def test_finite_container_headroom(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(cgroup_available_mib(root))
            (root / "memory.max").write_text(str(1024 * 1024**2))
            (root / "memory.current").write_text(str(384 * 1024**2))
            self.assertEqual(cgroup_available_mib(root), 640)
            (root / "memory.max").write_text("max")
            self.assertIsNone(cgroup_available_mib(root))


if __name__ == "__main__":
    unittest.main()
