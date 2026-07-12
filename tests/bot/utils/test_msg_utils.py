import pytest
from bot.utils.msg_utils import valid_range, line_split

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
