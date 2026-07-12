import pytest
from unittest.mock import patch, MagicMock
from bot.utils.msg_utils import (
    user_is_allowed,
    user_is_owner,
    user_is_dev,
    pm_is_allowed,
    temp_is_allowed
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
