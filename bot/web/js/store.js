const VIEWS = [
 { id: "overview", label: "Overview", sub: "Live container telemetry & pipeline control", p: 1 },
 { id: "live", label: "Live Preview", mb: "Live", sub: "Real-time encode frame preview & telemetry", p: 1 },
 { id: "queue", label: "Queue", sub: "Reorder, assign presets, or clear idle jobs", p: 1 },
 { id: "presets", label: "Presets", sub: "FFmpeg preset studio & performance benchmarks", p: 0 },
 { id: "autorules", label: "Autorules", sub: "Declarative matcher-to-action routing rules", p: 0 },
 { id: "rss", label: "RSS", sub: "Subscribe, filter, pause, or poll RSS feeds", p: 0 },
 { id: "history", label: "Analytics", sub: "Compression metrics, daily trends & encode history", p: 1 },
 { id: "quarantine", label: "Quarantine", sub: "Held failed jobs ready for replay or cleanup", p: 0 },
 { id: "ops", label: "Operations", sub: "Error ring logs, portable backups & safe cleanup", p: 0 },
 { id: "settings", label: "Settings", sub: "Profiles & categorized runtime configuration", p: 1 },
];
const GROUPS = [
 { id: "general", label: "General & Profiles", keys: ["smart_skip_efficient", "smart_skip_cross_codec", "smart_skip_h264_bppf", "smart_skip_hevc_bppf", "smart_skip_av1_bppf", "smart_skip_min_savings_pct", "auto_content_tune", "content_complexity_sample", "quiet_mode", "content_classifier_mode", "classifier_visual_probe", "nsfw_visual_mode", "anomaly_alerts_enabled", "smart_frame_avoid_black"] },
 { id: "telegram", label: "Telegram Video", keys: ["video_cover_mode", "video_cover_grid_layout", "video_cover_grid_timestamps", "video_cover_grid_header", "video_cover_companion_hd_photo", "spoiler_mode", "telegram_video_chapters", "telegram_expandable_details", "telegram_caption_above_media", "telegram_start_at_chapter"] },
 { id: "templates", label: "Filename & Caption", keys: ["filename_template", "caption_template"] },
 { id: "media_rules", label: "Media Rules", keys: ["preferred_audio_languages", "preferred_subtitle_languages", "preferred_keep_only", "preferred_default_subtitle", "size_guard_policy", "size_guard_min_savings_pct", "workflow_preset", "workflow_delivery_chat"] },
 { id: "video", label: "Video & Encoding", keys: ["hd_video_cover", "hd_photo_mode", "chapter_skip_frames", "anilist_video_cover", "quality_guard_enabled", "min_ssim_threshold", "visual_restore", "smart_audio_mode", "smart_remux", "smart_container_fastpath", "metadata_strip_spam_tags", "auto_generate_chapters_min_duration", "bloat_guard", "hw_sw_fallback", "auto_crop", "oom_codec_fallback", "smart_fps_cap", "smart_fps_max", "auto_rotation_fix", "preserve_color_tags", "stream_faststart_gop", "auto_deinterlace", "auto_edge_trim", "edge_trim_max_pct", "smart_low_bitrate_bypass", "low_bitrate_codecs", "low_bitrate_480p_kbps", "low_bitrate_720p_kbps", "low_bitrate_1080p_kbps", "low_bitrate_4k_kbps", "subtitle_hygiene", "audio_lang_filter", "subtitle_lang_filter", "sample_crf_tuner", "sample_crf_profile", "sample_crf_min_duration", "sample_crf_min_delta", "sample_crf_max_delta", "sampling_min_free_ram_mb", "auto_quality_check", "quality_ssim_threshold", "auto_quality_retry", "quality_retry_crf_step", "quality_min_crf", "quality_max_retries", "post_encode_sanity_gate", "sanity_duration_tol_pct"] },
 { id: "queue", label: "Queue & Automation", keys: ["queue_scheduler", "queue_dedup_enabled", "queue_dedup_scope", "queue_dedup_size_tol_pct", "queue_dedup_dur_tol_sec", "series_grouping_enabled", "quick_wins_first", "quick_wins_max_mb", "quick_wins_fairness_streak", "day_night_size_split", "day_night_heavy_mb", "quarantine_max_failures", "ytdlp_default_quality", "ytdlp_concurrent_fragments", "ytdlp_max_playlist_items"] },
 { id: "previews", label: "Media Previews", keys: ["screenshot_source", "auto_sheet", "contact_sheet_source", "auto_sample", "auto_preview_clip", "smart_auto_thumb_enabled"] },
 { id: "privacy", label: "Dashboard Privacy", keys: ["dashboard_hide_filenames", "dashboard_hide_nsfw_badges"] },
 { id: "notify", label: "Notifications & Diff", keys: ["batch_completion_digest", "auto_visual_diff", "visual_diff_delivery", "visual_diff_log_channel", "visual_diff_spoiler", "visual_diff_frames", "visual_diff_hd"] },
 { id: "media_studio", label: "Media Studio", keys: ["audio_stereo_downmix_mode", "audio_loudness_mode", "sub_delay_ms", "sub_burn_style", "auto_compare_sheet"] },
 { id: "media_os", label: "Media OS", keys: ["adaptive_per_title_mode", "adaptive_min_ssim_floor", "adaptive_probe_slices", "studio_hdr_tonemap_mode", "studio_denoise_preset", "studio_loudness_profile", "studio_auto_sub_mode", "studio_auto_chapters", "studio_dialogue_boost_downmix", "studio_track_hygiene", "workflow_engine_enabled", "job_timeline_enabled", "alerts_hub_enabled", "rbac_enabled", "telegram_webapp_enabled", "storyboard_enabled", "wrapped_report_enabled"] },
 { id: "maintenance", label: "Maintenance & Backups", keys: ["prefetch_max_ram_pct", "auto_backup_enabled", "auto_backup_interval_hours", "orphan_cleanup_interval_hours", "disk_min_free_mb"] },
];
const PREVIEW_SOURCE_SETTINGS = {
 screenshot_source: "Screenshots Source",
 contact_sheet_source: "Contact Sheet Source",
};
const PREVIEW_SOURCE_OPTIONS = {
 original: "Original video (before encoding)",
 encoded: "Encoded output (after encoding)",
};
const S = {
 view: "overview", seq: 0, timer: null, pollMs: 5000, liveIntervalMs: 5000, backoffMs: 5000, sseBackoffMs: 5000, refreshCtrl: null, ramRing: [],
 es: null, sseLive: false, sseOverviewAt: null, sseOverviewVersion: 0, overviewSampleStarted: null, sseLogsVersion: 0, opsPollCtrl: null, sseRetryTimer: null, sseErrs: 0, liveLogs: [], opsLevel: "ALL", opsAutoScroll: true, opsLogDraw: null,
 queueSnapshotToken: null, qPageSize: "auto", qPage: 1, qSearch: "", qStage: "all", qAddOpen: false, qAddBusy: false, qLayout: "auto", qDraft: { url: "", preset: "", rename: "", bulkMode: false, bulkText: "", bulkForce: false, bulkExpandCollections: false, bulkSummary: null }, qSortBy: "series", qSortOrder: "asc", qFilterDelOpen: false, qFilterDel: { host: "", contains: "", min_size_mb: "", max_size_mb: "", preview: null }, rssAddOpen: false, rssAddBusy: false, rssDraft: {}, rssRunning: false, preEdit: null, preForm: false, preBusy: false, opsSearch: "",
 hist: { page: 1, q: "", searchDraft: "", preset: "", codec: "", category: "", sort: "newest" },
 setCat: "general", setSearch: "", pending: {}, settingsBusy: false,
};
// Dashboard-only display preferences. Do not modify API requests, media,
// worker settings, detection results or Telegram captions.
const DASHBOARD_PRIVACY_SETTINGS = {
 dashboard_hide_filenames: ["Hide filenames", "Hide displayed media filenames and log/error details that could contain them. This browser only; downloads and exports are unchanged."],
 dashboard_hide_nsfw_badges: ["Hide NSFW badges", "Hide NSFW badges and scan results in this dashboard. Detection and Telegram labels stay unchanged."],
};
const DASHBOARD_PRIVACY = {dashboard_hide_filenames:false, dashboard_hide_nsfw_badges:false};
function readDashboardPrivacy() {
 for (const key of Object.keys(DASHBOARD_PRIVACY)) {
  try { DASHBOARD_PRIVACY[key] = localStorage.getItem("enc_" + key) === "1"; } catch (_) {}
 }
}
function setDashboardPrivacy(key, value) {
 if (!Object.prototype.hasOwnProperty.call(DASHBOARD_PRIVACY, key)) return;
 DASHBOARD_PRIVACY[key] = Boolean(value);
 if (DASHBOARD_PRIVACY.dashboard_hide_filenames || DASHBOARD_PRIVACY.dashboard_hide_nsfw_badges) {
  S.qHost = "";
  if (S.qFilterDel) { S.qFilterDel.host = ""; S.qFilterDel.preview = null; }
 }
 // A preserved Add Job draft may contain a result from before the toggle.
 S.qDraft?.probe?.controller?.abort();
 if (S.qDraft) S.qDraft.probe = null;
 try { localStorage.setItem("enc_" + key, value ? "1" : "0"); } catch (_) {}
}
function dashboardPrivacyText(value, hideNames, hideNsfw) {
 if (typeof value !== "string" || !value) return value;
 if (hideNames) return "Details hidden";
 return hideNsfw ? value.replace(/🔞\s*/g, "").replace(/nsfw/gi, "content") : value;
}
function dashboardPrivacyProjection(path, data, privacy = DASHBOARD_PRIVACY) {
 const hideNames = Boolean(privacy.dashboard_hide_filenames), hideNsfw = Boolean(privacy.dashboard_hide_nsfw_badges);
 if (!data || typeof data !== "object" || (!hideNames && !hideNsfw)) return data;
 const endpoint = path.split("?")[0];
 const hiddenHosts = health => {
  const {hosts, circuits, ...metrics} = health || {};
  return metrics;
 };
 const masked = value => (hideNames && typeof value === "string" && value ? "File name hidden" : value);
 const media = (item, queue = false) => {
  if (!item || typeof item !== "object") return item;
  const result = {...item};
  if (hideNames) {
   if (queue && item.name) result._search_name = item.name;
   if ("name" in item) result.name = masked(item.name);
   if ("display_name" in item) result.display_name = masked(item.display_name);
   if ("title" in item) result.title = masked(item.title);
  }
  // A specific site can disclose sensitive context even without a filename.
  // Retain the generic Website/Telegram distinction in privacy modes.
  if ("source_host" in item) result.source_host = null;
  if ("host" in item) result.host = null;
  if (hideNsfw) {
   if (item.category === "nsfw") {
    if (queue) result._search_category = item.category;
    result.category = null;
   }
   if ("nsfw_scan" in item) result.nsfw_scan = null;
  }
  return result;
 };
 if (endpoint === "/api/overview") {
  const stages = {};
  for (const [key, stage] of Object.entries(data.stages || {})) stages[key] = media(stage);
  const {hosts, circuits, ...visible} = data;
  return {...visible, active_job:media(data.active_job), stages,
   ...(hideNsfw && data.active_category === "nsfw" ? {active_category:null} : {}),
   ...(hideNsfw && data.preflight?.kind === "nsfw_visual"
    ? {preflight:{kind:"visual_scan",samples:data.preflight.samples}} : {})};
 }
 if (endpoint === "/api/queue" || endpoint === "/api/history") {
  const {hosts, ...visible} = data;
  return {...visible, items:(data.items || []).map(item => media(item, endpoint === "/api/queue"))};
 }
 if (endpoint === "/api/queue/inspect" || endpoint === "/api/queue/probe_url") {
  const result = media(data);
  if (data.inspection && hideNames) {
   const {chapters, subtitles} = data.inspection;
   result.inspection = {...data.inspection,
    ...(chapters && {chapters:{...chapters, op_ed_titles:(chapters.op_ed_titles || []).map(masked)}}),
    ...(Array.isArray(subtitles) && {subtitles:subtitles.map(row => media(row))})};
  }
  if (data.inspection && hideNsfw) {
   const cls = data.inspection.classification;
   const rec = data.inspection.recommendation;
   result.inspection = {...(result.inspection || data.inspection),
    ...(cls?.category === "nsfw" ? {classification:{...cls,category:null}} : {}),
    ...(rec && typeof rec === "object" ? {recommendation:{...rec,reason:dashboardPrivacyText(rec.reason,false,true),summary:dashboardPrivacyText(rec.summary,false,true)}} : {})};
  }
  return result;
 }
 if (endpoint === "/api/ops/host_health") return hiddenHosts(data);
 if (endpoint === "/api/ops") return {...data, host_health:hiddenHosts(data.host_health),
  recent_failures:(data.recent_failures || []).map(item => media(item))};
 if (endpoint === "/api/analytics" && Array.isArray(data.hosts)) {
  return {...data, hosts:[]};
 }
 if (endpoint === "/api/queue/enqueue") return media(data);
 if (endpoint === "/api/queue/bulk_remove" && hideNames && Array.isArray(data.sample_names)) {
  return {...data, sample_names:data.sample_names.map(n => masked(n))};
 }
 if (endpoint === "/api/queue/enqueue_bulk" && hideNames && Array.isArray(data.errors)) {
  return {...data, errors:data.errors.map(err => ({...err, url:err?.url ? "URL hidden" : err?.url}))};
 }
 if (endpoint === "/api/quarantine") return {...data, items:(data.items || []).map(item => ({
  ...media(item), error_message:dashboardPrivacyText(item.error_message, hideNames, hideNsfw)
 }))};
 if (endpoint === "/api/rss" && hideNames) return {...data, items:(data.items || []).map(item => ({...item,last_title:masked(item.last_title)}))};
 if (endpoint === "/api/settings/source-sessions" && hideNames) {
  const maskOrigin = o => (typeof o === "string" && o ? "Origin hidden" : o);
  const maskRow = row => (row && typeof row === "object"
   ? {...row,
      ...(row.name ? {name: masked(row.name)} : {}),
      ...(row.origin ? {origin: maskOrigin(row.origin)} : {}),
      ...(row.source_name ? {source_name: maskOrigin(row.source_name)} : {})}
   : row);
  return {
   ...data,
   allowlisted_origins: Array.isArray(data.allowlisted_origins) ? data.allowlisted_origins.map(maskOrigin) : data.allowlisted_origins,
   blocked_jobs: Array.isArray(data.blocked_jobs) ? data.blocked_jobs.map(maskRow) : data.blocked_jobs,
   origin_groups: Array.isArray(data.origin_groups) ? data.origin_groups.map(maskRow) : data.origin_groups,
   active_sessions: Array.isArray(data.active_sessions) ? data.active_sessions.map(maskRow) : data.active_sessions,
   recent_events: Array.isArray(data.recent_events) ? data.recent_events.map(maskRow) : data.recent_events,
   sessions: Array.isArray(data.sessions) ? data.sessions.map(maskRow) : data.sessions,
  };
 }
 return data;
}
const LIVE = {
 mounted: false,
 jobId: null,
 previewId: null,
 active: false,
 paused: false,
 hasSavedComparison: false,
 timer: null,
 ageTimer: null,
 ctrl: null,
 inFlight: false,
 requestManual: false,
 badge: null,
 gen: 0,
 pendingManual: false,
 objectUrl: null,
 lastFrameSec: null,
 lastUpdatedAt: null,
 errorState: null,
 hasFrame: false,
 els: null,
};

function initStorePrefs() {
 try {
  const qQuickFilter = localStorage.getItem("enc_queue_quick_filter");
  if (["queued", "waiting", "hdr", "large"].includes(qQuickFilter)) S.qStage = qQuickFilter;
  const qLayout = localStorage.getItem("enc_queue_layout");
  if (["auto", "cards", "table"].includes(qLayout)) S.qLayout = qLayout;
  const qPageSize = localStorage.getItem("enc_queue_page_size");
  if (["auto", "100", "250", "all"].includes(qPageSize)) S.qPageSize = qPageSize;
  const sp = localStorage.getItem("enc_poll_ms");
  if (["0", "3000", "5000", "15000"].includes(sp)) S.pollMs = Number(sp);
  const lp = localStorage.getItem("enc_live_interval_ms");
  if (["0", "3000", "5000", "10000"].includes(lp)) S.liveIntervalMs = Number(lp);
 } catch (_) {}
 readDashboardPrivacy();
}

function extractTelegramInitData() {
 const wa = typeof window !== "undefined" ? window.Telegram?.WebApp : null;
 if (wa && typeof wa.initData === "string" && wa.initData.length > 0) return wa.initData;
 try {
  const hash = typeof window !== "undefined" ? String(window.location?.hash || "") : "";
  if (hash.includes("tgWebAppData=")) {
   const params = new URLSearchParams(hash.replace(/^#/, ""));
   const raw = params.get("tgWebAppData") || "";
   if (raw) return raw;
  }
 } catch (_) {}
 return "";
}

const TELEGRAM_THEME_PROPERTIES = [
 "--bg", "--bg-elev", "--surface", "--surface-top", "--surface-2", "--surface-hover",
 "--ink", "--ink-2", "--muted", "--accent", "--accent-ink", "--accent-dim", "--border",
];

function clearTelegramTheme(root = document.documentElement) {
 for (const property of TELEGRAM_THEME_PROPERTIES) root.style?.removeProperty?.(property);
}

function syncTelegramTheme(applyScheme) {
 const wa = typeof window !== "undefined" ? window.Telegram?.WebApp : null;
 if (!wa) return false;
 try { wa.ready?.(); wa.expand?.(); } catch (_) {}
 const root = document.documentElement;
 const color = value => typeof value === "string" && /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(value) ? value : null;
 const blend = (first, second, weight) => first && second
  ? `color-mix(in srgb, ${first} ${weight}%, ${second})` : null;
 const apply = () => {
  const height = Number(wa.viewportStableHeight);
  if (Number.isFinite(height) && height > 0) root.style.setProperty("--tg-viewport-height", `${height}px`);
  if (root.dataset.telegramTheme === "manual") return;
  const tp = wa.themeParams || {};
  if (wa.colorScheme === "light" || wa.colorScheme === "dark") {
   root.dataset.theme = wa.colorScheme;
   applyScheme?.(wa.colorScheme);
  }
  clearTelegramTheme(root);
  const bg = color(tp.bg_color);
  const surface = color(tp.section_bg_color) || color(tp.secondary_bg_color) || bg;
  const secondary = color(tp.secondary_bg_color);
  const ink = color(tp.text_color), accent = color(tp.button_color);
  const map = {
   "--bg": bg, "--bg-elev": surface, "--surface": surface,
   "--surface-top": blend(ink, surface, 5), "--surface-2": secondary || blend(ink, surface, 7),
   "--surface-hover": blend(ink, surface, 12), "--border": blend(ink, surface, 22),
   "--ink": ink, "--ink-2": color(tp.subtitle_text_color) || blend(ink, surface, 85),
   "--muted": color(tp.hint_color), "--accent": accent, "--accent-ink": color(tp.button_text_color),
   "--accent-dim": blend(accent, "transparent", 14),
  };
  for (const [property, value] of Object.entries(map)) if (value) root.style.setProperty(property, value);
 };
 apply();
 try {
  wa.onEvent?.("themeChanged", apply);
  wa.onEvent?.("viewportChanged", apply);
 } catch (_) {}
 return true;
}

export { VIEWS, GROUPS, PREVIEW_SOURCE_SETTINGS, PREVIEW_SOURCE_OPTIONS, S, DASHBOARD_PRIVACY_SETTINGS, DASHBOARD_PRIVACY, readDashboardPrivacy, setDashboardPrivacy, dashboardPrivacyText, dashboardPrivacyProjection, LIVE, initStorePrefs, extractTelegramInitData, syncTelegramTheme, clearTelegramTheme };
