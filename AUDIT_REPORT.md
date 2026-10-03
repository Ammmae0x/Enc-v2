# Forensic Audit & Implementation Report: Screenshot Gallery & wzgram Migration

**Target Repository:** `ammmae2312/Enc-v2`  
**Target Branch:** `main`  
**Integrated Branch:** `feat/wzgram-migration`  
**Merge Commit:** `c4f59ab`  
**Status:** Completed & Pushed to `origin/main`  

---

## 1. Screenshot Gallery Audit & Restoration

### 1.1 Root Cause Analysis (Why the 10-Image Gallery Was Not Appearing)
Prior to this integration, the screenshot gallery feature suffered from three distinct failure points across the pipeline:
1. **False-Positive Pre-flight Guard in `transcode.py`:**
   - In [bot/workers/auto/transcode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/auto/transcode.py), line 237 contained:
     ```python
     if not message or getattr(message, "empty", False) or not getattr(message, "media", None):
     ```
     When `message.empty` was a truthy mock or evaluated loosely in Python, or when incoming media messages had transient metadata attributes, the worker prematurely aborted the job before transcode or upload ever began. This prevented the downstream post-upload screenshot hook (`if up: upload_screenshot_gallery(...)`) from ever executing.
2. **Fragile Subprocess Frame Extraction & Black/Blank Frame Rejection:**
   - [bot/utils/screenshot_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/screenshot_utils.py) previously invoked FFmpeg via `asyncio.create_subprocess_shell` with formatted shell string interpolations. On filenames containing spaces, brackets, or shell metacharacters, frame extraction aborted or hung.
   - There was no process execution timeout, leading to potential zombie FFmpeg processes.
   - Extracted frames during video fade-ins or black title cards were not filtered, producing blank images.
3. **Cross-Test State Leakage Poisoning TelegramGate:**
   - The test suite's `test_floodwait_incident_regression.py` registered an artificial 36,809s global FloodWait cooldown on the singleton `TelegramGate`. Because `tg_gate` was not reset between test runs, subsequent rate-limit and gallery tests were silently throttled or blocked.

### 1.2 Exact Files & Functions Modified
- [bot/workers/auto/transcode.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/auto/transcode.py):
  - Function: `thing()`
  - Fix: Hardened `getattr(message, "empty", False) is True` check.
  - Verified post-upload trigger sequence:
    ```python
    if up:
        # Generate 10-frame screenshots from final transcoded video
        screenshot_items = await generate_screenshots(
            video_path=out,
            count=10,
            chat_id=chat_id,
            queue_id=queue_id,
            add_timestamp_badge=True,
        )
        if screenshot_items:
            await upload_screenshot_gallery(
                chat_id=chat_id,
                screenshot_items=screenshot_items,
                reply_to_message_id=up.id,
                title=clean_title,
            )
    ```
- [bot/utils/screenshot_utils.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/screenshot_utils.py):
  - Functions: `_extract_frame()`, `generate_screenshots()`, `calculate_screenshot_timestamps()`, `overlay_timestamp_badge()`, `cleanup_screenshots()`
  - Fix: Converted subprocess execution to `asyncio.create_subprocess_exec` with explicit argument list (`sys.executable` / `ffmpeg` executable path without shell expansion), added 15-second bounded execution timeout, integrated `is_image_blank_or_black()` detection with candidate timestamp jittering (`+0.5s` / `-0.5s`), and verified atomic PIL badge overlay.
- [bot/workers/uploaders/gallery.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/workers/uploaders/gallery.py):
  - Function: `upload_screenshot_gallery()`
  - Fix: Added dual import fallback for `InputMediaPhoto` (`wzgram.types` -> `pyrogram.types`), title sanitization (stripping unescaped markdown backticks), routing via `tg_gate.execute_media_group(pyro.send_media_group)` under dedicated media group semaphore, iterative FloodWait retries, and complete failure isolation (exceptions logged; parent video upload remains successful).
- [bot/utils/tg_gate.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/utils/tg_gate.py):
  - Added `_safe_int()` conversion to prevent mock `TypeError` exceptions.
  - Preserved no-arg `get_flood_wait_remaining()` for global floodwait checking, with method-scoped overload (`method="send"`).
  - Added `reset()` method to clear cooldowns and caches cleanly.

### 1.3 How 10 Screenshots Are Generated
1. **Timestamp Calculation (`calculate_screenshot_timestamps`):**
   - For videos with `duration >= 5.0s`: Divides duration into 10 evenly spaced percentiles between 5% and 95% (`step = (0.95 - 0.05) / 9`).
   - For short videos (`< 5.0s`): Calculates adaptive intervals capped at `min(count, int(duration))`.
   - Guaranteed strictly monotonic increasing order.
2. **Subprocess Extraction (`_extract_frame`):**
   - Spawns: `ffmpeg -ss <timestamp> -i <video_path> -frames:v 1 -q:v 2 <output_path> -y` via `asyncio.create_subprocess_exec`.
   - Timeout: 15 seconds. If exceeded, terminates and kills FFmpeg subprocess.
   - Validation: Verifies file existence and non-zero byte size.
3. **Black Frame Detection & Fallback:**
   - Runs `is_image_blank_or_black(img_path)`. If black/blank, attempts adjacent extraction at `ts + 0.5s` or `ts - 0.5s`.
4. **Timestamp Badge Overlay:**
   - Overlays `HH:MM:SS` (or `MM:SS`) badge in bottom-right corner using PIL/Pillow with semi-transparent dark background for readability.

### 1.4 How Gallery Upload Works
1. Validates generated screenshots, sorting chronologically by timestamp.
2. Builds `InputMediaPhoto` album with caption on the first image:
   - `Title: <sanitized_title>`
   - `Resolution: <width>x<height>`
   - `Duration: <HH:MM:SS>`
3. Dispatches via `tg_gate.execute_media_group(pyro.send_media_group, ...)`:
   - Uses dedicated `_media_group_semaphore` (concurrency = 1) so album uploads never starve control-plane message edits.
   - Iterative FloodWait handling: records floodwait duration to `tg_gate`, sleeps iteratively (`value + 1`), and retries up to `max_retries`.
4. Cleanup: `cleanup_screenshots()` removes all temporary JPEG files and album directory in a `finally:` block.
5. Isolation: If Telegram rejects the gallery (e.g., `BadRequest`, persistent flood), the error is logged and suppressed so the primary video message is never marked as failed.

---

## 2. wzgram Integration Audit

### 2.1 Branch & Commits Integrated
- **Branch:** `origin/feat/wzgram-migration`
- **Merge Base:** `434773ba29a7c42dc9fb01db67065ddfefd9f9dc`
- **Integrated Commits:**
  - `42b1890`: `feat(wzgram): migrate from pyrogram to wzgram with warpcrypto and connection pooling`
  - `69f01d2`: `docs: update documentation for wzgram migration`
  - `6c82ecd`: `ci: update CI workflow for wzgram migration`

### 2.2 Files Changed & Architectural Adaptations
- [requirements.txt](file:///c:/Users/Ammar/Desktop/Enc-v2/requirements.txt):
  - Updated to `wzgram[fast]>=3.0.36`, `cryptg>=0.4.0`, and platform-guarded `uvloop>=0.21.0; sys_platform != "win32"`.
- [bot/__init__.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/__init__.py):
  - Added safe engine initialization with `inspect.signature` checks:
    ```python
    client_kwargs = {
        "name": "enc",
        "api_id": API_ID,
        "api_hash": API_HASH,
        "bot_token": BOT_TOKEN,
        "workers": min(32, (os.cpu_count() or 4) * 4),
    }
    # Pass max_concurrent_transmissions only if supported by the client
    sig = inspect.signature(Client.__init__)
    if "max_concurrent_transmissions" in sig.parameters:
        client_kwargs["max_concurrent_transmissions"] = getattr(config, "MAX_CONCURRENT_TRANSMISSIONS", 10)
    ```
- [bot/config.py](file:///c:/Users/Ammar/Desktop/Enc-v2/bot/config.py):
  - Configured `TG_DL_CLIENT = os.environ.get("TG_DL_CLIENT", "wzgram")`
  - Configured `TG_UL_CLIENT = os.environ.get("TG_UL_CLIENT", "wzgram")`
  - Configured `MAX_CONCURRENT_TRANSMISSIONS = int(os.environ.get("MAX_CONCURRENT_TRANSMISSIONS", "10"))`
- [scripts/benchmark_engine.py](file:///c:/Users/Ammar/Desktop/Enc-v2/scripts/benchmark_engine.py):
  - Added engine benchmark script for measuring download/upload and crypto performance.
- [tests/test_wzgram_integration.py](file:///c:/Users/Ammar/Desktop/Enc-v2/tests/test_wzgram_integration.py):
  - Added comprehensive test suite verifying engine identity, warpcrypto acceleration, client parameters, exceptions compatibility, and types compatibility.

### 2.3 Compatibility & Telegram Async Anti-Patterns Compliance
- **Media Plane Ungated:** `download_media`, `reply_video`, and `reply_document` are never wrapped in control-plane semaphores. MTProto chunk streaming remains parallel and unblocked.
- **Dedicated Media Group Semaphore:** `send_media_group` uses its own semaphore in `tg_gate`, preventing lock contention with status edit updates.
- **Iterative FloodWait Retries:** All FloodWait retry loops in upload, download, and gallery pipelines use `while curr_attempt <= max_retries:` with explicit sleeps instead of recursive calls.
- **Preserved `main` Fixes:** FFmpeg live progress monitoring, subprocess pipe handling, dump uploader safety, and queue resilience remain 100% intact.

---

## 3. Regression & Test Suite Verification

### 3.1 Full Test Suite Execution Summary
Execution command: `pytest tests/ -v`
Result: **196 passed in 32.63s (100% PASS)**

### 3.2 Breakdown of Relevant Test Suites
- **Screenshot & Gallery Pipeline:**
  - `tests/test_screenshot_gallery.py`: 9/9 passed
  - `tests/test_post_upload_screenshot_flow.py`: 3/3 passed
- **wzgram Engine & Cryptography:**
  - `tests/test_wzgram_integration.py`: 7/7 passed
- **Telegram Rate Limiting & FloodWait:**
  - `tests/test_telegram_rate_limiting.py`: 8/8 passed
  - `tests/test_telegram_gate.py`: 7/7 passed
  - `tests/test_floodwait_incident_regression.py`: 10/10 passed
- **Upload Safety & Coordinator:**
  - `tests/test_upload_safety.py`: 5/5 passed
  - `tests/test_upload_bad_request.py`: 2/2 passed
  - `tests/test_upload_coordinator.py`: 6/6 passed
- **Thumbnail Sizing & Detection:**
  - `tests/test_thumbnail_sizing.py`: 15/15 passed

---

## 4. Git Delivery Verification

- **Working Branch:** `main`
- **Merge Commit:** `c4f59ab` (`feat: restore screenshot gallery and integrate wzgram`)
- **Remote Push Confirmation:**
  ```text
  To https://github.com/ammmae2312/Enc-v2.git
     13ef2db..c4f59ab  main -> main
  ```
- **Git Status:**
  ```text
  On branch main
  Your branch is up to date with 'origin/main'.
  nothing to commit, working tree clean
  ```
