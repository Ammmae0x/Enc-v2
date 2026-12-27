"""Linux RSS measurements use a fresh, isolated interpreter for reproducibility."""
import subprocess
import sys

import pytest

from bot.utils import telemetry
from bot.workers.encoders.encode_progress import (
    FFmpegProgressParser, FFmpegProgressState, StderrProgressParser,
)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux peak RSS in KiB")
def test_import_budget():
    code = """
import os, resource, sys
sys.path.insert(0, os.getcwd())
from bot.workers.auto import transcode, pipeline
from bot.workers.encoders import encode
print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
"""
    result = subprocess.run([sys.executable, "-I", "-c", code], timeout=45,
                            capture_output=True, check=True, text=True)
    peak = int(result.stdout.splitlines()[-1])
    print(f"Isolated peak RSS {peak} KiB")
    assert peak < 128 * 1024


def test_progress_churn(monkeypatch):
    monkeypatch.setattr(telemetry, "_mem_ewma_pressure", {})
    state = FFmpegProgressState()
    readers = (FFmpegProgressParser(), StderrProgressParser())
    for parser in readers:
        parser.feed_chunk(b"x" * 65536, state)
        assert len(parser._buffer) <= 16384
    before = telemetry._self_rss_bytes()
    for job in range(500):
        state.update(str(job), "test", source="stdout")
        telemetry._attach_smoothed_pressure((str(job), "/", False), {"pct": 20})
        current = FFmpegProgressState()
        FFmpegProgressParser().feed_chunk(b"frame=25\nprogress=end\n", current)
        assert current.frame == 25
    assert len(state.raw_fields) == 64
    assert len(telemetry._mem_ewma_pressure) == 16
    if before:
        assert telemetry._self_rss_bytes() - before < 8 * 1024**2
