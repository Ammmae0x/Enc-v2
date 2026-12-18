from unittest.mock import MagicMock, patch

import pytest

from bot.utils.os_utils import p_dl


@patch('bot.utils.os_utils.bashrun')
def test_p_dl_secure_args(mock_bashrun):
    # Setup mock
    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_bashrun.return_value = mock_result

    # Run the function
    link = "https://example.com/image.jpg"
    pic = "output.jpg"
    result = p_dl(link, pic)

    # Verify the arguments passed to bashrun (which is subprocess.run)
    mock_bashrun.assert_called_once_with(["wget", link, "-O", pic])
    assert result == 0

@patch('bot.utils.os_utils.bashrun')
def test_p_dl_no_command_injection(mock_bashrun):
    # Setup mock
    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_bashrun.return_value = mock_result

    # Run the function with malicious input
    link = "https://example.com/image.jpg; rm -rf /"
    pic = "output.jpg"
    result = p_dl(link, pic)

    # Verify the arguments are passed safely, not as a single shell string
    mock_bashrun.assert_called_once_with(["wget", link, "-O", pic])
    assert result == 0


@pytest.mark.asyncio
async def test_get_video_metadata_integration():
    from unittest.mock import AsyncMock

    from bot.utils.os_utils import get_video_metadata

    payload = {
        "format": {"duration": "100.0"},
        "streams": [{"codec_type": "video", "width": 1280, "height": 720}]
    }
    with patch("bot.utils.os_utils.Path.is_file", return_value=True), \
         patch("bot.utils.os_utils.enshell", new_callable=AsyncMock) as mock_enshell:
        import json
        mock_enshell.return_value = (MagicMock(), json.dumps(payload), "")
        dur, w, h = await get_video_metadata("sample.mp4")
        assert dur == 100
        assert w == 1280
        assert h == 720
