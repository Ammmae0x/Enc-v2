"""Disposable AV1 size estimates must not count malformed bitstreams."""
import json
from unittest.mock import AsyncMock

import pytest

from bot.utils import telemetry
from bot.utils.av1_probe_admission import validate_av1_probe_output


def _memory(available=512):
    return {
        "source": "cgroup_v2", "explicit_limit": True, "stat_complete": True,
        "effective_limit_bytes": 1024**3, "available_bytes": available * 1024**2,
    }


def _json(codec="av1", count="32"):
    return json.dumps({"streams": [{"codec_name": codec, "nb_read_frames": count}]})


@pytest.mark.asyncio
async def test_sample_validation_checks_bounded_first_video_frames(monkeypatch):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: _memory())
    run = AsyncMock(return_value=(0, _json(), ""))
    await validate_av1_probe_output("sample.mkv", run)
    run.assert_awaited_once()
    args, kwargs = run.call_args
    argv, = args
    assert argv[:6] == ["ffprobe", "-v", "error", "-threads", "1", "-protocol_whitelist"]
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert argv[argv.index("-read_intervals") + 1] == "%+#32"
    assert argv[argv.index("-select_streams") + 1] == "V:0"
    assert "-count_frames" in argv and argv[-1] == "sample.mkv"
    assert kwargs == {"timeout": 10.0, "max_stdout": 16384, "max_stderr": 4096}


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    (0, _json(), "[libdav1d @ 0x1234] Failed to parse temporal unit."),
    (0, _json(count="N/A"), ""),
    (0, _json(count="0"), ""),
    (0, _json(codec="h264"), ""),
    (0, '{"streams":[]}', ""),
    (0, "{", ""),
    (1, _json(), ""),
])
async def test_sample_validation_refuses_unverified_bytes(monkeypatch, result):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: _memory())
    run = AsyncMock(return_value=result)
    with pytest.raises(RuntimeError, match="AV1 sample"):
        await validate_av1_probe_output("sample.mkv", run)
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_sample_validation_fails_closed_on_small_cgroup_pressure(monkeypatch):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: _memory(255))
    run = AsyncMock()
    with pytest.raises(RuntimeError, match="Insufficient headroom"):
        await validate_av1_probe_output("sample.mkv", run)
    run.assert_not_awaited()



@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    '{"streams":[{"codec_name":"h264","codec_name":"av1","nb_read_frames":"32"}]}',
    '{"streams":[{"codec_name":"av1","nb_read_frames":"0","nb_read_frames":"32"}]}',
    '{"streams":[],"streams":[{"codec_name":"av1","nb_read_frames":"32"}]}',
    _json(count="٣٢"),
])
async def test_sample_validation_rejects_ambiguous_or_non_ascii_witness(monkeypatch, payload):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: _memory())
    run = AsyncMock(return_value=(0, payload, ""))
    with pytest.raises(RuntimeError, match="AV1 sample has no verified decoded picture"):
        await validate_av1_probe_output("sample.mkv", run)
    run.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("count", ["32", 32])
async def test_sample_validation_preserves_positive_ascii_or_integer_counts(monkeypatch, count):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: _memory())
    run = AsyncMock(return_value=(0, _json(count=count), ""))
    await validate_av1_probe_output("sample.mkv", run)
    run.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_duration,format_duration,streams,required,passed", [
    ("5.000000", "7.000000", 2, False, True),  # video, not longer audio
    (None, "5.000000", 1, True, True),  # ordinary video-only MKV
    (None, "1.000000", 1, True, False),  # truncated MKV, decoded frames still present
    ("1.000000", "5.000000", 2, False, False),  # audio hides short video
    (None, "1.000000", 2, False, False),  # total duration proves incomplete
    ("4.850000", "4.850000", 1, True, True),  # bounded mux/frame rounding
    ("5.500000", "5.500000", 1, True, False),  # oversized interval biases prediction
    (None, "5.000000", 2, True, False),  # mixed duration does not prove video coverage
    ("NaN", "N/A", 1, True, False),
    (True, "N/A", 1, True, False),
])
async def test_sample_duration_guard(monkeypatch, stream_duration, format_duration, streams, required, passed):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: _memory())
    payload = {"streams": [{"codec_name": "av1", "nb_read_frames": "30", "duration": stream_duration}],
               "format": {"duration": format_duration, "nb_streams": streams}}
    run = AsyncMock(return_value=(0, json.dumps(payload), ""))
    if passed:
        await validate_av1_probe_output("sample.mkv", run, expected_duration=5, require_video_duration=required)
    else:
        with pytest.raises(RuntimeError, match="AV1 sample.*duration"):
            await validate_av1_probe_output("sample.mkv", run, expected_duration=5, require_video_duration=required)
    run.assert_awaited_once()
    argv, = run.call_args.args
    assert argv[argv.index("-read_intervals") + 1] == "%+#32"
    assert argv[argv.index("-show_entries") + 1] == "stream=codec_name,nb_read_frames,duration:format=duration,nb_streams"


def _packets(*rows):
    return json.dumps({"packets": [
        {"pts_time": pts, "duration_time": dur} for pts, dur in rows
    ]})


@pytest.mark.asyncio
@pytest.mark.parametrize("packets,passes", [
    (_packets(("0", "0.033"), ("4.967", "0.033"), ("1", "0.033")), True),
    (_packets(("0", "0.033"), ("0.967", "0.033")), False),
    (_packets(("0", "0.033"), ("5.4", "0.033")), False),
    (_packets(("0", "N/A"), ("4.967", "N/A")), True),
    (_packets(("0", "0"), ("4.967", 0)), True),
    (_packets(("0", "0.033"), ("NaN", "0.033")), False),
    (_packets(("0", "0.033"), ("4.967", "-0.033")), False),
    (_packets(("0", "0.033"), ("4.967", True)), False),
    (_packets(), False),
    ('{"packets":[{"pts_time":"0","pts_time":"5"}]}', False),
    ('{"packets":[', False),
])
async def test_mixed_sample_requires_video_packet_extent(monkeypatch, packets, passes):
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: _memory())
    metadata = json.dumps({"streams": [{"codec_name": "av1", "nb_read_frames": "30"}],
                           "format": {"nb_streams": 2, "duration": "5.008"}})
    run = AsyncMock(side_effect=[(0, metadata, ""), (0, packets, "")])
    if passes:
        await validate_av1_probe_output("mixed.mkv", run, expected_duration=5)
    else:
        with pytest.raises(RuntimeError, match="AV1 sample.*packet duration"):
            await validate_av1_probe_output("mixed.mkv", run, expected_duration=5)
    assert run.await_count == 2
    argv = run.call_args.args[0]
    assert "-show_packets" in argv and "-count_frames" not in argv
    assert argv[argv.index("-select_streams") + 1] == "V:0"
    assert run.call_args.kwargs == {"timeout": 10.0, "max_stdout": 131072, "max_stderr": 4096}


@pytest.mark.asyncio
async def test_mixed_sample_packet_probe_refuses_fresh_pressure(monkeypatch):
    mem = _memory()
    monkeypatch.setattr(telemetry, "read_container_memory", lambda **_: mem.copy())
    metadata = json.dumps({"streams": [{"codec_name": "av1", "nb_read_frames": "30"}],
                           "format": {"nb_streams": 2, "duration": "5.008"}})

    async def runner(*args, **kwargs):
        mem.update(_memory(255))
        return 0, metadata, ""

    run = AsyncMock(side_effect=runner)
    with pytest.raises(RuntimeError):
        await validate_av1_probe_output("mixed.mkv", run, expected_duration=5)
    run.assert_awaited_once()
