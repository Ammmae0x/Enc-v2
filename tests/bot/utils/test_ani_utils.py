import pytest
from bot.utils.ani_utils import get_flag

@pytest.mark.parametrize("lang_input, expected_flag", [
    # Hardcoded overrides
    ("eng", "🇺🇸"),
    ("ara", "🇸🇦"),
    ("hin", "🇮🇳"),
    ("ind", "🇮🇩"),
    ("chi", "🇨🇳"),

    # Hyphenated codes
    ("en-US", "🇺🇸"),
    ("pt-BR", "🇧🇷"),
    ("ja-2", "🇯🇲"),

    # Fuzzy search
    ("fra", "🇫🇷"),
    ("jpn", "🇯🇵"),

    # Edge cases
    ("?", "?"),
    ("unknownxyz123", " 🇱🇱͜ "),
])
def test_get_flag(lang_input, expected_flag):
    assert get_flag(lang_input) == expected_flag
