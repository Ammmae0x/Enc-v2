"""Watchdog commands belong to a specific still-active stall, not just an attempt."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot import pyro
from bot.config import conf
from bot.utils.ui_utils import get_button_data
from bot.workers.encoders.encode import Encoder
from bot.workers.handlers import e_callbacks


def _encoder(tmp_path):
    enc = Encoder(_id="-1001:900", event=MagicMock(), duration=180)
    enc.process = SimpleNamespace(pid=424242, returncode=None)
    enc.user_id = int(conf.OWNER.split()[0])
    enc._get_active_elapsed_seconds = MagicMock(return_value=1200.0)
    enc._sample_process_tree_cpu_seconds = MagicMock(return_value=12.0)
    enc._force_kill = AsyncMock()
    enc._output_file = str(tmp_path / "out.mkv")
    return enc


def _stall(enc, start):
    assert not enc._check_stall(now_mono=start, stall_timeout_s=5)
    assert not enc._check_stall(now_mono=start + 1, stall_timeout_s=5)
    assert enc._check_stall(now_mono=start + 6, stall_timeout_s=5)


async def _notice(enc):
    with patch("bot.utils.msg_utils.reply_message", AsyncMock(return_value=MagicMock())) as reply:
        await enc._notify_stall()
    return get_button_data(reply.await_args.kwargs["buttons"][0][0]).decode()


async def _click(enc, data, *, ack=None):
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=enc.user_id),
        message=MagicMock(chat=SimpleNamespace(id=-1001), id=901),
        data=data, answer=AsyncMock(),
    )
    with patch.object(e_callbacks, "_resolve_encoder_job", return_value=("job", None, enc)), \
            patch.object(e_callbacks, "safe_callback_answer", ack or AsyncMock()), \
            patch.object(e_callbacks, "edit_message", AsyncMock()):
        await e_callbacks.stall_watchdog_callback(pyro, query)


@pytest.mark.asyncio
@pytest.mark.parametrize("second_stall", [False, True])
async def test_recovered_stall_notice_cannot_kill_active_encode(tmp_path, second_stall):
    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    old = await _notice(enc)
    enc._sample_process_tree_cpu_seconds.return_value = 13.0
    assert not enc._check_stall(now_mono=1007, stall_timeout_s=5)
    if second_stall:
        assert not enc._check_stall(now_mono=1008, stall_timeout_s=5)
        assert enc._check_stall(now_mono=1013, stall_timeout_s=5)
        new = await _notice(enc)
        assert new != old
    await _click(enc, old)
    enc._force_kill.assert_not_awaited()
    if second_stall:
        await _click(enc, new)
        enc._force_kill.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_stall_notice_is_consumed_once(tmp_path):
    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    token = await _notice(enc)
    await _click(enc, token)
    await _click(enc, token)
    enc._force_kill.assert_awaited_once()


@pytest.mark.asyncio
async def test_recovery_during_callback_ack_prevents_kill(tmp_path):
    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    token = await _notice(enc)

    async def recovery(*args, **kwargs):
        enc._sample_process_tree_cpu_seconds.return_value = 13.0
        enc._check_stall(now_mono=1007, stall_timeout_s=5)

    await _click(enc, token, ack=AsyncMock(side_effect=recovery))
    enc._force_kill.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_current_stall_notice_still_works(tmp_path):
    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    await _click(enc, await _notice(enc))
    enc._force_kill.assert_awaited_once()


@pytest.mark.asyncio
async def test_fresh_cpu_sample_prevents_kill_between_watchdog_ticks(tmp_path):
    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    token = await _notice(enc)
    # Recovery has not yet been observed by the periodic watchdog.
    enc._sample_process_tree_cpu_seconds.return_value = 13.0
    await _click(enc, token)
    enc._force_kill.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", ["missing", "attempt_only"])
async def test_legacy_notice_cannot_control_current_stall(tmp_path, legacy):
    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    data = f"stl_r_{enc.compact_id}"
    if legacy == "attempt_only":
        data += f":{enc._attempt_nonce}"
    await _click(enc, data)
    enc._force_kill.assert_not_awaited()


@pytest.mark.asyncio
async def test_pause_resume_invalidates_notice_even_without_watchdog_tick(tmp_path):
    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    token = await _notice(enc)
    enc._signal_process_tree = MagicMock(return_value=True)
    assert enc.pause()
    assert enc.resume()
    await _click(enc, token)
    enc._force_kill.assert_not_awaited()


@pytest.mark.asyncio
async def test_simultaneous_claims_only_one_succeeds(tmp_path):
    import asyncio

    enc = _encoder(tmp_path)
    _stall(enc, 1000)
    nonce = (await _notice(enc)).rsplit(":", 1)[1]
    claims = await asyncio.gather(enc.claim_stall_notice(nonce), enc.claim_stall_notice(nonce))
    assert sorted(claims) == [False, True]
