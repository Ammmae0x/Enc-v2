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
