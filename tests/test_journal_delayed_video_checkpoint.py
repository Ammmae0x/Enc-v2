"""Checkpoint probes look for late video packets on the primary track timeline."""

import shutil
import subprocess

import pytest

from bot.utils.journal_utils import probe_checkpoint_media


@pytest.mark.parametrize("video_start", [0, 12])
def test_checkpoint_accepts_intact_video_with_longer_audio(tmp_path, video_start):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg tools not installed")
    filename = tmp_path / "finished.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error",
            "-itsoffset", str(video_start), "-f", "lavfi", "-i", "testsrc2=s=64x64:r=12:d=6",
            "-f", "lavfi", "-i", "sine=d=25", "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(filename),
        ],
        check=True, timeout=20,
    )
    assert probe_checkpoint_media(str(filename))


def test_checkpoint_still_rejects_missing_packets_near_actual_video_end(monkeypatch):
    from types import SimpleNamespace

    def probe(argv, **kwargs):
        if "-read_intervals" not in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=b'{"format":{"duration":"25","start_time":"0","format_name":"mp4"},'
                b'"streams":[{"codec_type":"video","start_time":"12","duration":"6"}]}',
            )
        assert argv[argv.index("-read_intervals") + 1] == "16.0000%19.0000"
        return SimpleNamespace(returncode=0, stdout=b'{"packets":[{"pts_time":"14"}]}')

    monkeypatch.setattr(subprocess, "run", probe)
    assert not probe_checkpoint_media("synthetic.mp4")
