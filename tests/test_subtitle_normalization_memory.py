"""Large neutral captions should not require a whole-file UTF-8 allocation."""

import gc
import os
import tracemalloc

import pytest

from bot.utils.sub_utils import _stage_utf8_subtitle_file


@pytest.mark.parametrize("same_path", [False, True])
def test_large_plain_utf8_staging_preserves_bytes_with_bounded_allocations(tmp_path, same_path):
    source = tmp_path / "source.srt"
    destination = source if same_path else tmp_path / "target.srt"
    # Ensure a multibyte character crosses a typical 64 KiB read boundary.
    raw = b"a" * 65535 + "é日本語\r\n".encode() + b"Neutral caption.\r\n" * 300000
    source.write_bytes(raw)
    os.utime(source, (123456, 123456))
    gc.collect()
    tracemalloc.start()
    try:
        _stage_utf8_subtitle_file(str(source), str(destination))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024 * 1024
    assert destination.read_bytes() == raw
    assert source.read_bytes() == raw
    assert destination.stat().st_mtime_ns == source.stat().st_mtime_ns


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32"])
def test_large_legacy_subtitle_still_normalizes(tmp_path, encoding):
    source = tmp_path / "source.srt"
    destination = tmp_path / "target.srt"
    text = "1\r\n00:00:00,000 --> 00:00:01,000\r\nNeutral café.\r\n" * 30000
    payload = text.encode(encoding)
    source.write_bytes(payload)
    _stage_utf8_subtitle_file(str(source), str(destination))
    assert source.read_bytes() == payload
    assert destination.read_bytes() == text.encode("utf-8")


def test_invalid_late_utf8_byte_uses_existing_charset_fallback(tmp_path, monkeypatch):
    import charset_normalizer
    source = tmp_path / "source.srt"
    destination = tmp_path / "target.srt"
    raw = b"Neutral line\r\n" * 100000 + b"\xe9"
    source.write_bytes(raw)
    seen = []

    def detector(data, **kwargs):
        seen.append(len(data))
        class Result:
            def best(self):
                return None
        return Result()

    monkeypatch.setattr(charset_normalizer, "from_bytes", detector)
    _stage_utf8_subtitle_file(str(source), str(destination))
    assert seen == [len(raw)]
    assert destination.read_bytes() == raw.decode("cp1256").encode("utf-8")
