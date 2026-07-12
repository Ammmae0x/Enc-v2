import pytest
from unittest.mock import patch, MagicMock
from bot.utils.msg_utils import (
    user_is_allowed,
    user_is_owner,
    user_is_dev,
    pm_is_allowed,
    temp_is_allowed,
    valid_range,
    line_split
)

@patch('bot.utils.msg_utils.conf')
@patch('bot.utils.msg_utils._bot')
def test_user_is_allowed(mock_bot, mock_conf):
    # Setup mock
    mock_conf.OWNER = "12345 67890"
    mock_bot.temp_users = ["11111", "22222"]

    # Test owner
    assert user_is_allowed("12345") is True
    assert user_is_allowed(12345) is True

    # Test temp user
    assert user_is_allowed("11111") is True
    assert user_is_allowed(11111) is True

    # Test not allowed
    assert user_is_allowed("99999") is False
    assert user_is_allowed(99999) is False

@patch('bot.utils.msg_utils.conf')
def test_user_is_owner(mock_conf):
    mock_conf.OWNER = "12345 67890"

    assert user_is_owner("12345") is True
    assert user_is_owner(12345) is True
    assert user_is_owner("11111") is False
    assert user_is_owner(11111) is False

@patch('bot.utils.msg_utils.conf')
def test_user_is_dev(mock_conf):
    mock_conf.DEV = 12345

    assert user_is_dev(12345) is True
    assert user_is_dev("12345") is True
    assert user_is_dev(67890) is False
    assert user_is_dev("67890") is False

@patch('bot.utils.msg_utils.conf')
@patch('bot.utils.msg_utils._bot')
def test_pm_is_allowed(mock_bot, mock_conf):
    # Test in_pm
    mock_conf.NO_TEMP_PM = False
    assert pm_is_allowed(in_pm=True) is True

    mock_conf.NO_TEMP_PM = True
    assert pm_is_allowed(in_pm=True) is False

    # Test in_group
    mock_bot.temp_only_in_group = True
    assert pm_is_allowed(in_group=True) is True

    mock_bot.temp_only_in_group = False
    assert pm_is_allowed(in_group=True) is False

    # Test none
    assert pm_is_allowed() is None

@patch('bot.utils.msg_utils._bot')
def test_temp_is_allowed(mock_bot):
    mock_bot.temp_users = ["11111", "22222"]

    assert temp_is_allowed("11111") is True
    assert temp_is_allowed(11111) is True
    assert temp_is_allowed("99999") is False
    assert temp_is_allowed(99999) is False

def test_valid_range_happy_path():
    assert valid_range("1-5") == True
    assert valid_range("10-2") == True
    assert valid_range(" 1 - 5 ") == True
    assert valid_range("0-99") == True

def test_valid_range_invalid_types():
    assert valid_range(None) == None
    assert valid_range(123) == None
    assert valid_range(["1-5"]) == None

def test_valid_range_wrong_parts():
    assert valid_range("1") == False
    assert valid_range("1-2-3") == False
    assert valid_range("-") == False

def test_valid_range_non_digits():
    assert valid_range("a-5") == False
    assert valid_range("1-b") == False
    assert valid_range("a-b") == False
    assert valid_range("1-5.5") == False
    assert valid_range("1.5-5") == False

def test_valid_range_same_numbers():
    assert valid_range("5-5") == False
    assert valid_range(" 5 - 5 ") == False
    assert valid_range("0-0") == False

def test_line_split_empty():
    """Test splitting an empty string."""
    assert line_split("") == []

def test_line_split_single_word():
    """Test splitting a single word."""
    assert line_split("hello") == ["hello"]

def test_line_split_multiple_words():
    """Test splitting multiple words separated by spaces."""
    assert line_split("hello world") == ["hello", "world"]

def test_line_split_multiple_spaces():
    """Test splitting words separated by multiple spaces."""
    assert line_split("hello    world") == ["hello", "world"]

def test_line_split_quoted_string():
    """Test splitting a string containing a double-quoted phrase."""
    assert line_split('"hello world"') == ["hello world"]

def test_line_split_mixed_args():
    """Test splitting a mix of regular words and double-quoted strings."""
    assert line_split('arg1 "quoted arg" arg3') == ["arg1", "quoted arg", "arg3"]

def test_line_split_single_quotes():
    """Test that single quotes do not group words like double quotes do."""
    # The current regex `[^\s"]+|"[^"]*"` splits by spaces.
    # `'single` and `quoted'` are matched, then `.strip("\"'")` removes the single quotes.
    assert line_split("'single quoted'") == ["single", "quoted"]

def test_line_split_empty_quotes():
    """Test that empty quotes produce an empty string argument."""
    assert line_split('""') == [""]
    assert line_split('hello "" world') == ["hello", "", "world"]

def test_line_split_adjacent_quotes():
    """Test adjacent quotes behavior."""
    assert line_split('"some"thing') == ["some", "thing"]
