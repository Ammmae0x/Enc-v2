# Implementation Plan: Safe Performance & FloodWait Hardening

This document outlines the targeted, high-confidence implementation plan derived from the exhaustive forensic code audit ([AUDIT_REPORT.md](file:///c:/Users/Ammar/Desktop/Enc-v2/AUDIT_REPORT.md)). Every proposed change is strictly non-speculative, preserves high-throughput media transfers, and eliminates documented sources of unnecessary Telegram control-plane pressure.

---

## Plan Overview

| Issue ID | Component | Severity | Description |
| :--- | :--- | :--- | :--- |
| **PLAN-01** | `upload.py` | HIGH | Implement explicit `pyro_errors.FloodWait` coordination and bounded retry in `upload_video()`. |
| **PLAN-02** | `download.py` | HIGH | Gate `progress_for_aria2` and `progress_for_qbit` through `tg_gate` and eliminate recursive FloodWait retries. |
| **PLAN-03** | `encode.py` | MEDIUM | Remove continuous `client.action()` background loop during multi-hour FFmpeg wait. |
| **PLAN-04** | `bot_utils.py` | MEDIUM | Cache Telethon `get_me()` in `post_to_tgph()` using `tg_gate.get_cached_me(tele)`. |
| **PLAN-05** | `queue_utils.py`| MEDIUM | Route batch user lookups through `tg_gate.get_cached_user()` to leverage 300s TTL cache. |
| **PLAN-06** | `queue.py` | HIGH | Enforce atomic queue operations with `async with queue_lock:` in `pencode()`. |
| **PLAN-07** | `download.py` | LOW | Cache `parse_dl()` string to eliminate redundant regex evaluation on progress ticks. |
| **PLAN-08** | `dl_helpers.py` | LOW | Replace modulo-10 floating-point check with monotonic 8s throttle and `tg_gate` execution. |
| **PLAN-09** | `tg_gate.py` | CRITICAL | Implement multi-priority request handling, scoped FloodWait tracking, and 30s hard sleep cap. |
| **PLAN-10** | `encode.py` | CRITICAL | Implement adaptive progress intervals, low-priority routing, and semantic success logging. |
| **PLAN-11** | `msg_utils.py` | CRITICAL | Route `report_encode_status` edits through `tg_gate` with try/except to safeguard completed jobs. |
| **PLAN-12** | `os_utils.py` | HIGH | Eliminate sequential pipe deadlocks in `enshell()` via concurrent stdout/stderr streaming. |
| **PLAN-13** | Multiple | HIGH | Route all direct message edits through `edit_message` and eliminate multi-hour sleeps in loops. |

---

## Detailed Plans for High-Confidence Issues

### PLAN-01: Video Upload FloodWait Handling and Retry

- **Issue**:
  In [bot/workers/uploaders/upload.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/upload.py#L126-L135), `upload_video()` only catches `pyro_errors.BadRequest` and generic `Exception`. When `message.reply_video()` encounters a `pyro_errors.FloodWait`, it is caught by `except Exception:`, logged as a failure, and aborted immediately without retrying.
- **Root Cause**:
  Asymmetry between `start()` (document upload path), which has dedicated `FloodWait` handling and retries, and `upload_video()`, which omitted the `FloodWait` exception block.
- **Proposed Change**:
  Add an explicit `except pyro_errors.FloodWait as e:` block in `upload_video()`:
  1. Record cooldown: `await tg_gate.record_flood_wait(e.value)`.
  2. Sleep: `await asyncio.sleep(e.value + 1)`.
  3. Retry: If `attempt < getattr(self, "max_retries", 3)`, recursively call `upload_video` with incremented attempt counter.
- **Files Affected**:
  - `bot/workers/uploaders/upload.py`
- **Compatibility Impact**:
  Zero. Fully compatible with existing `UploadCoordinator` and `transcode.py`.
- **Performance Impact**:
  Prevents aborting multi-gigabyte video uploads due to transient 5–10s rate limits.
- **FloodWait Impact**:
  Coordinates cooldown with `tg_gate`, preventing concurrent tasks from flooding while upload waits.
- **Testing Strategy**:
  Unit test mocking `message.reply_video` to raise `pyro_errors.FloodWait(value=1)` on attempt 1 and succeed on attempt 2.
- **Rollback Strategy**:
  Revert `upload.py` via `git checkout bot/workers/uploaders/upload.py`.

---

### PLAN-02: Gate Torrent Progress Loops and Eliminate Recursive Retries

- **Issue**:
  In [bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L550-L569) and [L653-L672](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L653-L672), `progress_for_aria2` and `progress_for_qbit` call `message.edit_text` directly without `tg_gate.execute`. On `FloodWait`, they execute uncoordinated recursive calls (`await self.progress_for_aria2(...)` / `await self.progress_for_qbit()`) without updating `tg_gate`.
- **Root Cause**:
  Torrent download progress handlers were implemented before `TelegramGate` was established and were not migrated to use the centralized gate coordinator.
- **Proposed Change**:
  1. Wrap `message.edit_text` in `await tg_gate.execute(...)`.
  2. In `except pyro_errors.FloodWait as e:`, call `await tg_gate.record_flood_wait(e.value)`.
  3. Replace recursive function calls with iterative `continue` statements within the existing loop.
- **Files Affected**:
  - `bot/workers/downloaders/download.py`
- **Compatibility Impact**:
  Zero. Status display text and UI buttons remain identical.
- **Performance Impact**:
  Prevents stack overflow on long-running downloads and avoids uncoordinated rate-limit violations.
- **FloodWait Impact**:
  Ensures torrent downloads respect global account cooldowns.
- **Testing Strategy**:
  Unit test mocking `message.edit_text` during torrent progress to raise `FloodWait`, asserting that `tg_gate.record_flood_wait` is called and execution continues without recursive invocation.
- **Rollback Strategy**:
  Revert `download.py` via `git checkout bot/workers/downloaders/download.py`.

---

### PLAN-03: Remove Continuous Chat Action Polling During Encoding

- **Issue**:
  In [bot/workers/encoders/encode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/encoders/encode.py#L353), `async with self.client.action(self.event.chat_id, action): await self.process.wait()` fires an action RPC every 4 seconds continuously throughout the entire FFmpeg encode.
- **Root Cause**:
  Wrapping a multi-hour process wait inside Telethon's recurring `client.action()` context manager.
- **Proposed Change**:
  Send a single one-off chat action notice if enabled, or remove the recurring context manager and await `self.process.wait()` directly.
- **Files Affected**:
  - `bot/workers/encoders/encode.py`
- **Compatibility Impact**:
  Zero. Encoding functionality is completely unaffected.
- **Performance Impact**:
  Eliminates ~900 redundant Telegram API calls per hour per running encode.
- **FloodWait Impact**:
  Substantially lowers background API baseline, preserving token rate limits for real user requests.
- **Testing Strategy**:
  Run unit test asserting `await_completion()` executes without invoking recurring action loops.
- **Rollback Strategy**:
  Revert `encode.py` via `git checkout bot/workers/encoders/encode.py`.

---

### PLAN-04: Cache Telethon `get_me` in Telegraph Post Generation

- **Issue**:
  In [bot/utils/bot_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/bot_utils.py#L488-L490), `post_to_tgph()` calls `(await tele.get_me()).first_name` and `(await tele.get_me()).username` consecutively on every transcode completion, firing two raw MTProto requests.
- **Root Cause**:
  Direct client invocation without checking the existing `TelegramGate` entity cache.
- **Proposed Change**:
  Use `me = await tg_gate.get_cached_me(tele, client_key="tele")` and read `me.first_name` and `me.username` from the cached entity.
- **Files Affected**:
  - `bot/utils/bot_utils.py`
- **Compatibility Impact**:
  Zero. Telegraph author name and link remain identical.
- **Performance Impact**:
  Saves 2 MTProto roundtrips per completed video transcode.
- **FloodWait Impact**:
  Eliminates control-plane spikes at job completion.
- **Testing Strategy**:
  Unit test asserting `post_to_tgph()` calls `get_cached_me` instead of direct `tele.get_me()`.
- **Rollback Strategy**:
  Revert `bot_utils.py` via `git checkout bot/utils/bot_utils.py`.

---

### PLAN-05: Entity Caching for Queue Message Rendering

- **Issue**:
  In [bot/utils/queue_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/queue_utils.py#L84), `get_queue_msg()` calls `await pyro.get_users(list(user_ids))` directly, bypassing the TTL cache in `tg_gate`.
- **Root Cause**:
  `queue_utils.py` was not updated when `tg_gate.get_cached_user` was introduced.
- **Proposed Change**:
  Query each unique user ID via `await tg_gate.get_cached_user(pyro, uid)`. If not in cache, `tg_gate` fetches and caches for 300 seconds.
- **Files Affected**:
  - `bot/utils/queue_utils.py`
- **Compatibility Impact**:
  Zero. Output text and user mentions remain identical.
- **Performance Impact**:
  Instant `/queue` response times when querying queues with familiar users.
- **FloodWait Impact**:
  Prevents `get_users` rate limit penalties during frequent `/queue` checks.
- **Testing Strategy**:
  Unit test asserting that calling `get_queue_msg()` twice invokes `pyro.get_users` only on the first call.
- **Rollback Strategy**:
  Revert `queue_utils.py` via `git checkout bot/utils/queue_utils.py`.

---

### PLAN-06: Atomic Queue Operations with `queue_lock` in `pencode`

- **Issue**:
  In [bot/workers/handlers/queue.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/handlers/queue.py#L776-L820), `pencode()` checks `if name in item:` and updates `_bot.queue` without acquiring `queue_lock`. Concurrent incoming user uploads can race, bypassing deduplication.
- **Root Cause**:
  Omission of `async with queue_lock:` around the queue check and insert sequence.
- **Proposed Change**:
  Wrap the duplicate check and `queue.update(...)` inside `async with queue_lock:`.
- **Files Affected**:
  - `bot/workers/handlers/queue.py`
- **Compatibility Impact**:
  Zero. Queue behavior remains identical.
- **Performance Impact**:
  Negligible lock overhead (< 0.1ms).
- **FloodWait Impact**:
  Prevents duplicate jobs from being queued and simultaneously transacting on Telegram.
- **Testing Strategy**:
  Concurrency test dispatching 10 simultaneous `pencode` tasks for the same file, asserting only 1 is enqueued.
- **Rollback Strategy**:
  Revert `queue.py` via `git checkout bot/workers/handlers/queue.py`.

---

### PLAN-07: Cache Static Filename Parsing in Downloader

- **Issue**:
  In [bot/workers/downloaders/download.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/download.py#L414), `await parse_dl(self.file_name)` is invoked on every 8-second progress tick, repeatedly re-running regex parsing on an immutable filename.
- **Root Cause**:
  Dynamic call placed inside the progress loop instead of pre-computing during initialization.
- **Proposed Change**:
  Compute `self._cached_dl_info = await parse_dl(self.file_name)` once in `start()` after setting `self.file_name`, and reference `self._cached_dl_info` in `progress_for_pyrogram`.
- **Files Affected**:
  - `bot/workers/downloaders/download.py`
- **Compatibility Impact**:
  Zero. Content of the progress display remains unchanged.
- **Performance Impact**:
  Eliminates redundant regex evaluation and string formatting on every progress update.
- **FloodWait Impact**:
  Lowers async event-loop latency during high-speed downloads.
- **Testing Strategy**:
  Unit test verifying `parse_dl` is called exactly once per download lifecycle.
- **Rollback Strategy**:
  Revert `download.py` via `git checkout bot/workers/downloaders/download.py`.

---

### PLAN-08: Fix Modulo-10 API Burst in Dormant Download Helper Callback

- **Issue**:
  In [bot/workers/downloaders/dl_helpers.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/downloaders/dl_helpers.py#L247), `round(diff % 10.00) == 0` evaluates to `True` for an entire 1-second floating-point window. If `download2()` is ever called with a message, `message.edit_text` would fire 20–50 edits per second.
- **Root Cause**:
  Use of floating-point modulo arithmetic instead of monotonic timestamp diffs, combined with un-gated raw Pyrogram edit calls and missing reentrancy protection.
- **Proposed Change**:
  1. Add an instance variable or closure timestamp `last_edit` and boolean guard `editing`.
  2. Throttle edits: `if (now - last_edit >= 8.0 or current == total) and not editing:`.
  3. Route `message.edit_text` through `tg_gate.execute(..., max_wait=1.0, raise_on_flood=False, max_retries=1)`.
  4. Reset `editing = False` in a `finally` block.
- **Files Affected**:
  - `bot/workers/downloaders/dl_helpers.py`
- **Compatibility Impact**:
  100% backward compatible.
- **Performance Impact**:
  Hardens helper function against future regressions if connected to active pipeline.
- **FloodWait Impact**:
  Eliminates potential 20-50 req/sec control-plane bursts.
- **Testing Strategy**:
  Unit test simulating rapid chunk notifications across a 15-second window, verifying that `edit_text` is called at most twice.
- **Rollback Strategy**:
  Revert `dl_helpers.py` via `git checkout bot/workers/downloaders/dl_helpers.py`.

---

### PLAN-09: Scoped Rate Limiting, Multi-Priority Queueing, and Hard Sleep Cap in TelegramGate

- **Issue**:
  When an edit operation encountered a 10.2 hour FloodWait (`36809s`), `TelegramGate` recorded a global cooldown that blocked all subsequent operations—including cancellations, user commands, completion notifications, and background queue workers—effectively paralyzing the bot for half a day.
- **Root Cause**:
  Lack of request priority tiers, un-scoped global cooldown tracking, and unbounded async sleep loops that attempted to wait out arbitrary multi-hour FloodWaits.
- **Proposed Change**:
  1. Add request priority levels: `PRIORITY_HIGH` (1), `PRIORITY_NORMAL` (2), `PRIORITY_LOW` (3).
  2. Implement scoped cooldown tracking: categorize calls by method (`edit`, `send`, `media_group`, `callback`, `global`) and `(chat_id, msg_id)`.
  3. Enforce a strict sleep ceiling: `MAX_FLOOD_SLEEP = 30.0s`. Any FloodWait exceeding 30s is NEVER waited out in `asyncio.sleep`; it returns `None` (or raises immediately when requested) to prevent task starvation.
  4. Ensure low-priority operations (progress updates) NEVER wait on FloodWait cooldowns.
  5. Add dedicated semaphore for `send_media_group` and bound entity caches to 500 items.
- **Files Affected**:
  - `bot/utils/tg_gate.py`
- **Compatibility Impact**:
  100% backward compatible with existing call signatures.
- **Performance Impact**:
  Completely isolates edit rate-limits from critical bot commands, cancellations, and media transfers.
- **Testing Strategy**:
  `tests/test_floodwait_incident_regression.py` validates scoped isolation, sleep caps, and immediate execution of independent calls.

---

### PLAN-10: Adaptive Progress Pacing, Low-Priority Routing, and Semantic Logging in Encoder

- **Issue**:
  `_progress_updater` emitted edits every 4 seconds continuously across long encodes (~900 edits/hour). When rate-limited, it logged `TELEGRAM PROGRESS EDIT SUCCESS` even though the edit was skipped, and on exception it bypassed the gate via raw `await event.edit(...)`.
- **Root Cause**:
  Fixed 4-second update interval without media duration awareness or completion phase awareness, failure to verify `tg_gate.execute` return values, and ungated fallback exception blocks.
- **Proposed Change**:
  1. Implement adaptive progress intervals: 4.0s for short clips (<= 30s), 8.0s for standard encodes, and 15.0s near completion (>98%).
  2. Route periodic progress updates through `tg_gate.execute` with `priority=PRIORITY_LOW, max_wait=0.0, raise_on_flood=False`.
  3. Correct semantic logging: log `SUCCESS` only when `res is not None`; log `SKIPPED/THROTTLED` otherwise.
  4. Remove all raw `event.edit()` and `log_msg.edit()` fallback blocks.
  5. Safeguard final progress dispatch in `await_completion` with try/except so Telegram failures never abort successful transcode jobs.
- **Files Affected**:
  - `bot/workers/encoders/encode.py`
- **Compatibility Impact**:
  100% backward compatible.
- **Performance Impact**:
  Reduces encoding progress RPC volume by 60–75%.
- **Testing Strategy**:
  Full test coverage in `tests/test_ffmpeg_progress.py` and `tests/test_floodwait_incident_regression.py`.

---

### PLAN-11: Route `report_encode_status` Edits Through TelegramGate to Safeguard Completed Jobs

- **Issue**:
  When an encode finishes with `returncode == 0`, `report_encode_status` invoked `await msg.edit(reply)` directly without `tg_gate` and without exception handling. When Telegram responded with `FloodWaitError: 36809s`, the unhandled exception crashed the worker and aborted the pipeline.
- **Root Cause**:
  Direct Telethon API call bypassing central rate limiter and missing try/except error boundaries on post-encode Telegram reporting.
- **Proposed Change**:
  1. Route all `msg.edit` and `log_msg.edit` calls in `report_encode_status` through `tg_gate.execute(..., priority=PRIORITY_NORMAL, max_wait=5.0, raise_on_flood=False)`.
  2. Wrap status edits in try/except blocks so Telegram reporting errors never mark a successfully completed encode as failed.
- **Files Affected**:
  - `bot/utils/msg_utils.py`
- **Compatibility Impact**:
  100% backward compatible.
- **Performance Impact**:
  Guarantees that completed encoding artifacts are safely preserved and passed to the upload coordinator even under sustained Telegram rate limiting.
- **Testing Strategy**:
  `test_report_encode_status_survives_floodwait_and_preserves_job` in `tests/test_floodwait_incident_regression.py`.

---

### PLAN-12: Eliminate Sequential Pipe Deadlocks in `enshell()`

- **Issue**:
  `enshell()` read `process.stderr` until EOF before reading `process.stdout`. For commands producing >64KB on stdout, the OS pipe buffer filled up, blocking the child process on stdout write, while Python blocked on stderr read. This caused a permanent async deadlock.
- **Root Cause**:
  Sequential pipe reading rather than concurrent streaming via `asyncio.gather`.
- **Proposed Change**:
  1. Read `stdout` and `stderr` concurrently using `asyncio.gather(_read_stdout(), _read_stderr())`.
  2. Maintain memory caps (`max_stderr=64KB`, `max_stdout=1MB`) to prevent memory growth.
  3. Ensure `await process.wait()` is called so process returncodes are set and zombies are prevented.
- **Files Affected**:
  - `bot/utils/os_utils.py`
- **Compatibility Impact**:
  100% backward compatible.
- **Performance Impact**:
  Eliminates hangs on verbose `ffprobe` and shell executions.
- **Testing Strategy**:
  `test_enshell_concurrent_pipe_streaming_no_deadlock` in `tests/test_floodwait_incident_regression.py`.

---

### PLAN-13: System-Wide Elimination of Ungated Edits and Multi-Hour Worker Freezes

- **Issue**:
  Scattered direct `.edit()` calls in `queue.py`, `batch_utils.py`, `upload.py`, `dump.py`, `manage.py`, `rebut.py`, `stuff.py`, and `before.py` bypassed `tg_gate` and slept for unbounded durations on FloodWait (e.g. `await asyncio.sleep(e.seconds)`). Furthermore, `something()` in `after.py` looped `sleep(min(rem, 15.0))` for the entire duration of any FloodWait.
- **Root Cause**:
  Inconsistent use of utility helpers and lack of centralized FloodWait sleep bounding.
- **Proposed Change**:
  1. Replace all direct message edits with `edit_message()` or `tg_gate.execute()`.
  2. Cap all `FloodWaitError` / `pyro_errors.FloodWait` sleep intervals in handlers to `min(float(seconds), 30.0)`.
  3. In `after.py:something()`, only briefly pause if `0 < rem <= 30.0s`. If `rem > 30.0s`, continue local queue processing.
  4. Wrap `something()` loop body in `try/except Exception` so worker task never silently dies.
  5. Remove recurring `client.action()` context managers from long-running command handlers.
- **Files Affected**:
  - `bot/startup/after.py`
  - `bot/startup/before.py`
  - `bot/utils/batch_utils.py`
  - `bot/utils/msg_utils.py`
  - `bot/workers/handlers/queue.py`
  - `bot/workers/handlers/manage.py`
  - `bot/workers/handlers/rebut.py`
  - `bot/workers/handlers/stuff.py`
  - `bot/workers/uploaders/dump.py`
  - `bot/workers/uploaders/upload.py`
- **Compatibility Impact**:
  100% backward compatible.
- **Performance Impact**:
  Eliminates all unhandled FloodWait crashes and prevents queue processing freezes.
- **Testing Strategy**:
  Verified via test suite and `test_something_worker_loop_does_not_sleep_for_hours` regression test.

---

### PLAN-14: TelegramGate Method Category Scoping for Send, Delete, and Callback (Incident A)

- **Issue**:
  When Telegram returned a 25,468s (~7-hour) FloodWait on `send_message`, `tg_gate.record_flood_wait` lacked an explicit branch for `cat == "send"`. It fell into `else: self._flood_wait_until = target`, poisoning the global FloodWait timestamp and causing `is_flooded()` to report global saturation.
- **Root Cause**:
  `tg_gate.py` only scoped `"edit"` and `"media_group"` separately from global.
- **Implemented Solution**:
  1. Updated `record_flood_wait` with explicit `elif cat in ("send", "delete", "callback"):` handling that stores cooldown in `_method_flood_until[cat]` and never touches `_flood_wait_until`.
  2. Updated `_categorize_method` to recognize category names directly and normalize `send` keywords.
  3. Added chat-scoped send flood tracking in `_message_flood_until[(int(chat_id), 0)]`.
- **Files Affected**:
  - `bot/utils/tg_gate.py`
- **Verification**:
  `test_send_floodwait_25468s_scoped_and_does_not_block_edits_or_global` in `tests/test_floodwait_incident_regression.py`.

---

### PLAN-15: Pyrogram Media Pre-Validation and Iterative Download Retries (Incident B)

- **Issue**:
  `Downloader.start()` crashed with `AttributeError: 'NoneType' object has no attribute 'file_id'` when called with `file=None` and `message=None` (or message without media). Furthermore, it performed recursive retries on FloodWait.
- **Root Cause**:
  Lack of pre-download validation of `pyro.download_media()` target objects and recursive retry anti-pattern.
- **Implemented Solution**:
  1. Created `validate_pyrogram_media(target) -> Tuple[bool, str, str]` to validate target objects before Pyrogram invocation.
  2. Handled invalid targets by logging detailed diagnostic context (job ID, chat ID, media type, failure reason), setting `self.download_error`, cleaning up, unregistering, and returning `None`.
  3. Converted recursive FloodWait retries into an iterative `while curr_attempt <= max_attempts:` loop.
  4. Aborted immediately without sleeping for FloodWaits > 30.0s during downloads.
- **Files Affected**:
  - `bot/workers/downloaders/download.py`
- **Verification**:
  `test_validate_pyrogram_media_rejects_none_and_invalid_media` and `test_downloader_handles_none_media_gracefully_no_attribute_error` in `tests/test_floodwait_incident_regression.py`.

---

### PLAN-16: Transcode Queue Eviction (`force=True`) and Logger Storm Throttling

- **Issue**:
  When an exception occurred in `transcode.py:thing()`, `skip(queue_id)` was called. Because `ejob.pending()` remained `True` on multi-pass jobs, `skip()` returned early without popping the queue. The broken job remained in `_bot.queue`, creating an infinite crash loop every 5 seconds. Each cycle invoked `logger(Exception)` -> `tele.send_message(LOG_CHANNEL)`, hammering Telegram until a 25,468s FloodWait occurred.
- **Root Cause**:
  `skip()` lacked unconditional eviction capability on unrecoverable failures, and `transcode.py` line 245 overwrote the media message with `msg_p`.
- **Implemented Solution**:
  1. Added `force=False` to `skip(queue_id, force=False)` which executes `ejob.complete()` and `einfo.batch = None` before popping from both `queue` and `bqueue`.
  2. Replaced all fatal error and cancellation exits in `transcode.py` with `skip(queue_id, force=True)`.
  3. Verified source media message existence before attempting download in `transcode.py`, force-skipping broken jobs immediately.
  4. Eliminated variable overwrite `message = msg_p`.
  5. Safely guarded `f_msg.text` in `report_failed_download` processing.
  6. Throttled `group_logger` with 3-second rate limiting and immediate bypass when `tg_gate.is_flooded(method="send")`.
  7. Added `tg_gate.is_flooded(method="send")` check in `onstart()` before startup greetings.
- **Files Affected**:
  - `bot/workers/auto/transcode.py`
  - `bot/utils/log_utils.py`
  - `bot/startup/after.py`
- **Verification**:
  `test_skip_force_evicts_job_with_pending_passes_and_batches` in `tests/test_floodwait_incident_regression.py`.
