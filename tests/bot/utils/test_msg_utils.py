import pytest
from bot.utils.msg_utils import valid_range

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
