# Command reference

[← Back to Enc-v2](../README.md) · [Configuration](configuration.md) · [Deployment and operations](operations.md)

The bot registers its Telegram command menu on startup. Use a command’s help or usage reply for its supported flags. When `CMD_SUFFIX` is configured, append the suffix to every command name. Commands marked **`@pyro`** are registered on the Pyrogram/wzgram client handler.

## Queue & Encode

Successful URL-sourced encodes include a clickable **Source Link** in the completion card when the original selected public media URL can be shown safely. [How source links work](source-links.md).

| Command | Aliases & Prefixes | Description |
|---------|--------------------|-------------|
| `/add` | `/releech` | Re-add replied media or replied leech command to queue (supports `-pre`, `-target`, `-pri`, `-tonemap`, `-autocrop`, `-norm`, `-hardsub`, `-spoiler`, `-wm`) |
| `/leech` | `/l` | Queue direct HTTP link or torrent link via Aria2 |
| `/qbleech` | `/ql` | Queue magnet/torrent via qBittorrent |
| `/select` | `/s` | Select files in an active batch preview |
| `/list` | `!list` | List all files and indices inside a magnet/torrent |
| `/queue` | `!queue` | List queue (with Queue ETA, Finish Clock & `[🛠 Manage Queue]` inline manager) or edit (`-e`), promote (`-f`), parse (`-p`), dry-run (`-dry`) |
| `/top` | `!top` | Promote pending queue index `N` to run next (pos 1) |
| `/sortq` | `!sortq` | Sort pending queue items (`size\|dur\|name\|series [asc\|desc]`), preserving active slot 0 |
| `/move` | `!move` | Move pending item from slot `a` to slot `b` (`/move 3 1`) |
| `/qplan [limit or all] [detail]` | — | Estimate queue completion, input/output GB and savings. Defaults to 50 jobs. Add `detail` for the five longest estimates. |
| `/qfilter` | `!qfilter` | Filter large queues by filename/regex/preset/size/target/priority/range with 1-tap bulk actions |
| `/qbulk` | `!qbulk` | Atomic bulk queue mutation (`top\|bottom\|del\|preset\|target\|pri <expr>`) with 10m `/qundo` |
| `/qundo` | `!qundo` | Revert last `/qbulk` or `/qfilter` bulk change within 10 minutes |
| `/qexport` | `!qexport` | Export versioned UTF-8 JSON backup (`queue`, `queue_meta`, `failed_jobs`, `presets`, `autorules`, `settings`) as Telegram document |
| `/qimport` | `!qimport` | Restore replied `/qexport` JSON or gzip JSON backup (`merge` default or `replace`, deduplicating by `queue_id` & `file_unique_id`) |
| `/batch` | `/gb` | View or trigger live preview for queued batches |
| `/pause` | `/lock` | Pause/unpause bot encoding globally (`0` = indefinite, `off` = resume) |
| `/pauseafter [on\|off\|status]` | — | Arm/cancel or inspect the pause after the current job; without an argument, toggle the armed state |
| `/cancel` | `/skip` | Cancel active Stage 2 FFmpeg encode or download without interrupting an active Stage 3 upload |
| `/failed` | — | Inspect failed encode jobs (`retry [transient]` / `clear [permanent]` subcommands & inline buttons) |
| `/clear` | — | Remove specific queue index, range (`1-3`), or `all` (auto-saves pre-clear local JSON backup; 60s confirm unless `-y` / `--force`) |
| `/clean` | `/cancelall` | Cancel active encodes and clean temp/aria2/qbit files (60s confirm unless `-y` / `--force`) |

*(Auto video/document ingestion in PM or enabled groups is also handled automatically `@pyro`.)*

## Media Utilities & File Operations

| Command | Aliases & Prefixes | Description |
|---------|--------------------|-------------|
| `/sample` | `/highlights`, `/hl` | Generate highlight montage (`-t 60 -n 6 -trim 5 -q 26 -res 720`, `-preset superfast`, `-fps 24`, `-fast`, `-mute`, `-sync`, `-stamp`/`-nostamp`, `-auto on\|off\|status\|min <sec>`) |
| `/probe` | — | Inspect the source streams, HDR, chapters and a suggested preset |
| `/sheet` | — | Generate `R×C` tiled contact sheet (`4x4` default, `-doc` PNG, `-auto on\|off\|status`) |
| `/crftest` | — | Benchmark CRF values on multi-point slices with projected size and measured sample encode speed. Legacy defaults `24,27,30`; active software SVT-AV1 uses current CRF ±2 (e.g. `36,38,40` for CRF 38), supports explicit `0–63`, and applies results only to the unchanged tested recipe. `-pre` AV1 trial overrides are report-only. Use `/crftest -profile av1_railway720_fast` (or `av1_railway720`, `av1_railway720_hq`, `av1_railway720_uhd8` or `av1_railway720_hq_lowmem`) to preview an unchanged stock AV1 profile without activating it. Size estimates are not quality measurements; AV1 sample speed may reflect tighter memory and thread limits than a full job. Reply to a local video with `/crftest adaptive` for an experimental comparison against a fixed x265 CRF26 reference using bounded 4-second AV1/HEVC samples, shallow timing/size checks and a shared-source PSNR rejection scout. Report only, no Apply or encoder change; a non-rejection is not a full quality pass. Use `/crftest adaptive --full` for optional all-frame VMAF, SSIM and Y/Cb/Cr PSNR on the same bounded samples; even a sample pass is not a full-video guarantee. Explicit `--reference 28` selects the measured x265 CRF28/LA12/filter threads 1 reference for exact native zero-origin HEVC8 480p24 or 720p30; it keeps lossless staging and never modifies the live preset. Example: `/crftest adaptive --full --reference 28`. For other sources, omit --reference or use 26; unsupported explicit 28 requests are declined. Use `/crftest adaptive --quality-first` (optionally `--reference 28`) to always evaluate full bounded quality and size even if AV1 is slower or probe cost exceeds projected savings; speed remains reported. Inspect measured sample byte totals, mean and worst local metric deltas and negative one-second window counts; none can waive the strict gate. Most preview metrics compare the same filtered input. The exact native480 quality-first P5 route additionally requires all five full fidelity metrics against the unfiltered lossless stage after scale-only conversion; failed, missing, or expired evidence is not a pass. Quality-first reports identify up to three worst weak decoded frames and negative local metric block indices (zero-based within the sample); the full paired rejection counts are unchanged. For exact native HEVC8 480p24 zero-origin inputs ≥60s with verified raw progressive square-pixel SDR metadata, quality-first proposes measured SVT P5 CRF32.5 Tune1 QPC3. Only a first-window size miss can retry the separately measured higher CRF (34 against Q26; 36.5 against Q28), with the same reference and stage and every quality gate mandatory; later misses stop. Other recipes remain unchanged. This is a distinct report-only result, never activation, with the same deadlines, memory, alignment, and fidelity gates. Explicit experimental alternative: reply to an exact native progressive 720p60 H.264 8-bit limited BT.709 video with `/crftest adaptive --quality-first --reference 26 --grain-trial` to test SVT P4 CRF39 Tune0 QPC3 with grain strength 4 and denoise off. Existing 120s per-candidate and 540s overall bounds and all fidelity/size gates remain mandatory; the previous default recipe is unchanged. No Apply or preset activation. |
| `/crftest retention --offset 16` | — | Explicit report-only 4-second original-display comparison on qualified 1080p30 H.264 8-bit sources (reply to a video or provide a local path). Fixed x265 Q28/LA12 720p vs measured AV1 P4 Q43.75 900p. Requires fresh 768 MiB optional-probe headroom before acquiring media, exact pixels/PTS, dual-model local fidelity, banding and byte gates. A sample pass never activates AV1. [Report example and limits](research/av1-retention-command.md). |
| `/crftest retention --offset 16 --container mp4` | — | Explicit exact rational-clock MP4-to-MP4 retention report for qualified native H.264 8-bit 1080p30. Requires exact pixel/clock proof, both file and video packet size gates and the same strict local quality/banding gates; production settings unchanged. [Measured MP4 compatibility](research/av1-retention-native-mp4-clock.md). |
| `/crftest retention --offset 16 --container mp4 --fps 25 --reference q26-la14 --candidate q40` | — | Native 1080p25 H.264 8-bit explicit MP4 report with both file and packet size gates. Same native pixel/clock, color, weak-frame and local banding requirements. [Measured 25fps compatibility and mixed quality results](research/av1-retention-native-mp4-h264-25fps.md). |
| `/crftest retention --offset 16 --container mp4 --fps 25 --reference q26-la14 --candidate q38.5` | — | Explicit native H.264 8-bit 1080p25 MP4 quality-margin report. Only Q26/LA14 reference is allowed; no changes to preset or automatic codec choice. [Measured two-window Q38.5 result](research/av1-retention-native-mp4-h264-25fps-q385.md). |
| `/crftest retention --offset 16 --container mp4 --fps 24 --source-profile hevc10` | — | Explicit native 1080p24 HEVC 10-bit MP4 exact-clock report, both MP4 file and selected video-packet size gates; same strict fidelity/banding and unchanged limits. [Measured HEVC10/24fps compatibility](research/av1-retention-native-mp4-hevc10-24fps.md). |
| `/norm` | — | Fast video-copy + EBU R128 2-pass linear audio loudness normalization (`-i -16 -tp -1.5 -lra 11 -c aac\|opus\|flac -stereo`) |
| `/hardsub` | — | Burn embedded (`[idx\|lang]`) or staged external `.srt`/`.ass` subtitles into video (with MKV font attachment extraction & Arabic/Unicode font support) |
| `/compare` | — | Sample 3×4s clips (20%/50%/80%) for SSIM/PSNR/auto-libvmaf + lossless Pillow 2×2 zoomed 1:1 pixel-crop PNG (`Source` vs `Encoded`, auto-compares cached/recorded source or 2-step reply) |
| `/trim` | — | Cut time range (`/trim 01:24 03:50 [-enc]`) or chapter (`/trim -ch N`, `-chapters`) |
| `/split` | — | Split video by minutes (`-m 10`) or chapters (`-ch`) and upload sequentially |
| `/tracks` | — | Interactive stream inspector (`ffprobe`), track toggle buttons, instant remux, per-job `-map` override & `/tracks rule` auto-selector |
| `/diff` | — | Show Before → After technical diff card for latest (or Nth recent) completed encode |
| `/abtest A B [C] [D] [#slot] [--dur 30] [--at 35]` | — | Compare 2–4 presets on a replied video. Use `current` for the active template. Owners can specify a zero-based queue slot. |
| `/history` | `/estats` | Search with `/history search words`, view the completed encode ledger, `/history stats [7d\|30d\|all]` analytics, `/history chart` Pillow graph, or `clear` |
| `/download` | `/dl`, `!download`, `!dl` | Download replied file or link to workspace |
| `/upload` | `/ul`, `!upload`, `!ul` | Upload local file/folder or remote link to Telegram |
| `/rename` | `/rn`, `!rename`, `!rn` | Download, parse/rename filename & caption, and re-upload |
| `/mux` | `!mux` | Remux or transcode replied video with custom FFmpeg args |
| `/mediainfo` | `/m` | Generate full Telegraph MediaInfo report for replied file/link |
| `/forward` | `/fforward` (`@pyro`) | Forward replied message to `FCHANNEL` |

## Encoding controls and maintenance

Owners can inspect `/settings intel` and change a value with `/settings set KEY VALUE`. The same keys participate in settings export, import and restart restoration. Start with one feature at a time. All optional processing and reordering is off initially.

Open **Quick Profiles** in `/settings` or use `/settings profile railway_balanced`. Profiles replace scalar intel settings and preserve custom categories. `safe_default` restores defaults, `railway_balanced` enables metadata-only detection and lightweight video and queue policies, `max_quality` enables quality retries and automatic tuning, and `fast_throughput` favors remuxing and quick jobs. Use `/settings reset KEY` for a single value or `/settings reset intel` for all scalar intel settings.

- **Categories.** Inspect `/autorule category list`. Add a literal keyword with `/autorule category add tutorials "python course"` and bind options with `/autorule category bind tutorials preset=fast720 aq_mode=2 deblock=-1,-1 crf_delta=-1 auto_spoiler=false`. Use `preset=reset` to unbind. Remove a term with `/autorule category remove tutorials "python course"` or omit the term to remove the category override. Preview routing with `/autorule preview category=anime,gaming -> preset=anime10`. Explicit job flags take priority over rules and category bindings. Turning classification off still allows metadata matches for configured rules and spoilers.
- **Sampling.** Choose `quality`, `balanced` or `compact` for `sample_crf_profile`. Optional probes require `sampling_min_free_ram_mb` (128) free. The duration tolerance for the sanity gate defaults to 2.5%.
- **Visual privacy.** `visual_diff_delivery` accepts `dm_only`, `log_only` or `both`. Choose `nsfw_only`, `always` or `off` for `visual_diff_spoiler`. NSFW classification matches local filename labels, descriptive container/track metadata, chapter labels, and explicit adult-rating flags; ordinary age or episode numbers alone are not enough. Metadata alone does not inspect pixels for nudity. Enable `nsfw_visual_mode` (Web Settings → General & Profiles; requires content classifier detect_only/auto_tune) for local SwiftFormer inference: `balanced` uses [XS](https://huggingface.co/OwenElliott/image-safety-classifier-xs) and samples up to 8 frames; `thorough` uses [S](https://huggingface.co/OwenElliott/image-safety-classifier-s) and samples up to 16. A bounded second pass can seek up to 4/8 nearby alternatives for black, unreadable, or exactly repeated frames without increasing the model frame count or scanning the whole video. Positive classifications show an NSFW badge in Web Overview, Live, Queue and History and in Telegram encoding and upload progress. Positively classified encoded deliveries, automatic screenshot albums, and contact sheets also receive an NSFW caption label; the media itself is unchanged. Overview and Live also show the active job’s visual scan outcome and actual sample count, including a metadata-only flag, a skipped scan, or a model/runtime failure. Default off. Only the selected pinned, MIT-licensed model is downloaded once, verified by SHA-256, and cached locally; frames never leave the container. Linux-only CPU subprocess, 17-second worker timeout, 384 MiB virtual memory cap (768 MiB for larger video decode), at least 128 MiB additional free container RAM, and one concurrent scan. A confirmed allocation failure may retry at 512 MiB within the existing time budget only when verified finite cgroup headroom permits it. On Railway, an unlimited or absent container limit is not accepted as a verified memory allowance. Waits for a busy local media sampler for up to one second, then rechecks available memory before starting. Skips on insufficient memory, invalid/missing model or timeout; optional `ENC_NSFW_MODEL_PATH` / `ENC_NSFW_THOROUGH_MODEL_PATH` can pre-provision the corresponding exact verified ONNX file. Scores are estimates and sampling can miss short scenes; neither a no-flag result nor a skipped or unavailable scan establishes that a video is safe. Use `always` for reliable masking on supported clients. Choose 2–4 rows with `visual_diff_frames` and enable `visual_diff_hd` for 480px panels.
- **Search.** Combine words and filters, for example `/history search episode cat:anime preset:anime10 min_saved:20 max_ssim:0.95 remux:no page:2`. Use `/failed quarantine` to review failure counts and replay or drop jobs. Clearing all held entries requires confirmation.
- **Video.** Enable `smart_fps_cap` to cap rates above `smart_fps_max` (60). Independent switches include `auto_rotation_fix`, `preserve_color_tags`, `stream_faststart_gop`, `auto_deinterlace` and `auto_edge_trim`. Trimming requires coincident black video and silence, a single audio track and at least 60 seconds of material. The default total trim limit is 15% (`edge_trim_max_pct`).
- **Compression.** `smart_low_bitrate_bypass` can copy compatible 4:2:0 video with AAC audio. The defaults for 480p, 720p, 1080p and 4K are 400, 700, 1200 and 4000 kbps. Set `low_bitrate_codecs` to `modern_only` for HEVC/AV1/VP9, `h264_plus` to include H.264, or `any` to also include compatible MPEG-4 Part 2 streams. `sample_crf_tuner` uses three short encodes for eligible CRF jobs. `content_classifier_mode` accepts `off`, `detect_only` or `auto_tune`. Categories are local estimates. Auto-tune preserves explicit x265 parameters.
- **Tracks.** Try `/settings set audio_lang_filter eng,ara,jpn`. If no language matches, the default or first audio stream survives. Use `off` to clear a filter. Enable `subtitle_hygiene` for container-aware text conversion and MP4 bitmap exclusion. `subtitle_lang_filter` optionally limits languages. Explicit custom mappings and complex filter graphs can prevent automatic changes.
- **Verification.** `post_encode_sanity_gate` starts on. It checks frames, duration and required audio. `auto_quality_check` measures sampled SSIM and PSNR. Below `quality_ssim_threshold` (0.93), `auto_quality_retry` permits one lower CRF, CQ or QP candidate by default. Set `quality_max_retries` to 2 for a second attempt. Each step lowers the value by `quality_retry_crf_step` (2) down to `quality_min_crf` (18). `auto_visual_diff` sends a comparison directly to the requester with owner fallback. `visual_diff_log_channel` additionally shares the image with the log channel. Leave this off for private media.
- **Queue.** `queue_dedup_enabled` adds title, duration and size matching to existing ID checks. Use Force Enqueue for an intentional duplicate. `series_grouping_enabled` orders numbered parts. `quick_wins_first` prefers jobs up to `quick_wins_max_mb` (150) with a configurable `quick_wins_fairness_streak` (3). `day_night_size_split` uses `day_night_heavy_mb` (1024) and the existing night window. Estimates in `/qplan` assume serial work and use historical rates when available.
- **Failures.** Permanent failures count across manual replays. The default `quarantine_max_failures` is 3. Owners can use `/failed quarantine [page]`, `/failed replay ID`, `/failed replay all`, `/failed quarantine clear ID` or `/failed quarantine clear all confirm`. Replay preserves the count until success. Keep the workspace on persistent storage or configure MongoDB for redeploys.
- **Pause after current.** Use `/pauseafter on` to finish active work without admitting the next job. `/pauseafter status` reports whether it is armed; `/pauseafter off` cancels the pending pause, but does not resume an already paused queue. Use `/pause off` to resume normally. This is distinct from a deployment drain.
- **Maintenance.** Use `/pause drain` and wait for the owner notification before deploying. `/pause cancel` or `/pause off` releases the drain without clearing unrelated pauses. `/abtest` needs an idle worker and downloads the source into a temporary directory. The serial comparisons share a five-minute budget including acquisition and measurements. The winner maximizes SSIM per MB. Owner-only activation buttons expire after ten minutes.

## Presets, Automation, Naming & Filters

| Command | Aliases | Description |
|---------|---------|-------------|
| `/settings` | — | Interactive tabbed live Control Panel (Pipeline, Media, Uploads, Guards, Perf — including `Pipeline Overlap`) persisted in `.settings.json` + `export`/`import` |
| `/preset` | — | Manage named FFmpeg presets (`stats`, `save [--check]`, `load`, `del`), inline switcher, `-pre <name>` & `-target tg2g\|500M` job flags |
| `/autorule` | — | Declarative auto-rule router (`list`, `add <matchers> -> <actions>`, `del <idx>`, `test` on replied video) persisted in `.autorules.json` + MongoDB |
| `/capfmt` | — | Safe non-eval caption template engine (`show`, `set <template>`, `reset`, `test`) supporting 27 metadata tokens, `{?token}...{/token}` conditionals & UTF-16 clamping |
| `/cleanname` | — | Toggle smart filename cleaner (`on\|off`) stripping website spam prefixes, redundant old codec tags, and excessive separators |
| `/testcmd` | — | Dry-run validate an FFmpeg template/preset against a 0.5s synthetic lavfi clip before saving |
| `/spoiler` | — | Toggle Spoiler Privacy Mode across videos, galleries, contact sheets (photo) & samples (`on\|off\|status`, or per-job `-spoiler`) |
| `/wm` | — | Configure optional text or PNG logo watermark overlay (`text\|set\|pos\|opacity\|on\|off\|clear`, or per-job `-wm`) |
| `/get` | — | Display active FFmpeg encoding preset (`-2`, `-3`, `-4` for multi-pass) with `copy_text` button |
| `/set` | — | Set custom FFmpeg encoding command (`-2`..`-4` for multi-pass; add `--check` to dry-run validate before saving) |
| `/reset` | — | Reset active FFmpeg command back to env default |
| `/mget` | — | View currently configured post-encode `mux_args` with `copy_text` button |
| `/mset` | — | Set custom post-encode muxing args, or `/mset reset` to reset/unset (no `/mreset` command exists) |
| `/setrename` | — | Configure, check (`-c`), delete (`-d`), or reset (`-r`) custom rename format |
| `/name` | — | Add anime name filter rule (`match\|replace\|cap\|banner`) |
| `/vname` | — | View configured anime name rules |
| `/delname` | — | Delete an anime name rule by rule string or index |
| `/filter` | — | Configure global filename remove string (`-rm`), file tag (`-tf`), caption tag (`-tc`) |
| `/vfilter` | — | View active global filter settings |
| `/delfilter` | — | Delete global filter configuration |
| `/parse` | — | Toggle `anilist`, `caption`, `smart_remux`, `hw_fallback`, or `bloat_guard` (`on`/`off`/status) |
| `/showthumb` | — | View saved custom/dynamic/temp thumbnails (send photo in PM or groupenc chat to save) |
| `/delthumb` | — | Delete the saved custom thumbnail and persist deletion across restarts |

## RSS, Anime & System Admin

| Command | Aliases | Description |
|---------|---------|-------------|
| `/rss` | — | Subscribe (`-s`), list (`-l`), edit (`-e`), fetch (`-g`), or delete (`-d`) RSS feeds |
| `/anime` | — | Search anime details via AniList (`-m` for MAL ID) |
| `/airing` | — | Fetch next episode airing schedule via AniList |
| `/start` | `/help` | Start bot overview and interactive help/commands panel |
| `/ping` | — | Measure bot response latency |
| `/status` | — | View CPU, RAM, disk, swap, network, uptime, git commit & Queue Total ETA |
| `/health` | — | Live container cgroup RAM/vCPU, AIMD, Upload Worker & queue health dashboard |
| `/disk` | — | Interactive workspace disk usage breakdown & safe temp / idle cleanup |
| `/quiet` | — | Toggle Quiet Mode & 60s pinned live dashboard (`on`/`off`/`status`/`dashboard on\|off`) |
| `/window` | — | Schedule daily Cairo-time active encode window (`HH:MM-HH:MM`, `off`, `status`) |
| `/digest` | — | Schedule daily Cairo-time 24h encode summary digest (`HH:MM`, `now`, `off`, `status`) |
| `/v` | — | Manage filename versioning tags (`v2`, `v3`, etc.) |
| `/groupenc` | — | Toggle encoding & thumbnail saving inside groups |
| `/permit` | — | Grant temporary bot access to user or chat |
| `/unpermit` | — | Revoke temporary access |
| `/logs` | — | Upload `Logs.txt` or filter live (`-t [N]`, `-e [N]`, `-g <pattern>`, `-s` summary) |
| `/restart` | — | Clean workers and restart bot process safely |
| `/update` | `[status\|prepare\|cancel]` (`@pyro`) | Railway: inspect deployed revision or drain safely for an operator-managed deployment; local: pull Git and restart (no arguments) |
| `/nuke` | — | Force-terminate bot, torrents, and temp directories (60s confirm unless `-y` / `--force`) |

## Telegram command menu

[Copy the auto-registered `@BotFather` menu](../README.md#botfather-command-menu) if you need to set it manually.
