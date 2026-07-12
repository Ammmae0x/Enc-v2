import pytest
from unittest.mock import Mock, patch
from bot.utils.ani_utils import conconvert

def test_conconvert_success():
    with patch("bot.utils.ani_utils.coco.convert") as mock_convert:
        mock_convert.return_value = "usa"
        result = conconvert("us")
        assert result == "Usa"
        mock_convert.assert_called_once_with(names="us", to="ISO3")

def test_conconvert_exception():
    with patch("bot.utils.ani_utils.coco.convert", side_effect=Exception("Test Error")):
        with patch("bot.utils.ani_utils.log") as mock_log:
            result = conconvert("invalid")
            assert result == "invalid"
            mock_log.assert_called_once()
