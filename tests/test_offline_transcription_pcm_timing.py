"""Real local FFmpeg regression for delayed PCM and optional STT preprocessing.

The fixture contains numerical marker samples, not speech or downloaded media.
No model or optional Python runtime is required.
"""
import shutil
import struct
import subprocess
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from scripts.transcribe_video import (
    RATE,
    decode_pcm_bytes,
    probe_audio,
    stage_pcm_windows,
    windows,
)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
class OfflineTranscriptionPcmTimingTests(unittest.TestCase):
    def test_delayed_stereo_recovery_and_gain_keep_window_sample_timing(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 25 seconds of known opposite-polarity PCM markers, delayed
            # five seconds behind a 30-second silent visual track.
            count = 25 * RATE
            pattern = tuple(range(1, 98))
            repetitions = (count + len(pattern) - 1) // len(pattern)
            left = (struct.pack("<97h", *pattern) * repetitions)[:count * 2]
            pairs = tuple(x for n in pattern for x in (n, -n))
            stereo = (struct.pack("<194h", *pairs) * repetitions)[:count * 4]
            boosted_left = (struct.pack("<97h", *(n * 32 for n in pattern)) * repetitions)[:count * 2]
            source = root / "markers.wav"
            with wave.open(str(source), "wb") as stream:
                stream.setnchannels(2)
                stream.setsampwidth(2)
                stream.setframerate(RATE)
                stream.writeframes(stereo)
            media = root / "delayed.mkv"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                 "-i", "color=c=black:s=32x32:r=10:d=30", "-itsoffset", "5",
                 "-i", str(source), "-map", "0:v:0", "-map", "1:a:0",
                 "-c:v", "mpeg4", "-c:a", "copy", str(media)],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20, check=True,
            )
            duration, channels = probe_audio(media, 0, 60, "recover")
            self.assertEqual((duration, channels), (30.0, 2))
            raw_expected = bytes(5 * RATE * 2) + left
            boosted_expected = bytes(5 * RATE * 2) + boosted_left
            stats = {"recovered_windows": 0, "boosted_windows": 0}
            for start, end, _, _ in windows(duration, 24):
                with self.subTest(start=start, end=end):
                    a, b = round(start * RATE) * 2, round(end * RATE) * 2
                    mixed = decode_pcm_bytes(media, 0, start, end)
                    self.assertEqual(mixed, bytes(b - a))
                    recovered = decode_pcm_bytes(media, 0, start, end, "recover")
                    self.assertEqual(recovered, raw_expected[a:b])
                    boosted = decode_pcm_bytes(
                        media, 0, start, end, "recover", stats=stats, quiet_boost=True
                    )
                    self.assertEqual(boosted, boosted_expected[a:b])
                    self.assertEqual(len(boosted), len(recovered))
            self.assertEqual(stats["recovered_windows"], 2)
            self.assertEqual(stats["boosted_windows"], 2)

            staging = root / "staged"
            staging.mkdir()
            args = SimpleNamespace(audio_track=0, audio_channel="recover", quiet_boost=True)
            metrics = {}
            with patch('scripts.transcribe_video.staging_filesystem_type', return_value='ext2/ext3'):
                entries = stage_pcm_windows(args, media, duration, 24, staging, stats=metrics)
            for (start, end, _, _), (path, length, silent) in zip(windows(duration, 24), entries):
                a, b = round(start * RATE) * 2, round(end * RATE) * 2
                self.assertFalse(silent)
                self.assertEqual(path.read_bytes(), boosted_expected[a:b])
                self.assertEqual(length, b - a)
            self.assertEqual(metrics["staged_pcm_windows"], 2)


if __name__ == "__main__":
    unittest.main()
