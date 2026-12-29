"""Invalid nonfinite media-tool options must fail before a media acquisition."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.utils import sample_utils
from bot.workers.handlers import media_tools, media_trim


@pytest.mark.parametrize("args", [
    "-t nan", "-t inf", "-c nan", "-trim nan", "-trim 3,nan",
    "-auto min inf", "-auto min -inf",
])
def test_sample_options_require_finite_values(args):
    with pytest.raises(ValueError):
        sample_utils.parse_sample_args(args)


@pytest.mark.parametrize("args", ["-d nan", "-d inf", "-t nan", "-t inf"])
def test_crftest_options_require_finite_values(args):
    with pytest.raises(ValueError):
        sample_utils.parse_crftest_args(args)


def test_finite_options_keep_existing_clamps_and_auto_rounding():
    opts, _ = sample_utils.parse_sample_args("-t 900 -c 3.5 -trim 2,4 -auto min 5.6")
    assert opts.total_duration == 300
    assert opts.clip_duration == 3.5
    assert (opts.trim_start_pct, opts.trim_end_pct) == (2, 4)
    assert opts.auto_min_duration == 6
    assert sample_utils.parse_crftest_args("-d 50")[2] == 20
    assert sample_utils.parse_crftest_args("-t 60 -n 3")[2] == 15


@pytest.mark.asyncio
@pytest.mark.parametrize(("handler", "args"), [
    (media_trim.sample_cmd, "-c nan"),
    (media_trim.sample_cmd, "-auto min inf"),
    (media_trim.crftest_cmd, "-d nan"),
    (media_trim.crftest_cmd, "-t inf"),
])
async def test_media_command_rejects_invalid_options_before_acquiring(monkeypatch, handler, args):
    event = SimpleNamespace(id=1)
    reply = AsyncMock(return_value=SimpleNamespace(id=2))
    acquire = AsyncMock(return_value=(None, None, None, None))
    monkeypatch.setattr(media_tools, "_get_sender_id", lambda _event: 1)
    monkeypatch.setattr(media_tools, "user_is_allowed", lambda _sender: True)
    monkeypatch.setattr(media_tools, "reply_message", reply)
    monkeypatch.setattr(media_tools, "_acquire_media_source", acquire)
    monkeypatch.setattr(media_tools, "async_rmtree", AsyncMock())

    await handler(event, args, None)

    assert "Invalid argument" in reply.await_args.args[1]
    acquire.assert_not_awaited()
