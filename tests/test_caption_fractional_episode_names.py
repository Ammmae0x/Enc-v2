"""Cleaning release separators must not change an explicitly tagged episode number."""

import pytest

from bot.utils.caption_template import build_caption_context, clean_filename


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Show.Name.S01E12.5.1080p.mkv", "Show Name S01E12.5 1080p.mkv"),
        ("Show.Name.Episode.12.05.1080p.mkv", "Show Name Episode 12.05 1080p.mkv"),
        ("عرض.تجريبي.EP١٢.٢٥.1080p.mkv", "عرض تجريبي EP١٢.٢٥ 1080p.mkv"),
        ("Show.Name.[S01E12.5].1080p.mkv", "Show Name [S01E12.5] 1080p.mkv"),
        ("Show.Name.S01E12.1080p.mkv", "Show Name S01E12 1080p.mkv"),
        ("Show.Name.S01E12.2026.1080p.mkv", "Show Name S01E12 2026 1080p.mkv"),
        ("Show.Name.S01E12_DDP5.1.1080p.mkv", "Show Name S01E12 DDP5.1 1080p.mkv"),
    ],
)
def test_caption_clean_name_keeps_the_explicit_fractional_episode(filename, expected):
    assert clean_filename(filename) == expected
    assert build_caption_context(filename=filename)["clean_name"] == expected
