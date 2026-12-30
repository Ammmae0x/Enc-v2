import pytest

from bot.workers.downloaders import download  # noqa: F401
from bot.workers.downloaders.download_direct import _valid_content_range


@pytest.mark.parametrize(
    ("header", "valid"),
    [
        ("bytes 100-199/1000", True),
        ("Bytes 100-199/1000", True),
        ("bytes 0-99/1000", False),
        ("bytes 100-200/1000", False),
        ("bytes 100-199/1001", False),
        ("bytes 100-199/*", False),
        ("bytes */1000", False),
        ("bytes 100-199/1000 trailing", False),
        (None, False),
    ],
)
def test_content_range_must_match_requested_interval(header, valid):
    assert _valid_content_range(header, 100, 199, 1000) is valid
