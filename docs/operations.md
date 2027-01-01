# Deployment and operations

[← Back to Enc-v2](../README.md) · [Configuration](configuration.md) · [Commands](commands.md)

- [Local / VPS deployment](#local--vps-deployment)
- [Railway deployment](#railway-deployment)
- [Web dashboard](#web-dashboard)
- [Live controls and smart intake](#live-controls-and-smart-intake)
- [Persistence and upgrades](#persistence-and-upgrades)
- [Troubleshooting](#troubleshooting)

## Local / VPS deployment

Start with the [Docker or Python quick start](../README.md#quick-start). The repository’s CI tests Python 3.13. A native install needs `ffmpeg`, `ffprobe`, and MediaInfo on the system path. For torrent jobs, configure the aria2 or qBittorrent service you intend to use and install the corresponding Python client if needed:

```bash
python -m pip install aria2p qbittorrent-api
```

On a local or VPS install, `python -m bot` starts the bot directly. The repository also provides `bash run.sh` and `bash srun.sh`. Outside Railway, the normal launcher checks the optional self-update settings before starting the bot. Review [update settings](configuration.md#updates) before enabling self-updates.

With Docker, restarting the same container is not the same as replacing it. Before removing or recreating a container, back up its state and use a persistent working directory for SQLite, or configure MongoDB for queue persistence.

## Railway deployment

1. Create a Railway project and connect your fork as a service.
2. Let Railway build the repository’s [Dockerfile](../Dockerfile). It installs FFmpeg and starts the bot with `bash run.sh`; the launcher skips runtime Git self-updates on Railway.
3. In **Service → Variables**, set `APP_ID`, `API_HASH`, `BOT_TOKEN` and `OWNER`.
4. Choose [upload destinations](configuration.md#upload-destinations). Telegram is the default. Add `TURBO_API_KEY` when you select `turbo`.
5. Decide where persistent state lives before deploying. An ephemeral working directory can lose SQLite, remembered browser sessions, settings, and queued work on redeploy.

**Safe Telegram update workflow:** `/update` or `/update status` is read-only and shows the deployed revision and maintenance state. `/update prepare` arms the existing maintenance drain; the worker waits for active stages and pending durable state writes before reporting `Drained`. Only then deploy the desired GitHub revision through Railway. `/update cancel` releases maintenance without removing unrelated pause reasons. These commands never restart or redeploy the container themselves.

MongoDB persists the queue when `DATABASE_URL` is configured. It does not make the container’s media workspace or local settings files persistent. Keep those on a writable volume when they need to survive; see [backup and recovery](configuration.md#recovery).

With the dashboard enabled, use `/healthz` for the service health check. If the dashboard is disabled, do not configure a health check against that port.

## Web dashboard

The dashboard starts unless `WEB_DASHBOARD_ENABLED=false`. It listens on `WEB_DASHBOARD_PORT` when set, otherwise Railway’s `PORT` or 8080. The dashboard is at `/`; `/healthz` is the public health endpoint. A port conflict is logged without stopping the bot.

- Send `/web` to the bot privately for a single-use link and a five-minute sign-in code. Approve only sign-ins you initiated. `/web status` lists session counts and `/web revoke` revokes sessions.
- Keep a publicly reachable dashboard behind HTTPS. The local Docker example binds only to loopback. An optional `WEB_DASHBOARD_TOKEN` enables token sign-in and Bearer API authentication; revoking browser sessions does not rotate that token.
- Browser sessions normally last eight hours; remembered sessions last up to 30 days. Persist `bot_state.sqlite3` if sessions must survive a redeploy.
- API clients use `Authorization: Bearer <token>`. Every POST, PUT, PATCH and DELETE requires `X-Enc-Dashboard: 1` and the dashboard’s exact `Origin` (or a same-origin `Referer` when Origin is absent). This applies to login, Telegram and bearer clients too. Null origins and mismatched schemes or ports are rejected. Configure trusted proxies to overwrite forwarded host, scheme and client address headers. Refresh after a queue revision conflict before trying the action again.

### Dashboard views and previews

- **Settings → Dashboard Privacy:** independently switch on **Hide filenames** and **Hide NSFW badges**. Changes take effect immediately and are stored in this browser, rather than in the bot’s runtime settings. The dashboard masks displayed media names (including queue, active transfers, Live and History), relevant log/error details, and/or NSFW badges and scan statuses. Queue controls and search remain usable. This is visual concealment, not access control: authorized API data, downloads/exports, media images, detection, and Telegram messages are unchanged.

- **Queue:** use **Auto layout** for cards on narrow screens and a table on desktop, or select **Cards** or **Table** directly. Choose **Auto rows** to show 100 jobs per page when the queue exceeds 200 jobs, or select **100 per page**, **250 per page**, or **All rows**. Search and stage filters span the entire queue, and positions and actions still use the full queue order. These preferences are saved in your browser; background queue updates preserve the visible job when possible and keep unmodified row controls mounted.
  - **Pause After Current:** finish active work, suppress lookahead prefetch and pause before starting another job. **Pause Armed** means a pause is pending, not necessarily that the queue has stopped. Choose **Cancel Pause After** to disarm while pending; after the queue has paused, use the normal Resume control or `/pause off`. For a deployment, use `/pause drain` and wait for the drain notification instead.
- **Presets:** open **Preset Composer** to preview codec, bit depth, CRF, speed and Studio options. AV1 uses numeric speed presets (8, 6, 4 for Fast, Medium, Slow); AVC/HEVC retain named speeds. If the Studio planner fails for selected options, the incomplete preview cannot be copied. Retry without reselecting the options. When no planner-dependent options are selected, a clearly labeled base command remains available.
- **Settings → Media Previews:** `smart_auto_thumb_enabled` defaults on. If no custom or per-job thumbnail takes precedence, sample up to five frames from the primary picture interval (one for a clip shorter than five seconds) and select for visible detail and exposure. The result is a JPEG no larger than 320 px on either side and under 200 KiB. If selection cannot complete, use the existing thumbnail generator. Turning this off does not remove saved custom thumbnails.
- **Overview:** the Prefetch card identifies the video being cached and shows downloaded bytes, total size when known, speed and ETA. If a transfer callback has no total but the current job has an expected size, progress and ETA are marked as estimates (≈ / Est.). With no reliable total, the percentage stays unknown. The progress display eases between confirmed readings; it never predicts progress beyond the latest reading, and resets immediately when work changes, pauses or regresses.
- **Analytics / History:** completed videos use labeled cards on narrow screens and a table on desktop. Watch streams the **Encoded (output)** file linked from Telegram by default. Select **Original (before encode)** when the History record contains a Telegram source reference; if the original message no longer exists, playback reports it as unavailable. Selecting a different file starts it independently. **Retry encoded** or **Retry original** preserve the last position within that file where possible. **Try compatible copy** selects an existing AVC/MP4 Telegram alternate for the selected file, if available; nothing is transcoded. **Download encoded** / **Download original** retrieve the exact selected file. If a thumbnail cannot load, **Retry preview** requests it again without reloading the page. Background History thumbnails load only near the viewport with one request at a time, and pause while Watch is open.
  - **Preset efficiency:** percentages show the number of recorded or measured samples out of completed jobs. Storage totals and trends count only jobs with both positive recorded file sizes; missing sizes display as unknown rather than zero-byte outputs. Speed shows valid encoding-time samples out of completed jobs; remuxes and missing timings do not count, and no measured speed displays as unknown. The 7-day and 30-day trends use rolling windows ending now, including the exact cutoff and valid older ISO timestamps. Telegram `/stats` and the compression chart use the same measured-volume distinction.
  - **Watch status:** Loading reads video information; Ready means you can play or seek; Seeking / Buffering / Waiting for data report the browser’s actual state. If playback fails, Retry stays available. A temporarily busy availability check does not establish why the original playback request failed. Closing Watch releases abandoned media requests; it does not cancel an encode or modify History. Reopening a previously watched file can offer **Resume @** its last observed position. This is an optional seek within the current dashboard page, not an automatic start; Original and Encoded positions are kept separately and are not saved across a page reload.
  - **Media OS reports:** optional **Timeline**, **Wrapped** and **Storyboard** switches are in Settings → Media OS. Timeline for a History row shows the recorded preset/CRF and confirmed delivery event for that result; **Show whole job** displays all retained job stages, which may include other outputs. The Timeline retains up to 120 jobs and 16 events per job, also subject to its 256 KiB serialized cap. Missing delivery records are labelled rather than attributed to another result. The whole-job Replay control prepares a specification, not an enqueue operation.
  - **Storyboard:** choose the Storyboard button on a History card to keep a preview visible or close it; desktop users can also hover for a temporary strip. A strip marked **No cached frame** is a placeholder, not a video frame. **Wrapped** shows a visual summary of available History records for the rolling Weekly (7 days) or Monthly (30 days) window.
- **Live:** preview the current encode with Auto: 3s, 5s, 10s or Off. A new automatic request waits for the previous frame request to finish. Off keeps the last frame; **Refresh Now** requests one new frame. A temporary retrieval problem can retain the last valid frame of the same encode, labelled with its status and age.
  - **Compare frames:** compare the current encode while both files are available. Use **Slider**, **Flip**, **Side by side** or **Stacked**; expand the comparison on larger screens. Differing preview aspect ratios default to Side by side rather than stretching the images. Preview dimensions describe the displayed frames, not necessarily the full video resolution.
  - During encoding, measured Original and Encoded frame times are shown to millisecond precision when available. The mapped-source difference describes the decoded source frame’s time relative to the encoded moment, not a quality score. Trims and frame cadence can produce different absolute file timestamps. If an encode changes while the pair is loading, the old result is discarded; **Refresh pair** requests a new snapshot. Comparison controls do not extract additional frames.
  - **Last saved comparison** can display the most recent retained report pair after temporary media files are removed; it is an in-memory preview, not a permanent archive. Opening that saved pair does not wait for a new live frame extraction. Saved pairs without measured timestamps do not display fabricated timing values.
- **Operations → Log health:** the retained tail contains up to 250 log rows. Use **All**, **Issues**, **Warnings**, **Errors** or **Info** to filter those rows, alongside the text search and auto-scroll control. Issues includes warnings and errors; the latest issue and most frequent log sources summarize only the retained tail, not the entire application history. Filtering does not modify logs.
- **Settings → Media Previews:** choose **Screenshots Source** and **Contact Sheet Source** independently for automatic previews. The default is the original video before encoding. Choose encoded output if you want the delivered video instead. When the original is unavailable, automatic previews use the output rather than downloading the original again.
- **Settings → General & Profiles:** optionally enable `nsfw_visual_mode` with the Content Classifier in Detect Only or Auto Tune. Positive classifications display an NSFW badge in dashboard views and Telegram encoding/upload progress. Positively classified encoded deliveries, automatic screenshot albums, and contact sheets also receive an NSFW caption label; the media itself is unchanged. While a video encodes, Overview and Live distinguish a metadata-only flag, a visual flag, sampled frames with no flag, a skipped scan, and an unavailable scan. Sample counts refer to actual frames scored. Use **Test Balanced** or **Test Thorough** with the queue idle or paused and no active job; these check the corresponding model using a synthetic image, without changing detection settings or processing a video. The visual check is off by default and may skip under memory pressure; neither an unflagged sample nor a skipped scan is a safety guarantee. See [visual privacy and sampling settings](commands.md#encoding-controls-and-maintenance).

## Live controls and smart intake

**Overview** shows the active job, progress, speed, bitrate and ETA. Pause and Resume control the running FFmpeg process. Cancel stops the current download or encode. Choose **Cancel & requeue** to move it to the end and keep its settings.

**Queue → Add Job → Preview exported list** locally previews a pasted list or `.txt` / `.m3u` export of direct video-file URLs you own or are permitted to download. It removes duplicate links, reports unsupported lines, supports selection and lets you copy the selected direct links. Editing pasted text retains choices only for identical URLs still present; opening a different file clears choices, and preparation is disabled while a replacement file is being read. Prepare one job fills the existing Add Job form for review; no remote profile discovery, probing, enqueueing or downloads occur during preview. Use the existing Enqueue URL action to confirm the individual job.

**Queue** accepts direct media URLs. Use **Probe First** to inspect the streams and suggested preset before enqueueing. The probe reads up to 8 MiB from each end of a range-capable file. Files with metadata outside the sampled ranges may need a local probe. You can set a rename, a ladder such as `720p,480p`, or a target such as `150MB`.

- Use `/l -yt [-q best|2160|1080|720] [--limit N] [--start N --end M] [--order newest|oldest|as-listed] [-y] URL` or the yt-dlp selector for a public video, playlist, or creator/profile page. Quality defaults to `ytdlp_default_quality` (`best`). Collections extract flat metadata first, deduplicate against Queue and History, and queue items lazily so each video downloads on demand. Separate video and audio streams are merged losslessly in the parent process under disk guards while the isolated worker remains subprocess-blocked and SSRF-guarded. Live streams, external downloaders, and JS runtimes remain disabled.
- Use `/qbulk sort episode` or **Sort Episodes** for natural episode order. This preserves priority lanes, protected jobs and the original torrent file indices.
- Use `/stats 7d`, `/stats 30d` or `/stats all` for a Telegram summary. **Analytics** ranks presets and codecs from retained history and failure records. Efficiency weights savings at 50%, SSIM at 30% and speed at 20%, then applies the success rate. Missing SSIM uses 0.90 for scoring. Recommendations use installed presets with at least two similar completed jobs, falling back to media profile rules.

**Operations** accepts trusted `.json` and `.json.gz` backups. Both the multipart request and expanded JSON are limited to 8 MiB. Select merge or replace, review the dry run and confirm to apply. Replace preserves active and in-flight jobs. Review any custom FFmpeg templates before importing.

### Offline NSFW evaluation

The dashboard runtime test checks model execution on a synthetic frame; it does not measure detection recall. For an independently labelled, authorized local validation set (with positive and negative examples), use the standalone aggregate-only benchmark. Do not run it alongside an active production encoder. It requires Linux or WSL, an existing Python environment with ONNX Runtime, FFmpeg, and the exact pinned model file, and does not download or transmit the source media.

Create a JSON manifest with local paths relative to the manifest, trusted labels (`sfw` or `nsfw`), and optionally unique ascending sample timestamps in seconds (up to 8 Balanced or 16 Thorough). Omit timestamps for local video metadata probing and the shared primary-video frame planner; explicitly set `[0]` for a still image. For example, a safe negative control:

```json
[
  {"path": "safe-control.mp4", "label": "sfw"},
  {"path": "safe-still.png", "label": "sfw", "timestamps": [0]}
]
```

```bash
python scripts/benchmark_nsfw.py --manifest labelled.json --mode thorough --model /path/to/swiftformer-s.onnx
```

Alternatively, if you already have independently labelled local folders, use their explicit paths instead of a manifest:

```bash
python scripts/benchmark_nsfw.py --sfw-dir /path/to/safe --nsfw-dir /path/to/labelled-positive --mode thorough --model /path/to/swiftformer-s.onnx
```

Only recognized media directly within the selected folders are included; hidden files, symlinks and nested directories are skipped. Still images use timestamp zero; videos use the shared automatic plan. Folder names are not inferred as labels, and no media are uploaded. One labelled folder is allowed for a control test, but only both classes can establish detection and false-positive behavior.

The report contains per-entry scores (in returned order; a partial scan may omit sample positions), counts of correctly and incorrectly flagged items, uncompleted observations, coverage, precision and F1 among scored items, and accuracy, recall and specificity both among scored items and across all labelled items. The all-labelled recall/specificity also include Wilson 95% intervals when filesystem sources are not repeated; these assume independent samples, and small test sets have wide uncertainty. Conflicting labels on the same file (including hardlinked aliases) are rejected, and repeated file identities are explicitly reported (with intervals suppressed). Different copies of the same footage are not deduplicated; the evaluator cannot establish statistical independence for those copies. It also reports per-entry decoded frame counts, inference errors and separate worker/decoder peak RSS in MiB where available, plus reported counts and maxima across the set. These are per-process peaks, not their sum or overall Railway/cgroup memory; missing observations remain unknown. Controlled failure reasons identify setup/decoder or worker problems without printing source paths or images. Uncompleted scans are not counted as safe. An all-negative set cannot measure positive recall. This uses the shared video sampling and decision rules (or an explicit sample plan), not the bot's metadata classification, automatic memory retry or Railway behavior. Automatic 4K plans require the 768 MiB worker cap; if the requested cap is lower, the entry is reported unavailable instead of attempting to overuse memory. Use independent, representative labels when interpreting the results.

### Webhook delivery

Keep `bot_state.sqlite3` on persistent storage for named subscriptions. In **Operations**, choose JSON, Discord or Slack, select events, save and run a test. Use the dashboard for signing secrets. The list masks endpoint paths and secrets. Changing the URL clears the previous signing secret unless you provide a new one.

The owner can also use `/webhook save NAME FORMAT URL [events,csv]`, `/webhook list`, or `/webhook test NAME`. Use `enable`, `disable` or `delete` in place of `test` to manage a subscription. Treat webhook URLs as credentials. Avoid posting them in group chats.

Events include `encode_completed`, `encode_failed`, `quarantined`, `queue_drained` and `disk_guard`. JSON receivers can verify `X-Enc-Signature` against `sha256=` followed by the lowercase hexadecimal HMAC-SHA256 of the exact request bytes with the UTF-8 secret. Delivery is best effort with four workers, 128 pending deliveries, a ten-second timeout and up to two retries. Pending notifications can be lost on restart or when the queue fills.

## Persistence and upgrades

- Use [`/qexport` and `/qimport`](configuration.md#maintenance-and-backups) for portable queue and configuration snapshots. They are not replacements for media files, credentials, or full database backups.
- For an upgrade, stop or [drain](commands.md#encoding-controls-and-maintenance) the worker first. For SQLite, keep the database and any matching WAL/SHM files together. Do not discard a live WAL.
- Start with one storage backend and verify the queue source before migrating. When moving from legacy snapshots, follow the [recovery procedure](configuration.md#recovery) and import only trusted files.

## Media previews on memory-constrained hosts

The screenshot, thumbnail, HD cover, comparison frame and re-encoded highlight helpers apply their cgroup-aware FFmpeg thread budgets to decoding, filtering and output encoding. When an encode is active, they request one thread per applicable stage; the screenshot gallery also limits parallel extractions to two. Without an active encode, the still-image and screenshot helpers request up to two threads per stage and the highlight helper requests up to four, according to the available CPU quota.

The CRF test uses the highlight thread budget for its input decoder and filters, but keeps the test encoder's existing settings so compression estimates stay comparable. Fast stream-copy clips do not require this decoding/filtering work. These auxiliary budgets reduce competition with the main encode without changing its configured CRF, codec or preset. They are FFmpeg option limits, not an exact total thread count or a guarantee against running out of memory. Check `/health` and your container's memory usage if large frames still cause memory pressure.

## Troubleshooting

| Symptom | What to check first |
| --- | --- |
| Bot does not answer | Check the bot token, numeric `OWNER`, Telegram access to the chat, and `LOCK_ON_STARTUP` or `/pause`. |
| Queue state disappears | Check the working directory, writable persistent storage for SQLite, or `DATABASE_URL` for MongoDB. |
| Encode fails or is slow | Check `/failed` and `/logs -err`. Verify FFmpeg is available, the chosen preset supports the source, and `/health` shows enough memory and disk space. |
| Telegram upload fails | Confirm the bot can send files in the destination. Oversized uploads can be split when enabled and when the source has useful split points. |
| TurboViPlay upload fails | Check `TURBO_API_KEY`, the optional folder ID, and the account’s upload limits. Review the destination error in the log. |
| Dashboard is unavailable | Check the port mapping, `WEB_DASHBOARD_ENABLED`, the container’s logs, and `/healthz`. Use `/web` to start a new login. |
| Torrent does not download | Check the chosen downloader’s service, connection settings, and the availability of peers. |

## Limitations

- TurboViPlay and Telegram have separate upload limits. A Telegram split can preserve the video bitstream only if the source has suitable keyframes. TurboViPlay receives the unsplit file when both targets are selected.
- Public video page intake uses a single combined stream when available. It does not use cookies, external downloaders, or separate audio/video stream merging.
- Custom or hardware FFmpeg presets depend on your installed FFmpeg build and hardware. Start with a software preset if hardware support is uncertain.
- The bot uses one [wzgram](https://github.com/rjriajul/wzgram) bot session for Telegram commands, callbacks, and transfers. Existing `tele.session` files do not start a separate client.

### Queue scheduling and reviewed actions
Choose FIFO, SJF or Smart Hybrid under Settings → Intel → Queue. FIFO retains
legacy preferences. SJF and Smart Hybrid respect priority and episode order.
Waiting six hours gives a hybrid job precedence over younger jobs in its lane.
Use `/qfilter host:example.org status:pending`, `/qbulk pause host:example.org`,
`/qbulk resume status:paused`, `/qbulk dedup preset:default`, or
`/failed retry transient` (owner). Pausing affects the selected pending jobs only.
Use `/qundo` within ten minutes for the last queue edit.
POST `/api/queue/bulk` with the current revision, action (top, pri, pause,
resume, dedup, retry_transient), optional filters (host, preset, priority, status,
q) or item ids. For pri include priority (high, normal, low). Review the count,
then submit the returned review value alone within ten minutes. A conflict
requires a fresh preview. Retry is restricted to admins and owners.

### Dashboard clients and limits

For a dashboard hosted at `https://dashboard.example.org`, send the following
headers on a JSON write. Use the real public scheme, hostname and port.

```http
Origin: https://dashboard.example.org
X-Enc-Dashboard: 1
Content-Type: application/json
```

Respect the `Retry-After` seconds on HTTP 429. Login and OTP buckets replenish
five requests per minute per client. Approval requests also have a 30-second
cooldown. Expensive writes such as probes and bulk edits share a 12-per-minute
budget per client and principal. Ops shows the latest 100 entries from the
500-entry in-memory mutation audit. Actor and target identifiers are opaque.
The audit, limiter and host cooldowns reset on process restart.

The dashboard uses `GET /api/queue?page=1&page_size=30`. Pages are capped at
250 jobs. Filters accept `host`, `preset`, `priority`, `status` and `q`.
The unpaged API remains available for older readers. Bulk actions can use up
to 5,000 filtered jobs. The dashboard also supports selecting up to 500
individual jobs across pages. Changing queue revision invalidates reviews.
Only admins and owners can reset a host via
`POST /api/ops/host_health/reset` with a JSON `host` field.
