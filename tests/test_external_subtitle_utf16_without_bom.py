"""BOM-less UTF-16 subtitles are not mistaken for NUL-filled UTF-8."""

import pytest

from bot.utils.sub_utils import _stage_utf8_subtitle_file


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-8"])
@pytest.mark.parametrize("line", ["Hello there", "مرحبًا بالعالم"])
def test_stage_subtitle_normalizes_legacy_utf16_without_bom(tmp_path, encoding, line):
    text = f"1\r\n00:00:00,000 --> 00:00:01,000\r\n{line}\r\n"
    source = tmp_path / "source.srt"
    destination = tmp_path / "subtitle.srt"
    source.write_bytes(text.encode(encoding))
    _stage_utf8_subtitle_file(str(source), str(destination))
    assert destination.read_bytes() == text.encode("utf-8")
