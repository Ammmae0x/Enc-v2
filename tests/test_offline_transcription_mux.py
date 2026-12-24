"""Local remux regressions; no models or external media are required."""
import hashlib
import json
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

from scripts.transcribe_video import main


def run(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=20)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools unavailable")
class OfflineTranscriptionMuxTests(unittest.TestCase):
    def test_embedded_track_preserves_original_packets_and_existing_subtitle(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mkv"
            wav = root / "silence.wav"
            subtitle = root / "original.srt"
            with wave.open(str(wav), "wb") as stream:
                stream.setnchannels(1)
                stream.setsampwidth(2)
                stream.setframerate(16000)
                stream.writeframes(bytes(16000 * 2 * 3))
            subtitle.write_text("1\n00:00:00,500 --> 00:00:01,500\nOriginal\n", encoding="utf-8")
            run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                "color=c=black:s=32x32:r=10:d=3", "-i", str(wav), "-i", str(subtitle),
                "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "mpeg4", "-c:a", "copy",
                "-c:s", "copy", "-metadata:s:s:0", "language=fra", str(source))
            before = hashlib.sha256(source.read_bytes()).hexdigest()
            args = [str(source), "--model", str(root), "--output-dir", str(root), "--embed-mkv"]
            def captions(_args, output):
                (output / "captions.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nEnglish test\n", encoding="utf-8")
                (output / "transcript.txt").write_text("English test\n", encoding="utf-8")
                return {"duration": 3, "cues": 1}
            output = root / "source.with-en.mkv"
            stdout = StringIO()
            with patch("scripts.transcribe_video.supervise", captions), redirect_stdout(stdout):
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(stdout.getvalue())["embed_mkv"], "created")
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)
            def packets(path, stream):
                return run("ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
                           "-map", stream, "-c", "copy", "-f", "hash", "-hash", "sha256", "-")
            for selection in ("0:v:0", "0:a:0", "0:s:0"):
                self.assertEqual(packets(source, selection), packets(output, selection))
            streams = json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json",
                                     str(output)))["streams"]
            self.assertEqual([s["codec_type"] for s in streams], ["video", "audio", "subtitle", "subtitle"])
            self.assertEqual(streams[2]["tags"]["language"], "fra")
            self.assertEqual(streams[3]["tags"]["language"], "eng")
            self.assertEqual(streams[3]["disposition"]["default"], 0)
            extracted = run("ffmpeg", "-v", "error", "-i", str(output), "-map", "0:s:1", "-f", "srt", "-")
            self.assertIn(b"00:00:01,000 --> 00:00:02,000", extracted)
            self.assertIn(b"English test", extracted)
            # Exclusive targets: a repeated run never replaces the output.
            with patch("scripts.transcribe_video.supervise", side_effect=AssertionError("must not start")), redirect_stderr(StringIO()):
                self.assertEqual(main(args), 1)

    def test_empty_and_failed_remux_do_not_leave_partial_video(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "sample.mkv"
            source.touch()
            args = [str(source), "--model", str(root), "--output-dir", str(root), "--embed-mkv"]
            def no_speech(_args, output):
                (output / "captions.srt").touch()
                (output / "transcript.txt").touch()
                return {"duration": 3, "cues": 0}
            with patch("scripts.transcribe_video.subtitle_mux_plan", return_value=0), \
                 patch("scripts.transcribe_video.supervise", no_speech), \
                 patch("scripts.transcribe_video.embed_subtitles", side_effect=AssertionError("no speech")), \
                 redirect_stdout(StringIO()):
                self.assertEqual(main(args), 0)
            self.assertFalse((root / "sample.with-en.mkv").exists())
            self.assertTrue((root / "sample.srt").exists())
            (root / "sample.srt").unlink()
            (root / "sample.txt").unlink()
            def speech(_args, output):
                no_speech(_args, output)
                return {"duration": 3, "cues": 1}
            with patch("scripts.transcribe_video.subtitle_mux_plan", return_value=0), \
                 patch("scripts.transcribe_video.supervise", speech), \
                 patch("scripts.transcribe_video.embed_subtitles", side_effect=RuntimeError("remux error")), \
                 redirect_stderr(StringIO()):
                self.assertEqual(main(args), 1)
            self.assertEqual(list(root.iterdir()), [source])
