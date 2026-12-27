"""Large identified caption encodings normalize without full-file allocations."""

import gc
import tracemalloc

import pytest

from bot.utils.sub_utils import _stage_utf8_subtitle_file


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("same_path", [False, True])
def test_large_identified_caption_bounded_memory(tmp_path, encoding, same_path):
    source = tmp_path / "source.srt"
    destination = source if same_path else tmp_path / "target.srt"
    # ASCII-heavy prefix matches BOM-less UTF-16 detection, later text contains
    # astral/multibyte characters and CRLF crossing decoder chunk boundaries.
    text = "a" * 2049 + "1\r\n00:00:00,000 --> 00:00:01,000\r\nNeutral café 日本語 🙂.\r\n" * 80000
    raw = text.encode(encoding)
    expected = text.encode("utf-8")
    source.write_bytes(raw)
    if not same_path:
        destination.write_bytes(b"old")
    gc.collect()
    tracemalloc.start()
    try:
        _stage_utf8_subtitle_file(str(source), str(destination))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024 * 1024
    assert destination.read_bytes() == expected
    if not same_path:
        assert source.read_bytes() == raw
    assert set(tmp_path.iterdir()) == {source, destination}


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_late_invalid_bom_falls_back_without_partial_destination(tmp_path, monkeypatch, encoding):
    import charset_normalizer

    source = tmp_path / "source.srt"
    destination = tmp_path / "target.srt"
    raw = ("Neutral line\r\n" * 100000).encode(encoding) + b"\xff"
    source.write_bytes(raw)
    destination.write_bytes(b"original target")
    seen = []

    class Result:
        def best(self):
            return None

    def detector(data, **kwargs):
        seen.append(len(data))
        assert destination.read_bytes() == b"original target"
        return Result()

    monkeypatch.setattr(charset_normalizer, "from_bytes", detector)
    _stage_utf8_subtitle_file(str(source), str(destination))
    assert seen == [len(raw)]
    assert source.read_bytes() == raw
    assert destination.read_bytes() == raw.decode("cp1256").encode("utf-8")
    assert set(tmp_path.iterdir()) == {source, destination}


@pytest.mark.parametrize("text", ["ASCII but no newline " * 60000, "x" * 2049 + "line\r\n" * 200000 + "\x00"])
def test_bomless_heuristic_rejection_preserves_plain_utf8_fallback(tmp_path, text):
    source = tmp_path / "source.srt"
    destination = tmp_path / "target.srt"
    raw = text.encode("utf-16-le")
    source.write_bytes(raw)
    _stage_utf8_subtitle_file(str(source), str(destination))
    assert source.read_bytes() == raw
    assert destination.read_bytes() == raw


def test_identified_caption_can_overwrite_hardlink_alias(tmp_path):
    import os

    source = tmp_path / "source.srt"
    destination = tmp_path / "target.srt"
    text = "Neutral caption with café.\r\n" * 60000
    source.write_bytes(text.encode("utf-16"))
    try:
        os.link(source, destination)
    except OSError:
        pytest.skip("hard links unavailable")
    original_inode = source.stat().st_ino
    _stage_utf8_subtitle_file(str(source), str(destination))
    assert source.stat().st_ino == destination.stat().st_ino == original_inode
    assert source.read_bytes() == destination.read_bytes() == text.encode("utf-8")


def test_stage_open_failure_preserves_existing_normalization(tmp_path, monkeypatch):
    from bot.utils import sub_utils

    source = tmp_path / "source.srt"
    destination = tmp_path / "target.srt"
    text = "Neutral line with café.\r\n" * 60000
    raw = text.encode("utf-16")
    source.write_bytes(raw)

    def unavailable(*args, **kwargs):
        raise OSError("temporary staging unavailable")

    monkeypatch.setattr(sub_utils.tempfile, "TemporaryFile", unavailable)
    _stage_utf8_subtitle_file(str(source), str(destination))
    assert source.read_bytes() == raw
    assert destination.read_bytes() == text.encode("utf-8")
