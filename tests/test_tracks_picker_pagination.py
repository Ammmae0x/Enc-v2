from unittest.mock import AsyncMock

import pytest

from bot.utils import track_utils, ui_utils
from bot.workers.handlers import media_tools


def button_data(keyboard):
    return [ui_utils.get_button_data_str(button) for row in keyboard for button in row]


@pytest.mark.asyncio
async def test_tracks_picker_can_disable_a_subtitle_on_a_later_page(monkeypatch):
    streams = track_utils.extract_picker_streams(
        {
            "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}] + [
                {"index": idx, "codec_type": "subtitle", "codec_name": "ass"}
                for idx in range(1, 15)
            ]
        }
    )
    session = {"owner_id": 101, "display_name": "clip.mkv", "streams": streams}
    monkeypatch.setattr(media_tools, "get_track_session", lambda _token: session)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _user: True)
    monkeypatch.setattr(media_tools, "user_is_owner", lambda _user: False)
    monkeypatch.setattr(media_tools, "safe_callback_answer", AsyncMock())
    edit = AsyncMock()
    monkeypatch.setattr(media_tools, "edit_message", edit)
    monkeypatch.setattr(media_tools, "extract_callback_identity", lambda data: (101, -600, 200, data))

    initial = button_data(track_utils.build_tracks_keyboard("tok", session))
    assert "trk_t_tok_11" in initial
    assert "trk_t_tok_12" not in initial
    assert "trk_p_tok_1" in initial
    first_text = track_utils.build_tracks_text(session)
    assert "Showing streams 1–12 of 15." in first_text
    assert "(+3 more selected)" in first_text

    await media_tools.tracks_callback(None, "trk_p_tok_1")
    forwarded = button_data(edit.await_args.kwargs["buttons"])
    assert "trk_t_tok_12" in forwarded
    assert "trk_t_tok_14" in forwarded
    assert "trk_p_tok_0" in forwarded
    assert "Showing streams 13–15 of 15." in edit.await_args.args[1]
    assert max(len(value.encode("utf-8")) for value in forwarded) <= 48

    await media_tools.tracks_callback(None, "trk_t_tok_12")
    mapping = track_utils.build_map_args_from_selection(streams)
    assert "0:12" not in mapping
    assert "0:0" in mapping and "0:14" in mapping
    assert "trk_t_tok_12" in button_data(edit.await_args.kwargs["buttons"])

    await media_tools.tracks_callback(None, "trk_p_tok_0")
    assert "trk_t_tok_0" in button_data(edit.await_args.kwargs["buttons"])
    assert "0:12" not in track_utils.build_map_args_from_selection(streams)
