"""MediaProfile invalidates when new bytes have the old size and timestamp."""

import os
import shutil
import wave

import pytest

from bot.utils.media_profile import probe_media_profile


def write_sample(path, rate):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(bytes(16000))


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe is required")
@pytest.mark.parametrize("atomic_replace", [True, False])
async def test_probe_does_not_reuse_metadata_for_same_size_and_mtime(tmp_path, atomic_replace):
    source = tmp_path / "sample.wav"
    write_sample(source, 8000)
    prior_stat = source.stat()
    first = await probe_media_profile(str(source), raise_on_error=True)
    assert first["duration"] == pytest.approx(1.0)

    if atomic_replace:
        replacement = tmp_path / "replacement.wav"
        write_sample(replacement, 16000)
        os.replace(replacement, source)
    else:
        write_sample(source, 16000)
    os.utime(source, ns=(prior_stat.st_atime_ns, prior_stat.st_mtime_ns))
    after_stat = source.stat()
    assert (after_stat.st_size, after_stat.st_mtime_ns) == (prior_stat.st_size, prior_stat.st_mtime_ns)

    second = await probe_media_profile(str(source), raise_on_error=True)
    assert second["duration"] == pytest.approx(0.5)
