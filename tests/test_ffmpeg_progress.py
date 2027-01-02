import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.utils.bot_utils import enc_canceller
from bot.workers.encoders.encode import (
    Encoder,
    FFmpegProgressParser,
    FFmpegProgressState,
    StderrProgressParser,
    _sanitize_cmd,
    get_active_encoder,
    prepare_ffmpeg_command,
    register_encoder,
    unregister_encoder,
)

# ============================================================================
# 1. PARSER TESTS
# ============================================================================

def test_parser_normal_fields():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    data = (
        b"frame=100\n"
        b"fps=30.0\n"
        b"total_size=1234567\n"
        b"out_time_us=5000000\n"
        b"speed=1.50x\n"
        b"bitrate=1500.5kbits/s\n"
        b"progress=continue\n"
    )
    parser.feed_chunk(data, state)
    assert state.frame == 100
    assert state.fps == 30.0
    assert state.total_size == 1234567
    assert state.out_time_us == 5000000
    assert state.speed_str == "1.50x"
    assert state.speed_factor == 1.50
    assert state.bitrate == "1500.5kbits/s"
    assert state.progress == "continue"
    assert state.get_processed_seconds() == 5.0


def test_parser_fragmented_stdout():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    chunks = [
        b"fram",
        b"e=100\nfps",
        b"=30.0\nspeed",
        b"= 1.50x\nout_time_us=50",
        b"00000\nprogress=con",
        b"tinue\n",
    ]
    for chunk in chunks:
        parser.feed_chunk(chunk, state)
    assert state.frame == 100
    assert state.fps == 30.0
    assert state.speed_factor == 1.50
    assert state.out_time_us == 5000000
    assert state.progress == "continue"


def test_parser_missing_and_na_fields():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    data = (
        b"speed=N/A\n"
        b"fps=N/A\n"
        b"frame=N/A\n"
        b"bitrate=N/A\n"
        b"out_time_us=-1000\n"
    )
    parser.feed_chunk(data, state)
    assert state.speed_str == "N/A"
    assert state.speed_factor is None
    assert state.fps is None
    assert state.frame is None
    assert state.bitrate == "N/A"
    assert state.out_time_us == -1000
    assert state.get_processed_seconds() == 0.0


def test_prepare_ffmpeg_command():
    cmd1 = prepare_ffmpeg_command("ffmpeg -i in.mp4 out.mp4")
    assert "-progress pipe:1" in cmd1
    assert "-nostats" in cmd1

    cmd2 = prepare_ffmpeg_command("ffmpeg -progress pipe:1 -nostats -i in.mp4 out.mp4")
    assert cmd2.count("-progress pipe:1") == 1
    assert cmd2.count("-nostats") == 1

    cmd3 = prepare_ffmpeg_command("HandBrakeCLI -i in.mp4 out.mp4")
    assert "-progress pipe:1" not in cmd3

    # Quotes around executable
    cmd_quoted = prepare_ffmpeg_command('"ffmpeg" -i in.mp4 out.mp4')
    assert '-progress pipe:1' in cmd_quoted
    assert cmd_quoted.startswith('"ffmpeg" -progress pipe:1 -nostats')

    # Path with quotes
    cmd_path_quoted = prepare_ffmpeg_command('"/usr/bin/ffmpeg" -i in.mp4 out.mp4')
    assert '-progress pipe:1' in cmd_path_quoted
    assert cmd_path_quoted.startswith('"/usr/bin/ffmpeg" -progress pipe:1 -nostats')

    # Single quotes
    cmd_sq = prepare_ffmpeg_command("'/usr/local/bin/ffmpeg' -i in.mp4 out.mp4")
    assert '-progress pipe:1' in cmd_sq

    # Wrappers: nice, ionice, taskset
    cmd_nice = prepare_ffmpeg_command("nice -n 19 ffmpeg -i in.mp4 out.mp4")
    assert "nice -n 19 ffmpeg -progress pipe:1 -nostats -i in.mp4 out.mp4" == cmd_nice

    cmd_nice_bare = prepare_ffmpeg_command("nice ffmpeg -i in.mp4 out.mp4")
    assert "nice ffmpeg -progress pipe:1 -nostats -i in.mp4 out.mp4" == cmd_nice_bare

    cmd_taskset = prepare_ffmpeg_command("taskset -c 0,1 ffmpeg -i in.mp4 out.mp4")
    assert "taskset -c 0,1 ffmpeg -progress pipe:1 -nostats -i in.mp4 out.mp4" == cmd_taskset

    cmd_ionice = prepare_ffmpeg_command("ionice -c 3 /usr/bin/ffmpeg -i in.mp4 out.mp4")
    assert "ionice -c 3 /usr/bin/ffmpeg -progress pipe:1 -nostats -i in.mp4 out.mp4" == cmd_ionice

    # Env vars
    cmd_env = prepare_ffmpeg_command('VAR=1 "ffmpeg" -i in.mp4 out.mp4')
    assert 'VAR=1 "ffmpeg" -progress pipe:1 -nostats -i in.mp4 out.mp4' == cmd_env

    # Pipe
    cmd_pipe = prepare_ffmpeg_command("cat file | ffmpeg -i - out.mp4")
    assert "cat file | ffmpeg -progress pipe:1 -nostats -i - out.mp4" == cmd_pipe


def test_sanitize_cmd():
    cmd = "ffmpeg -i http://user:secretpass@site.com/video.mkv 123456789:ABCdefGhIjkLmNoPqRsTuVwXyZ123456789 -token=my_secret_token out.mkv"
    sanitized = _sanitize_cmd(cmd)
    assert "secretpass" not in sanitized
    assert "123456789:ABCdefGhI" not in sanitized
    assert "my_secret_token" not in sanitized
    assert "[PASSWORD_REDACTED]" in sanitized
    assert "[BOT_TOKEN_REDACTED]" in sanitized
    assert "[REDACTED]" in sanitized


# ============================================================================
# 2. PERCENTAGE TESTS (0%, 25%, 50%, 75%, 100%)
# ============================================================================

@pytest.mark.parametrize("processed_s, total_dur, expected_pct", [
    (0.0, 100.0, "0.0%"),
    (25.0, 100.0, "25.0%"),
    (50.0, 100.0, "50.0%"),
    (75.0, 100.0, "75.0%"),
    (100.0, 100.0, "100.0%"),
])
def test_percentages(processed_s, total_dur, expected_pct):
    encoder = Encoder("test_pct", duration=total_dur)
    encoder._progress_state.out_time_us = int(processed_s * 1_000_000)
    is_final = (processed_s == total_dur)
    if is_final:
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        encoder.process = mock_proc
    event_text, _ = encoder._format_progress_messages(is_final=is_final)
    assert f" {expected_pct}</code>" in event_text or f"<code>{expected_pct}</code>" in event_text


# ============================================================================
# 3. ETA TESTS
# ============================================================================

def test_eta_scenarios():
    # 1. No progress
    enc = Encoder("test_eta", duration=100.0)
    enc._start_time = time.time()
    assert "<b>⏳ ETA:</b> <code>N/A</code>" in enc._format_progress_messages()[0]

    # 2. Early progress (no speed yet, elapsed < 2s)
    enc._start_time = time.time()
    enc._progress_state.out_time_us = 1000000  # 1s
    assert "<b>⏳ ETA:</b> <code>N/A</code>" in enc._format_progress_messages()[0]

    # 3. Stable progress with speed factor (speed=2.0x, remaining 50s -> ETA 25s)
    enc._progress_state.out_time_us = 50000000  # 50s
    enc._progress_state.speed_factor = 2.0
    enc._progress_state.speed_str = "2.00x"
    event_text, _ = enc._format_progress_messages()
    assert "<b>⏳ ETA:</b> <code>00:00:25</code>" in event_text
    assert "<b>⚡ Speed:</b> <code>2.00x</code>" in event_text

    # 4. Changing speed (speed drops to 1.0x -> ETA 50s)
    enc._progress_state.speed_factor = 1.0
    enc._progress_state.speed_str = "1.00x"
    event_text, _ = enc._format_progress_messages()
    assert "<b>⏳ ETA:</b> <code>00:00:50</code>" in event_text
    assert "<b>⚡ Speed:</b> <code>1.00x</code>" in event_text

    # 5. Unknown duration
    enc_unk = Encoder("test_unk", duration=0.0)
    enc_unk._start_time = time.time() - 10
    enc_unk._progress_state.out_time_us = 50000000
    enc_unk._progress_state.speed_factor = 1.5
    event_text, _ = enc_unk._format_progress_messages()
    assert "<b>📊 Progress:</b> <code>N/A</code>" in event_text
    assert "<b>⏳ ETA:</b> <code>N/A</code>" in event_text
    assert "00:00:50 / Unknown" in event_text

    # 6. Invalid duration (negative)
    enc_inv = Encoder("test_inv", duration=-50.0)
    enc_inv._start_time = time.time() - 10
    enc_inv._progress_state.out_time_us = 50000000
    event_text, _ = enc_inv._format_progress_messages()
    assert "<b>📊 Progress:</b> <code>N/A</code>" in event_text
    assert "<b>⏳ ETA:</b> <code>N/A</code>" in event_text


# ============================================================================
# 4. LIFECYCLE TESTS (Start, Progress, Completion, Failure, Cancellation)
# ============================================================================

@pytest.mark.asyncio
async def test_lifecycle_success():
    encoder = Encoder("test_life_success", duration=10.0)
    mock_proc = MagicMock()
    mock_proc.pid = 9999
    mock_proc.returncode = 0
    mock_proc.wait = AsyncMock()

    mock_stdout = AsyncMock()
    mock_stdout.read.side_effect = [
        b"out_time_us=5000000\nspeed=2.0x\nprogress=continue\n",
        b"out_time_us=10000000\nspeed=2.0x\nprogress=end\n",
        b"",
    ]
    mock_stderr = AsyncMock()
    mock_stderr.read.side_effect = [b""]
    mock_proc.stdout = mock_stdout
    mock_proc.stderr = mock_stderr

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc):
        await encoder.start("ffmpeg -i in.mp4 out.mp4")

    mock_event = MagicMock()
    mock_event.edit = AsyncMock()
    with patch("bot.workers.encoders.encode.tg_gate.execute", new_callable=AsyncMock):
        await encoder.callback("in.mp4", "out.mp4", mock_event, 12345)

    stdout, stderr = await encoder.await_completion()
    assert mock_proc.wait.called
    assert encoder.process.returncode == 0
    assert encoder._progress_state.progress == "end"


@pytest.mark.asyncio
async def test_lifecycle_failure():
    encoder = Encoder("test_life_fail", duration=10.0)
    mock_proc = MagicMock()
    mock_proc.pid = 9998
    mock_proc.returncode = 1
    mock_proc.wait = AsyncMock()
    mock_proc.stdout = AsyncMock()
    mock_proc.stdout.read.side_effect = [b"out_time_us=2000000\n", b""]
    mock_proc.stderr = AsyncMock()
    mock_proc.stderr.read.side_effect = [b"Conversion failed!\n", b""]

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc):
        await encoder.start("ffmpeg -i in.mp4 out.mp4")

    mock_event = MagicMock()
    mock_event.edit = AsyncMock()
    with patch("bot.workers.encoders.encode.tg_gate.execute", new_callable=AsyncMock):
        await encoder.callback("in.mp4", "out.mp4", mock_event, 12345)

    stdout, stderr = await encoder.await_completion()
    assert encoder.process.returncode == 1
    assert b"Conversion failed" in stderr

    event_text, _ = encoder._format_progress_messages(is_final=True)
    assert "100.0%" not in event_text


@pytest.mark.asyncio
async def test_lifecycle_cancellation():
    encoder = Encoder("test_life_cancel", duration=10.0)
    mock_proc = MagicMock()
    mock_proc.pid = 9997
    mock_proc.returncode = -9
    mock_proc.wait = AsyncMock()
    mock_proc.stdout = AsyncMock()
    mock_proc.stdout.read.side_effect = [b"out_time_us=3000000\n", b""]
    mock_proc.stderr = AsyncMock()
    mock_proc.stderr.read.side_effect = [b""]

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc):
        await encoder.start("ffmpeg -i in.mp4 out.mp4")

    enc_canceller()["test_life_cancel"] = 12345
    assert encoder.is_cancelled is True

    stdout, stderr = await encoder.await_completion()
    assert encoder.process.returncode == -9


# ============================================================================
# 5. TELEGRAM THROTTLING TESTS
# ============================================================================

@pytest.mark.asyncio
async def test_progress_updater_throttling():
    encoder = Encoder("test_throttle", duration=20.0)
    mock_proc = MagicMock()
    mock_proc.pid = 9996
    mock_proc.returncode = None
    mock_proc.stdout = AsyncMock()
    mock_proc.stdout.read.side_effect = [b""]
    mock_proc.stderr = AsyncMock()
    mock_proc.stderr.read.side_effect = [b""]
    mock_proc.wait = AsyncMock()

    encoder.process = mock_proc
    encoder._start_time = time.time()
    mock_event = MagicMock()
    mock_event.edit = AsyncMock()
    encoder.event = mock_event
    encoder._event_buttons = []

    edit_count = 0
    async def mock_tg_execute(func, *args, **kwargs):
        nonlocal edit_count
        edit_count += 1
        return MagicMock()

    ticks = 0
    async def mock_sleep(interval):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            encoder._progress_state.out_time_us = 5000000
        elif ticks == 2:
            pass  # unchanged
        elif ticks == 3:
            encoder._progress_state.out_time_us = 10000000
        else:
            mock_proc.returncode = 0

    with patch("asyncio.sleep", side_effect=mock_sleep), \
         patch("bot.workers.encoders.encode.tg_gate.execute", side_effect=mock_tg_execute):
        await encoder._progress_updater()

    # Tick 1 edited, Tick 2 skipped (no change), Tick 3 edited -> total 2 edits
    assert edit_count == 2



@pytest.mark.asyncio
async def test_progress_milestones_use_current_position_and_speed():
    encoder = Encoder("fresh_milestone", duration=100.0)
    encoder.process = MagicMock(returncode=None)
    encoder.event = MagicMock()
    encoder._progress_interval = 1.0
    state = encoder._progress_state
    ticks = 0

    async def mock_sleep(_interval):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            state.out_time_us = 25_000_000
            state.speed_factor = 1.0
            state.speed_str = "1x"
        elif ticks == 2:
            state.out_time_us = 50_000_000
            state.speed_factor = 2.0
            state.speed_str = "2x"
        else:
            encoder.process.returncode = 0

    async def mock_to_thread(func):
        # Simulate FFmpeg progress while formatting the Telegram messages.
        if ticks == 2:
            state.out_time_us = 75_000_000
            state.speed_factor = 3.0
            state.speed_str = "3x"
        return func()

    with patch("asyncio.sleep", side_effect=mock_sleep), \
         patch("asyncio.to_thread", side_effect=mock_to_thread), \
         patch.object(encoder, "_format_progress_messages", return_value=("progress", "")), \
         patch("bot.workers.encoders.encode._bot.anomaly_alerts_enabled", False, create=True), \
         patch("bot.workers.encoders.encode.tg_gate.safe_edit_message", new_callable=AsyncMock, return_value=None), \
         patch("bot.workers.encoders.encode.LOGS.info") as info:
        await encoder._progress_updater()

    milestones = [call.args[0] for call in info.call_args_list if "[Encoder] Milestone" in call.args[0]]
    assert milestones == [
        "[Encoder] Milestone 25% | enc_id=fresh_milestone | eta=00:01:15 | speed=1x",
        "[Encoder] Milestone 50% | enc_id=fresh_milestone | eta=00:00:08 | speed=3x",
        "[Encoder] Milestone 75% | enc_id=fresh_milestone | eta=00:00:08 | speed=3x",
    ]


# ============================================================================
# 6. ACTIVE ENCODER REGISTRY & STATS SUMMARY
# ============================================================================

def test_encoder_registry_and_summary():
    enc = Encoder("job_123", duration=60.0)
    register_encoder("job_123", enc)
    assert get_active_encoder("job_123") is enc

    enc._start_time = time.time() - 10
    enc._progress_state.out_time_us = 30000000
    enc._progress_state.speed_str = "1.50x"
    enc._progress_state.speed_factor = 1.50
    enc._progress_state.fps = 45.0
    enc._progress_state.frame = 1200
    enc._progress_state.bitrate = "2000kbits/s"

    summary = enc.get_progress_summary()
    assert "Progress: 50.0%" in summary
    assert "Time: 00:00:30 / 00:01:00" in summary
    assert "Speed: 1.50x" in summary
    assert "FPS: 45.0" in summary
    assert "Frame: 1200" in summary
    assert "Bitrate: 2000kbits/s"
    assert len(summary) < 200  # Must fit in Telegram alert

    unregister_encoder("job_123")
    assert get_active_encoder("job_123") is None


# ============================================================================
# 7. REAL RUNTIME FFmpeg VALIDATION (When FFmpeg binary is available)
# ============================================================================

@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_ffmpeg_execution_with_progress():
    import shutil
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg binary not available in environment")

    encoder = Encoder("real_ffmpeg_test_job", duration=2.0)
    mock_event = MagicMock()
    edits = []

    async def record_edit(text, **kwargs):
        edits.append(text)

    mock_event.edit = AsyncMock(side_effect=record_edit)

    cmd = "ffmpeg -f lavfi -i testsrc=duration=2:size=320x240:rate=10 -c:v libx264 -preset ultrafast -f null - -y"
    await encoder.start(cmd)
    await encoder.callback("dummy_in.mp4", "dummy_out.mp4", mock_event, 12345)

    stdout, stderr = await encoder.await_completion()

    assert encoder.process.returncode == 0
    assert encoder._progress_state.frame is not None
    assert encoder._progress_state.frame > 0
    assert encoder._progress_state.out_time_us is not None
    assert encoder._progress_state.out_time_us > 0
    assert encoder._progress_state.progress == "end"
    assert len(edits) >= 2  # Initial edit + final 100% edit
    # Final edit must reflect 100% completion
    assert "100.0%" in edits[-1]
    assert "Completed" in edits[-1]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_stats_callback_uses_real_ffmpeg_progress():
    from bot.utils.bot_utils import code
    from bot.workers.handlers.e_callbacks import stats

    encoder = Encoder("chat1:msg1", duration=120.0)
    register_encoder("chat1:msg1", encoder)
    encoder._start_time = time.time() - 30
    encoder._progress_state.out_time_us = 60000000  # 60s
    encoder._progress_state.speed_factor = 2.0
    encoder._progress_state.speed_str = "2.00x"
    encoder._progress_state.fps = 60.0
    encoder._progress_state.frame = 1800
    encoder._progress_state.bitrate = "2500kbits/s"

    mock_proc = MagicMock()
    mock_proc._encoder = encoder
    code(mock_proc, "downloads/test.mkv", "encode/test.mkv", 123, time.time() - 30, "chat1:msg1")

    # Test stats0 (Progress button)
    event_stats0 = MagicMock()
    event_stats0.sender_id = 123
    event_stats0.chat_id = "chat1"
    event_stats0.message_id = "msg1"
    event_stats0.pattern_match.group.return_value = b"0"
    event_stats0.answer = AsyncMock()

    await stats(event_stats0)
    event_stats0.answer.assert_called_once()
    ans = event_stats0.answer.call_args[0][0]
    assert "Progress: 50.0%" in ans
    assert "Time: 00:01:00 / 00:02:00" in ans
    assert "Speed: 2.00x" in ans
    assert "FPS: 60.0" in ans
    assert "Frame: 1800" in ans

    # Test stats2 (CHECK PROGRESS on log message)
    event_stats2 = MagicMock()
    event_stats2.sender_id = 123456789
    event_stats2.chat_id = "chat1"
    event_stats2.message_id = "msg1"
    event_stats2.pattern_match.group.return_value = b"2"
    event_stats2.answer = AsyncMock()

    await stats(event_stats2)
    event_stats2.answer.assert_called_once()
    ans2 = event_stats2.answer.call_args[0][0]
    assert "CPU:" in ans2
    assert "Progress: 50.0%" in ans2

    unregister_encoder("chat1:msg1")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_ffmpeg_long_running_multi_tick_updates():
    """Verify end-to-end that a real long-running FFmpeg process produces

    at least 3 distinct intermediate Telegram progress edits before completion,
    using the production 4-second updater interval.
    """
    import re
    import shutil
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg binary not available in environment")

    enc_id = "real_long_job_456"
    total_duration = 18.0

    class MockUser:
        id = 123456
        first_name = "Alice"

    mock_sender = MockUser()
    mock_event = MagicMock()
    mock_log = MagicMock()

    event_edits = []
    log_edits = []

    async def record_event_edit(text, **kwargs):
        is_running = encoder.process is not None and encoder.process.returncode is None
        event_edits.append({
            "time": time.time(),
            "text": text,
            "is_running": is_running,
            "processed_s": encoder._progress_state.get_processed_seconds(),
            "frame": encoder._progress_state.frame,
            "fps": encoder._progress_state.fps,
            "speed": encoder._progress_state.speed_str,
        })

    async def record_log_edit(text, **kwargs):
        log_edits.append({
            "time": time.time(),
            "text": text,
            "is_running": encoder.process is not None and encoder.process.returncode is None,
        })

    mock_event.edit = AsyncMock(side_effect=record_event_edit)
    mock_log.edit = AsyncMock(side_effect=record_log_edit)

    encoder = Encoder(
        enc_id,
        sender=mock_sender,
        event=mock_event,
        log=mock_log,
        duration=total_duration,
        operation="Encoding",
    )

    # 18 seconds test source at real-time rate (-re)
    cmd = "ffmpeg -re -f lavfi -i testsrc=duration=18:size=320x240:rate=10 -c:v libx264 -preset ultrafast -f null - -y"

    start_t = time.time()
    await encoder.start(cmd)
    await encoder.callback("long_test_in.mp4", "long_test_out.mp4", mock_event, mock_sender.id, stime=start_t)

    # Wait for process to complete
    stdout, stderr = await encoder.await_completion()
    elapsed = time.time() - start_t

    # Process must have exited successfully
    assert encoder.process.returncode == 0
    assert elapsed >= 16.0, f"Encode finished too quickly ({elapsed:.1f}s), not real-time"

    # Verify active encoder was registered during execution and unregistered after completion
    assert get_active_encoder(enc_id) is None

    # Verify event edits
    print(f"\n--- TOTAL TELEGRAM EDITS CAPTURED: {len(event_edits)} ---")
    for i, edit in enumerate(event_edits):
        # Extract percentage from text
        match = re.search(r"\]\s*([0-9.]+%|N/A)</code>", edit["text"])
        pct = match.group(1) if match else "N/A"
        print(f"Edit #{i}: running={edit['is_running']} | pct={pct} | processed_s={edit['processed_s']:.2f} | text_head={edit['text'][:60].strip()}...")

    # 1. Total edits: must have initial + intermediate edits + final edit
    assert len(event_edits) >= 5, f"Expected at least 5 total edits (initial + >=3 intermediate + final), got {len(event_edits)}"

    # 2. Initial edit must show starting state (0.0%, Starting FFmpeg...)
    initial_edit = event_edits[0]
    assert "0.0%" in initial_edit["text"]
    assert "Starting FFmpeg..." in initial_edit["text"]

    # 3. Intermediate edits while process was actively running (excluding initial and final)
    intermediate_edits = event_edits[1:-1]
    assert len(intermediate_edits) >= 3, f"Expected at least 3 distinct intermediate edits while running, got {len(intermediate_edits)}"

    # 4. Verify that intermediate edits show strictly increasing progress and distinct values
    percentages = []
    processed_times = []
    for edit in intermediate_edits:
        assert edit["is_running"] is True, f"Intermediate edit {edit} should have occurred while process was running"
        match = re.search(r"\]\s*([0-9.]+)%</code>", edit["text"])
        assert match, f"Could not parse percentage from edit text: {edit['text']}"
        val = float(match.group(1))
        percentages.append(val)
        processed_times.append(edit["processed_s"])

    print(f"Intermediate percentages observed: {percentages}")
    print(f"Intermediate processed times (s): {processed_times}")

    # Percentages must be strictly increasing
    for i in range(len(percentages) - 1):
        assert percentages[i] < percentages[i + 1], f"Progress not increasing: {percentages[i]} >= {percentages[i + 1]}"
        assert processed_times[i] < processed_times[i + 1], f"Processed time not increasing: {processed_times[i]} >= {processed_times[i + 1]}"

    # All intermediate percentages must be > 0 and < 100
    for p in percentages:
        assert 0.0 < p < 100.0

    # 5. Final edit must show 100.0% and Completed
    final_edit = event_edits[-1]
    assert "100.0%" in final_edit["text"]
    assert "Completed" in final_edit["text"]

    # 6. Log channel also received edits
    assert len(log_edits) >= 5
    assert "100.0%" in log_edits[-1]["text"]


@pytest.mark.asyncio
async def test_production_path_transcode_and_rebut_flow():
    """Verify that the exact production calling pattern in transcode.py and rebut.py

    correctly registers the same Encoder instance, updates progress state from
    FFmpeg, and allows the Telegram updater and callback query handler to consume it.
    """
    from bot.utils.bot_utils import code
    from bot.workers.handlers.e_callbacks import stats

    # === Part 1: transcode.py production path ===
    _id = "chat_transcode:msg_999"
    sender_id = 112233
    mock_sender = MagicMock()
    mock_sender.id = sender_id
    mock_sender.first_name = "Bob"
    msg_t = MagicMock()
    msg_t.edit = AsyncMock()
    op = MagicMock()
    op.edit = AsyncMock()
    input_duration = 3600.0  # 1 hour video

    # Exact call from transcode.py:
    # encode = encoder(_id, sender, msg_t, op, True, duration=input_duration)
    encode = Encoder(_id, mock_sender, msg_t, op, True, duration=input_duration)

    mock_proc = MagicMock()
    mock_proc.pid = 8888
    mock_proc.returncode = None
    mock_proc.wait = AsyncMock()

    mock_stdout = AsyncMock()
    # Simulate fragmented chunks arriving over time
    mock_stdout.read.side_effect = [
        b"out_time_us=900000000\nspeed=2.5x\nfps=60\nbitrate=4500kbits/s\nprogress=continue\n",
        b"out_time_us=1800000000\nspeed=2.5x\nfps=60\nbitrate=4500kbits/s\nprogress=continue\n",
        b"",
    ]
    mock_stderr = AsyncMock()
    mock_stderr.read.side_effect = [b""]
    mock_proc.stdout = mock_stdout
    mock_proc.stderr = mock_stderr

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc):
        cmd = "ffmpeg -i in.mkv -c:v libx265 out.mkv"
        await encode.start(cmd)

    _set = time.time()
    with patch("bot.workers.encoders.encode.tg_gate.execute", new_callable=AsyncMock):
        await encode.callback("downloads/in.mkv", "encode/out.mkv", msg_t, sender_id, stime=_set)

    # Verify that the active encoder is registered and IS this exact instance
    active = get_active_encoder(_id)
    assert active is encode
    assert active._progress_state is encode._progress_state

    # Wait for stdout reader to consume chunks
    await asyncio.sleep(0.05)
    assert encode._progress_state.out_time_us == 1800000000
    assert encode._progress_state.speed_str == "2.5x"

    # Verify callback query handler (Progress button stats0) consumes this exact progress
    code(mock_proc, "downloads/in.mkv", "encode/out.mkv", sender_id, _set, _id)
    cq_event = MagicMock()
    cq_event.sender_id = sender_id
    cq_event.chat_id = "chat_transcode"
    cq_event.message_id = "msg_999"
    cq_event.pattern_match.group.return_value = b"0"
    cq_event.answer = AsyncMock()

    await stats(cq_event)
    cq_event.answer.assert_called_once()
    ans = cq_event.answer.call_args[0][0]
    assert "Progress: 50.0%" in ans
    assert "Time: 00:30:00 / 01:00:00" in ans
    assert "Speed: 2.5x" in ans
    assert "FPS: 60.0" in ans

    # Complete process
    mock_proc.returncode = 0
    with patch("bot.workers.encoders.encode.tg_gate.execute", new_callable=AsyncMock):
        stdout, stderr = await encode.await_completion()

    assert get_active_encoder(_id) is None
    assert encode._updater_task.done()

    # === Part 2: rebut.py production path ===
    e_id = "chat_rebut:msg_888"
    user = 445566
    event = MagicMock()
    e_status_msg = MagicMock()
    e_status_msg.edit = AsyncMock()
    text = "**Currently Muxing:**\n└`{}`\n\n`using provided parameters…`"

    # Exact call from rebut.py:
    # encode = encoder(e_id, event=event)
    # await encode.start(cmd)
    # await encode.callback(dl, t_file, e, user, text, stime)
    encode_rebut = Encoder(e_id, event=event, duration=60.0)

    mock_proc2 = MagicMock()
    mock_proc2.pid = 8889
    mock_proc2.returncode = 0
    mock_proc2.wait = AsyncMock()
    mock_proc2.stdout = AsyncMock()
    mock_proc2.stdout.read.side_effect = [b"out_time_us=60000000\nprogress=end\n", b""]
    mock_proc2.stderr = AsyncMock()
    mock_proc2.stderr.read.side_effect = [b""]

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc2):
        await encode_rebut.start('ffmpeg -i "in.mp4" -c copy "out.mkv" -y')

    stime = time.time()
    with patch("bot.workers.encoders.encode.tg_gate.execute", new_callable=AsyncMock):
        await encode_rebut.callback("in.mp4", "out.mkv", e_status_msg, user, text, stime)

    # In rebut.py, "Muxing" is in text so operation must be "Muxing"
    assert encode_rebut.operation == "Muxing"
    assert encode_rebut.event is e_status_msg

    with patch("bot.workers.encoders.encode.tg_gate.execute", new_callable=AsyncMock):
        await encode_rebut.await_completion()

    assert encode_rebut._progress_state.progress == "end"
    assert get_active_encoder(e_id) is None


# ============================================================================
# 10. STDERR PROGRESS PARSER & LIVE FALLBACK TESTS
# ============================================================================

def test_stderr_progress_parser_unit():
    state = FFmpegProgressState()
    parser = StderrProgressParser()

    # Fragmented stderr chunks
    chunk1 = b"frame=  123 fps= 24.5 q=28.0 size=   1024kB "
    chunk2 = b"time=00:00:05.12 bitrate=1638.4kbits/s speed=1.05x\r"
    chunk3 = b"frame=  250 fps= 25.0 q=27.0 size=   2048kB time=00:00:10.00 bitrate=1650.0kbits/s speed=1.06x\n"

    assert parser.feed_chunk(chunk1, state) is False
    assert parser.feed_chunk(chunk2, state) is True
    assert state.frame == 123
    assert state.fps == 24.5
    assert state.out_time == "00:00:05.12"
    assert state.out_time_us == 5120000
    assert state.speed_str == "1.05x"
    assert state.speed_factor == 1.05
    assert state.bitrate == "1638.4kbits/s"
    assert state.source == "stderr"
    assert state.get_processed_seconds() == 5.12

    assert parser.feed_chunk(chunk3, state) is True
    assert state.frame == 250
    assert state.fps == 25.0
    assert state.out_time == "00:00:10.00"
    assert state.out_time_us == 10000000
    assert state.get_processed_seconds() == 10.0


def test_dual_stream_stdout_priority():
    state = FFmpegProgressState()
    stdout_parser = FFmpegProgressParser()
    stderr_parser = StderrProgressParser()

    # Stdout update with microsecond precision
    stdout_data = b"out_time_us=6000000\nspeed=2.0x\nframe=180\nprogress=continue\n"
    stdout_parser.feed_chunk(stdout_data, state)
    assert state.out_time_us == 6000000
    assert state.source == "stdout"

    # Immediate stderr update within 3s should NOT overwrite high-precision stdout
    stderr_data = b"frame=  175 fps= 30.0 time=00:00:05.80 bitrate=1000kbits/s speed=1.9x\r"
    stderr_parser.feed_chunk(stderr_data, state)
    assert state.out_time_us == 6000000  # Kept stdout value
    assert state.source == "stdout"

    # Simulate stdout going quiet for > 3.0s
    state._last_stdout_time = time.monotonic() - 5.0
    stderr_data2 = b"frame=  300 fps= 30.0 time=00:00:10.00 bitrate=1000kbits/s speed=2.0x\r"
    stderr_parser.feed_chunk(stderr_data2, state)
    assert state.out_time_us == 10000000  # Fallback to stderr took over
    assert state.source == "stderr"
    assert state.frame == 300


@pytest.mark.asyncio
async def test_encoder_stderr_progress_fallback_when_stdout_starved():
    """Simulates production scenario where stdout is completely starved / empty,
    verifying that stderr parsing keeps progress updating and status != 'Starting FFmpeg...'."""
    encoder = Encoder("test_starved_stdout", duration=60.0)
    mock_proc = MagicMock()
    mock_proc.pid = 7777
    mock_proc.returncode = None
    mock_proc.wait = AsyncMock()

    # Stdout is starved: blocks or produces nothing
    mock_stdout = AsyncMock()
    mock_stdout.read.side_effect = [b""]  # immediate EOF on stdout
    # Stderr produces standard FFmpeg progress
    mock_stderr = AsyncMock()
    mock_stderr.read.side_effect = [
        b"frame=  150 fps= 30.0 size= 512kB time=00:00:05.00 bitrate= 800kbits/s speed=1.0x\r",
        b"frame=  300 fps= 30.0 size=1024kB time=00:00:10.00 bitrate= 800kbits/s speed=1.0x\r",
        b"",
    ]
    mock_proc.stdout = mock_stdout
    mock_proc.stderr = mock_stderr

    with patch("asyncio.create_subprocess_shell", new_callable=AsyncMock, return_value=mock_proc):
        await encoder.start("nice -n 19 ffmpeg -i in.mkv out.mkv")

    # Wait for readers to consume streams
    await asyncio.sleep(0.05)

    assert encoder._progress_state.source == "stderr"
    assert encoder._progress_state.frame == 300
    assert encoder._progress_state.out_time_us == 10000000
    assert encoder._progress_state.get_processed_seconds() == 10.0

    # Format message and verify it is NOT stuck at "Starting FFmpeg..."
    event_text, _ = encoder._format_progress_messages()
    assert "Starting FFmpeg..." not in event_text
    assert "<i>Encoding</i>" in event_text
    assert "16.7%</code>" in event_text
    assert "Time: 00:00:10 / 00:01:00" in event_text

    # Complete
    mock_proc.returncode = 0
    await encoder.await_completion()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_ffmpeg_with_stderr_progress_fallback():
    """Validates real FFmpeg execution with stdout diverted, ensuring stderr parser
    emits real updates in an actual encoding process."""
    try:
        proc = await asyncio.create_subprocess_shell(
            "ffmpeg -version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()
        if proc.returncode != 0:
            pytest.skip("ffmpeg not available")
    except Exception:
        pytest.skip("ffmpeg not available")

    # Command that outputs progress to stderr without -progress pipe:1
    cmd = "ffmpeg -re -f lavfi -i testsrc=duration=3:size=320x240:rate=10 -f null - -y"
    encoder = Encoder("test_real_stderr_fallback", duration=3.0)

    # Patch start to not add -progress, simulating an external wrapper where -progress is missed
    with patch("bot.workers.encoders.encode.prepare_ffmpeg_command", side_effect=lambda c: c):
        await encoder.start(cmd)

    # Under CPU contention process startup can exceed the first stats interval.
    try:
        async with asyncio.timeout(8):
            while encoder._progress_state.get_processed_seconds() <= 0.5:
                await asyncio.sleep(0.05)

        assert encoder._progress_state.source == "stderr"
        assert encoder._progress_state.frame is not None
        assert encoder._progress_state.frame > 0
        assert encoder._progress_state.get_processed_seconds() > 0.5

        event_text, _ = encoder._format_progress_messages()
        assert "Starting FFmpeg..." not in event_text
        assert "<i>Encoding</i>" in event_text
    finally:
        await encoder.await_completion()


def test_legacy_out_time_ms_progress_uses_ffmpeg_microsecond_units():
    state = FFmpegProgressState()
    FFmpegProgressParser().feed_chunk(b"out_time_ms=5000000\nprogress=continue\n", state)
    assert state.get_processed_seconds() == pytest.approx(5)
    encoder = Encoder("legacy_progress", duration=10)
    encoder._progress_state = state
    event_text, _ = encoder._format_progress_messages()
    assert "50.0%" in event_text
    assert "Starting FFmpeg..." not in event_text
    # The explicit newer microsecond field remains authoritative.
    state.update("out_time_us", "6000000")
    assert state.get_processed_seconds() == pytest.approx(6)


@pytest.mark.parametrize("timestamp,expected", [
    ("-00:00:01.500000", 0.0),
    ("-01:02:03.000000", 0.0),
    ("00:00:inf", 0.0),
    ("00:00:nan", 0.0),
    ("00:01:05.250000", 65.25),
])
def test_legacy_text_progress_handles_negative_and_nonfinite_timestamps(timestamp, expected):
    state = FFmpegProgressState()
    state.update("out_time", timestamp)
    assert state.get_processed_seconds() == pytest.approx(expected)


@pytest.mark.parametrize("bad", ["inf", "-inf", "nan", "-1", "garbage"])
def test_invalid_speed_and_fps_do_not_fake_eta_or_show_nonfinite_metrics(bad):
    encoder = Encoder("invalid_stream_metrics", duration=10)
    encoder._start_time = time.time()
    state = encoder._progress_state
    state.update("out_time_us", "5000000")
    state.update("speed", "2.0x")
    state.update("fps", "25")
    state.update("speed", bad + "x")
    state.update("fps", bad)
    assert state.speed_factor is None
    assert state.speed_str == "N/A"
    assert state.fps is None
    event_text, _ = encoder._format_progress_messages()
    assert "<b>⏳ ETA:</b> <code>N/A</code>" in event_text
    assert "<b>⚡ Speed:</b> <code>N/A</code>" in event_text


def test_zero_metrics_are_valid_startup_values_without_eta():
    state = FFmpegProgressState()
    state.update("speed", "0.00x")
    state.update("fps", "0")
    assert state.speed_factor is None
    assert state.speed_str == "0.00x"
    assert state.fps == 0
    state.update("speed", "1.25x")
    state.update("fps", "25.5")
    assert state.speed_factor == 1.25 and state.fps == 25.5


def test_progress_source_preference_uses_monotonic_time(monkeypatch):
    from types import SimpleNamespace
    from bot.workers.encoders import encode_progress

    wall, mono = [1000.0], [10.0]
    monkeypatch.setattr(encode_progress, "time", SimpleNamespace(
        time=lambda: wall[0], monotonic=lambda: mono[0]
    ))
    state = FFmpegProgressState()
    state.update("out_time_us", "1000000", source="stdout")

    # Clock correction forward must not prematurely overwrite recent stdout.
    wall[0], mono[0] = 2000.0, 11.0
    state.update("out_time_us", "2000000", source="stderr")
    assert state.get_processed_seconds() == 1
    # Clock correction backward must not indefinitely block stale stdout fallback.
    wall[0], mono[0] = 500.0, 14.0
    state.update("out_time_us", "3000000", source="stderr")
    assert state.get_processed_seconds() == 3
    assert state.source == "stderr"


def test_non_time_stdout_noise_cannot_keep_stderr_fallback_blocked(monkeypatch):
    from types import SimpleNamespace
    from bot.workers.encoders import encode_progress

    clock = [100.0]
    monkeypatch.setattr(encode_progress, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0]
    ))
    state = FFmpegProgressState()
    state.update("out_time_us", "1000000", source="stdout")
    clock[0] += 4
    state.update("wrapper_status", "running", source="stdout")
    state.update("out_time_ms", "N/A", source="stdout")
    state.update("out_time", "invalid", source="stdout")
    state.update("out_time_us", "5000000", source="stderr")
    assert state.get_processed_seconds() == 5
    assert state.source == "stderr"


def test_first_stderr_clock_is_accepted_at_monotonic_zero(monkeypatch):
    from types import SimpleNamespace
    from bot.workers.encoders import encode_progress

    monkeypatch.setattr(encode_progress, "time", SimpleNamespace(
        time=lambda: 1000.0, monotonic=lambda: 0.0
    ))
    state = FFmpegProgressState()
    state.update("out_time_us", "1000000", source="stderr")
    assert state.get_processed_seconds() == 1
    assert state.source == "stderr"


@pytest.mark.parametrize("legacy_key,legacy_value", [
    ("out_time_ms", "6000000"),
    ("out_time", "00:00:06.000000"),
])
def test_resumed_legacy_stdout_does_not_get_stuck_on_stale_stderr_clock(monkeypatch, legacy_key, legacy_value):
    from types import SimpleNamespace
    from bot.workers.encoders import encode_progress

    clock = [100.0]
    monkeypatch.setattr(encode_progress, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0]
    ))
    state = FFmpegProgressState()
    state.update("out_time_us", "1000000", source="stdout")
    clock[0] += 4
    state.update("out_time_us", "5000000", source="stderr")
    assert state.get_processed_seconds() == 5
    state.update("frame", "180", source="stdout")  # New report precedes its clock field.
    state.update(legacy_key, legacy_value, source="stdout")
    assert state.get_processed_seconds() == 6
    assert state.source == "stdout"
    state.update("out_time_us", "7000000", source="stdout")
    assert state.get_processed_seconds() == 7


def test_malformed_text_clock_does_not_erase_last_accepted_time():
    state = FFmpegProgressState()
    state.update("out_time", "00:00:07.500000")
    state.update("out_time", "N/A")
    assert state.get_processed_seconds() == pytest.approx(7.5)


def test_size_estimate_tracks_complete_byte_growth_not_buffer_plateau():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()

    def packet(seconds, size):
        parser.feed_chunk(f"total_size={size}\nout_time_us={int(seconds*1000000)}\nprogress=continue\n".encode(), state)
        return state.estimated_output_bytes(30.0)

    assert packet(0.46, 3184) is None
    assert packet(4.83, 3184) is None  # Header only, no trustworthy rate.
    first = packet(5.50, 210572)
    assert first == round(210572 / (5.50 / 30.0))
    assert packet(9.71, 210572) == first  # Muxer hasn't reported new bytes.
    assert packet(10.21, 262144) == round(262144 / (10.21 / 30.0))
    assert packet(11, "N/A") is None
    assert packet(12, 100) is None  # New/regressed byte counter.
    assert packet(13, 200) == round(200 / (13 / 30.0))
    assert packet(14, 2**63) is None
    assert state.estimated_output_bytes(float("nan")) is None


def test_size_estimate_never_combines_unmatched_clock_and_byte_packets():
    state = FFmpegProgressState()
    parser = FFmpegProgressParser()
    parser.feed_chunk(b"total_size=100\nout_time_us=1000000\nprogress=continue\n", state)
    parser.feed_chunk(b"total_size=200\nprogress=continue\n", state)
    parser.feed_chunk(b"out_time_us=5000000\nprogress=continue\n", state)
    assert state.estimated_output_bytes(30.0) is None
    parser.feed_chunk(b"total_size=300\nout_time_us=6000000\nprogress=continue\n", state)
    assert state.estimated_output_bytes(30.0) == 1500


def test_size_estimate_stderr_fallback_and_source_change(monkeypatch):
    state = FFmpegProgressState()
    stderr = StderrProgressParser()
    stderr.feed_chunk(b"frame=10 fps=10 size=10kB time=00:00:02.00 speed=1x\r", state)
    assert state.estimated_output_bytes(20.0) is None
    stderr.feed_chunk(b"frame=20 fps=10 size=20kB time=00:00:04.00 speed=1x\r", state)
    assert state.estimated_output_bytes(20.0) == 102400
    FFmpegProgressParser().feed_chunk(b"total_size=22000\nout_time_us=5000000\nprogress=continue\n", state)
    assert state.estimated_output_bytes(20.0) is None


def test_final_size_uses_measured_file_not_stale_progress_counter(tmp_path):
    from types import SimpleNamespace

    out = tmp_path / "neutral.mkv"
    out.write_bytes(b"x" * 2000)
    enc = Encoder(_id="-1001:99", duration=20.0)
    enc._output_file = str(out)
    enc._input_bytes = 1000
    enc._progress_state.total_size = 999
    enc.process = SimpleNamespace(returncode=0)
    assert enc._compute_size_projection(100, is_final=True) == (2000, 2000, -100.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("targets", ["none", "lost_event", "lost_both", "lost_event_kept_log", "event", "log"])
async def test_milestones_survive_missing_telegram_targets(targets):
    encoder = Encoder(f"milestone_{targets}", duration=100.0)
    encoder.process = MagicMock(returncode=None)
    encoder._progress_interval = 1.0
    encoder.event = MagicMock() if targets not in ("none", "log") else None
    encoder.log_msg = MagicMock() if targets in ("lost_both", "lost_event_kept_log", "log") else None
    ticks = 0

    async def advance(_interval):
        nonlocal ticks
        ticks += 1
        if ticks <= 3:
            encoder._progress_state.out_time_us = ticks * 25_000_000
            encoder._progress_state.speed_factor = 1.0
            encoder._progress_state.speed_str = "1x"
        else:
            encoder.process.returncode = 0

    async def edit(*args, **kwargs):
        if targets in ("lost_event", "lost_both") or (
            targets == "lost_event_kept_log" and args[0] is encoder.event
        ):
            raise RuntimeError("message_not_found")
        return None

    with patch("asyncio.sleep", side_effect=advance), \
         patch.object(encoder, "_format_progress_messages", return_value=("event", "log")) as fmt, \
         patch("bot.workers.encoders.encode._bot.anomaly_alerts_enabled", False, create=True), \
         patch("bot.workers.encoders.encode.tg_gate.safe_edit_message", side_effect=edit) as send, \
         patch("bot.workers.encoders.encode.LOGS.info") as info:
        await encoder._progress_updater()

    milestones = [call.args[0] for call in info.call_args_list if "[Encoder] Milestone" in call.args[0]]
    assert len(milestones) == 3
    assert [line.split("Milestone ")[1].split("%")[0] for line in milestones] == ["25", "50", "75"]
    assert ticks == 4
    if targets == "none":
        assert fmt.call_count == send.call_count == 0
    elif targets in ("lost_event", "lost_both"):
        assert fmt.call_count == 1
        assert send.call_count == (2 if targets == "lost_both" else 1)
    elif targets == "lost_event_kept_log":
        assert fmt.call_count == 3
        assert send.call_count == 4
    else:
        assert fmt.call_count == send.call_count == 3
