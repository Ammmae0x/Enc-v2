from unittest.mock import AsyncMock, Mock, patch

import pytest

from bot.utils.ani_utils import (
    anime_arch,
    conconvert,
    dynamicthumb,
    get_ani_info,
    get_flag,
    parse,
)


def test_conconvert_success():
    from types import SimpleNamespace

    with patch("pycountry.countries.get", return_value=SimpleNamespace(alpha_3="USA")) as mock_get:
        result = conconvert("us")
        assert result == "Usa"
        mock_get.assert_called_once_with(alpha_2="US")

def test_conconvert_exception():
    with patch("pycountry.countries.get", side_effect=Exception("Test Error")):
        with patch("bot.utils.ani_utils.log") as mock_log:
            result = conconvert("invalid")
            assert result == "invalid"
            mock_log.assert_called_once()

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


@pytest.mark.asyncio
async def test_get_ani_info_none_on_network_error():
    with patch("aiohttp.ClientSession.post", side_effect=Exception("Connection refused")):
        res = await get_ani_info(title="NonExistentAnime")
        assert res is None


@pytest.mark.asyncio
async def test_get_ani_info_none_on_empty_media():
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.json = AsyncMock(return_value={"data": {"Media": None}})

    with patch("aiohttp.ClientSession.post") as mock_post:
        mock_post.return_value.__aenter__.return_value = mock_resp
        res = await get_ani_info(title="NonExistentAnime")
        assert res is None


@pytest.mark.asyncio
async def test_parse_safe_when_ani_info_none():
    with patch("bot.utils.ani_utils.get_ani_info", new_callable=AsyncMock) as mock_ani, \
         patch("bot.utils.ani_utils.file_exists", return_value=False), \
         patch("bot.utils.ani_utils.get_file_tag", new_callable=AsyncMock, return_value=None), \
         patch("bot.utils.ani_utils.get_cus_tag", new_callable=AsyncMock, return_value=None), \
         patch("bot.utils.ani_utils.get_codec", new_callable=AsyncMock, return_value="HEVC"), \
         patch("bot.utils.ani_utils.auto_rename", new_callable=AsyncMock, return_value="Sample Anime - 01"):

        mock_ani.return_value = None  # AniList returned None

        # Should parse safely without throwing TypeError: 'NoneType' object is not subscriptable
        fn1, fn2 = await parse(name="[Group] Sample Anime - 01.mkv", _file="sample.mkv")
        assert "Sample Anime" in fn1


@pytest.mark.asyncio
async def test_dynamicthumb_safe_when_ani_info_none():
    with patch("bot.utils.ani_utils.get_ani_info", new_callable=AsyncMock, return_value=None), \
         patch("bot.utils.ani_utils.file_exists", return_value=False), \
         patch("bot.utils.ani_utils.auto_rename", new_callable=AsyncMock, return_value=(True, "Sample Anime")):

        title, ep, sn, rg = await dynamicthumb(name="[Group] Sample Anime - 01.mkv")
        assert title == "Sample Anime"
        assert ep == "01"


@pytest.mark.asyncio
async def test_anime_arch_safe_when_ani_info_none():
    mock_arg = Mock()
    mock_arg.m = False

    with patch("bot.utils.ani_utils.get_ani_info", new_callable=AsyncMock, return_value=None):
        with pytest.raises(Exception) as exc_info:
            await anime_arch("UnknownQuery", mock_arg)
        assert "Anime not found on AniList" in str(exc_info.value)
