//! Canonical operations shared by owner commands and inline actions.
use crate::{
    ops,
    queue_admin::{Command, QueueAdmin, display_id, logical_value},
    web::Shared,
};
use anyhow::{Context, Result, ensure};
use enc_state::{
    queue::scheduler::{Mode, Options, choose},
    storage::State,
};
use serde_json::{Value, json};

pub(crate) struct Actions<'a> {
    pub db: &'a mut State,
    pub web: &'a Shared,
    pub admin: &'a mut QueueAdmin,
    pub owner: i64,
}
fn settings_patch(key: &str, arg: &str, current: &Value) -> Result<Value> {
    let old = current["values"].get(key).context("unknown setting")?;
    let value = match arg {
        "toggle" if old.is_boolean() => json!(old != true),
        "cycle" => {
            let choices = current["choices"][key]
                .as_array()
                .filter(|a| !a.is_empty())
                .context("no choices")?;
            choices[(choices.iter().position(|v| v == old).unwrap_or(0) + 1) % choices.len()]
                .clone()
        }
        "enable" | "on" | "true" | "1" if old.is_boolean() => json!(true),
        "disable" | "off" | "false" | "0" if old.is_boolean() => json!(false),
        _ if old.is_string() => json!(arg),
        _ => serde_json::from_str(arg)?,
    };
    let patch = json!({(key):value});
    crate::catalog::Catalog::default()
        .update(&patch)
        .map_err(|_| anyhow::anyhow!("invalid setting"))?;
    Ok(patch)
}
fn safe_text(v: &Value) -> String {
    v.to_string().chars().take(3600).collect()
}
impl Actions<'_> {
    pub(crate) async fn api(&mut self, path: &str, body: Value) -> Result<Value> {
        self.admin
            .run(
                self.db,
                self.web,
                Command {
                    path: path.into(),
                    body,
                    owner: self.owner as u64,
                    role: "owner".into(),
                    actor: format!("telegram:{}", self.owner),
                },
            )
            .await
            .map_err(|s| anyhow::anyhow!("operation rejected ({})", s.as_u16()))
    }
    async fn setting(&mut self, key: &str, arg: &str) -> Result<String> {
        let current = self.web.lock().unwrap().catalog.settings();
        let value = if arg.is_empty() {
            current
        } else {
            let patch = settings_patch(key, arg, &current)?;
            self.api("/api/settings", patch).await?
        };
        let v = value["values"].get(key).context("unknown setting")?;
        Ok(format!("{key} = {v}"))
    }
    pub async fn run(&mut self, h: &str, args: &str, now: f64) -> Result<Option<String>> {
        let head = self.db.local.current().await?;
        let (first, rest) = args
            .split_once(char::is_whitespace)
            .map_or((args, ""), |(a, b)| (a, b.trim()));
        let reply = match h {
            "check" | "change" | "testcmd_cmd" | "reffmpeg" | "get_mux_args" | "set_mux_args"
            | "window_cmd" | "spoiler_cmd" | "capfmt_cmd" | "auto_rename" | "v_auto_rename"
            | "del_auto_rename" | "custom_rename" | "watermark_cmd" | "allowgroupenc"
            | "filter_" | "vfilter" | "rmfilter" => self.prefs(h, args).await?,
            "cleanname_cmd" if first == "test" => crate::bot_preferences::clean_name(rest),
            "cleanname_cmd" => self.prefs("flag", &format!("cleanname {args}")).await?,
            "discap" if matches!(first, "smart_remux" | "bloat_guard" | "hw_fallback") => {
                self.setting(
                    if first == "hw_fallback" {
                        "hw_sw_fallback"
                    } else {
                        first
                    },
                    rest,
                )
                .await?
            }
            "discap" => self.prefs(h, args).await?,
            "enleech" | "enleech2" => {
                let urls = args.split_whitespace().collect::<Vec<_>>();
                ensure!(!urls.is_empty() && urls.len() <= 100);
                let result = self
                    .api("/api/queue/enqueue_bulk", json!({"urls":urls}))
                    .await?;
                format!(
                    "Queued {}. Skipped {}.",
                    result["enqueued"], result["duplicates_skipped"]
                )
            }
            "en_list" => {
                let queue = ops::snapshot(self.db).await?;
                let lines = queue
                    .rows
                    .iter()
                    .filter(|r| r.source_kind == "torrent")
                    .take(15)
                    .map(|r| format!("{} {}", r.position, r.name))
                    .collect::<Vec<_>>();
                if lines.is_empty() {
                    "No queued torrents.".into()
                } else {
                    lines.join("\n")
                }
            }
            "en_anime" | "en_airing" => anime(args, h == "en_airing").await?,
            "rss_handler" => self.rss(first, rest).await?,
            "autorule_cmd" if first == "propose" => {
                ensure!(rest.len() <= 4096);
                crate::workflow::validate(&serde_json::from_str(rest)?)?;
                self.admin.issue(
                    "rule",
                    rest,
                    head.generation,
                    &[("Apply", "ar_apply"), ("Cancel", "ar_cancel")],
                );
                "Apply validated workflow?".into()
            }
            "autorule_cmd" => {
                let result = match first {
                    "list" | "" => self.api("/api/workflows", json!({})).await?,
                    "save" | "add" => {
                        self.api("/api/workflows/save", serde_json::from_str(rest)?)
                            .await?
                    }
                    "del" | "delete" => {
                        self.api("/api/workflows/delete", json!({"id":rest}))
                            .await?
                    }
                    "test" => {
                        self.api("/api/workflows/dry_run", json!({"source":"queue"}))
                            .await?
                    }
                    _ => anyhow::bail!("unknown rule operation"),
                };
                safe_text(&result)
            }
            "edit_batch" => self.batch("open", args).await?,
            "enselect" => self.batch("select", args).await?,
            "del_thumb" => {
                crate::queue_admin::write_store(self.db, self.web, "thumb", &Value::Null)
                    .await
                    .map_err(|_| anyhow::anyhow!("storage failure"))?;
                "Thumbnail cleared.".into()
            }
            "clean" => {
                ensure!(args == "confirm", "confirm removal");
                let r = self
                    .api(
                        "/api/queue/clear_idle",
                        json!({"confirm":true,"revision":head.generation}),
                    )
                    .await?;
                format!("Removed {} pending jobs.", r["removed"])
            }
            "update2" => {
                let url = "https://api.github.com/repos/Ammmae0x/Enc-v2/commits/main";
                let response = crate::ingress::request(url, false, None).await?;
                let data = crate::ingress::bounded(response, 1 << 20, false).await?;
                let info: Value = serde_json::from_slice(&data)?;
                let sha = info["sha"]
                    .as_str()
                    .filter(|s| s.len() == 40 && s.bytes().all(|b| b.is_ascii_hexdigit()))
                    .context("invalid release")?;
                format!(
                    "Upstream {sha}. Running {}. Image replacement requires operator action.",
                    crate::VERSION
                )
            }
            "version2" => format!("Enc-v3 {}", crate::VERSION),
            "dashboard_cmd" | "web_cmd" => self.web.lock().unwrap().origin(),
            "getlogs" => self.web.lock().unwrap().log_summary(),
            "health_cmd" | "disk_cmd" => {
                let proc = std::fs::read_to_string("/proc/self/status")?;
                let rss = proc
                    .lines()
                    .find(|s| s.starts_with("VmRSS:"))
                    .unwrap_or_default();
                let mut fs = std::mem::MaybeUninit::<libc::statvfs>::uninit();
                // SAFETY: the constant string is NUL-terminated; only read on success.
                ensure!(unsafe { libc::statvfs(c".".as_ptr(), fs.as_mut_ptr()) } == 0);
                // SAFETY: statvfs succeeded.
                let fs = unsafe { fs.assume_init() };
                format!(
                    "{rss}. Disk free {} MiB. Queue generation {}.",
                    fs.f_bavail * fs.f_frsize / 1048576,
                    head.generation
                )
            }
            "quiet_cmd" => {
                self.setting("quiet_mode", if args.is_empty() { "toggle" } else { args })
                    .await?
            }
            "settings_cmd" if args.is_empty() => {
                let settings = self.web.lock().unwrap().catalog.settings();
                settings["values"]
                    .as_object()
                    .unwrap()
                    .keys()
                    .cloned()
                    .collect::<Vec<_>>()
                    .join(", ")
            }
            "settings_cmd" if first == "profile" => {
                self.api("/api/settings/profile", json!({"profile":rest}))
                    .await?;
                format!("Applied profile {rest}.")
            }
            "settings_cmd" => self.setting(first, rest).await?,
            "history_cmd" | "digest_cmd" => {
                let history = logical_value(self.db, &head, "history")
                    .await
                    .map_err(|_| anyhow::anyhow!("history unavailable"))?;
                let records = history["records"]
                    .as_array()
                    .map(Vec::as_slice)
                    .unwrap_or_default();
                let seconds = records
                    .iter()
                    .filter_map(|r| r["media_seconds"].as_f64())
                    .sum::<f64>();
                format!(
                    "{} history entries, {seconds:.0} media seconds.",
                    records.len()
                )
            }
            "wrapped_cmd" => safe_text(
                &self
                    .api(
                        "/api/wrapped",
                        json!({"period":if args.is_empty(){"weekly"}else{args},"hide":true}),
                    )
                    .await?,
            ),
            "webhook_cmd" => {
                let result = match first {
                    "" | "list" => self.api("/api/webhooks", json!({})).await?,
                    "test" | "delete" => {
                        self.api(&format!("/api/webhooks/{first}"), json!({"name":rest}))
                            .await?
                    }
                    "save" => {
                        self.api("/api/webhooks/save", serde_json::from_str(rest)?)
                            .await?
                    }
                    _ => anyhow::bail!("unknown webhook operation"),
                };
                safe_text(&result)
            }
            "probe_cmd" | "getminfo" => {
                let probe = crate::inspect_media::probe_request(&json!({"url":args})).await?;
                safe_text(&probe["inspection"])
            }
            "qplan_cmd" => {
                let mode = match args {
                    "fifo" | "" => Mode::Fifo,
                    "sjf" => Mode::Sjf,
                    "smart" | "smart_hybrid" => Mode::SmartHybrid,
                    _ => anyhow::bail!("unknown mode"),
                };
                let mut c = self.db.local.readers.acquire().await?;
                let pick = choose(
                    &mut c,
                    &head.epoch,
                    &head.control,
                    &Options {
                        mode,
                        ..Default::default()
                    },
                    now,
                )
                .await?;
                pick.and_then(|v| display_id(&v.key))
                    .map_or_else(|| "No eligible job.".into(), |id| format!("Next job {id}"))
            }
            "qfilter_cmd" => {
                ensure!(!args.is_empty() && args.len() <= 128);
                let query = args.to_lowercase();
                let q = ops::snapshot(self.db).await?;
                let rows = q
                    .rows
                    .iter()
                    .filter(|r| r.name.to_lowercase().contains(&query))
                    .take(12)
                    .map(|r| {
                        format!(
                            "{} {}",
                            r.position,
                            r.name.chars().take(200).collect::<String>()
                        )
                    })
                    .collect::<Vec<_>>();
                if rows.is_empty() {
                    "No matching jobs.".into()
                } else {
                    rows.join("\n")
                }
            }
            "promote_queue" => {
                let action =
                    ops::move_by_position(self.db, &format!("{} 1", args.parse::<usize>()?))
                        .await?;
                let revision = ops::mutate(self.db, self.web, action).await?;
                format!("Promoted at revision {revision}.")
            }
            "cancel_active_encode_cmd" => {
                let result = self
                    .api(
                        "/api/encode/cancel",
                        json!({"confirm":true,"requeue":args=="--requeue"}),
                    )
                    .await?;
                format!("Cancelled at revision {}.", result["revision"])
            }
            "preset_cmd" if args.is_empty() || args == "list" => {
                ops::snapshot(self.db).await?.presets.join(", ")
            }
            "preset_cmd"
                if matches!(first, "save" | "inspect" | "delete")
                    || first == "use" && !self.web.lock().unwrap().has_preset(rest) =>
            {
                self.personal_preset(first, rest).await?
            }
            "preset_cmd" if first == "use" => self.prefs("active_preset", rest).await?,
            "preset_cmd" | "trim_cmd" | "tracks_cmd" | "ladder_cmd" | "en_rename"
            | "hardsub_cmd" => {
                let q = ops::snapshot(self.db).await?;
                let row = q
                    .rows
                    .get(first.parse::<usize>()?.checked_sub(1).context("position")?)
                    .context("unknown job")?;
                let options = match h {
                    "preset_cmd" => {
                        ensure!(self.web.lock().unwrap().has_preset(rest));
                        json!({"preset":rest})
                    }
                    "ladder_cmd" => json!({"ladder":rest}),
                    "en_rename" => {
                        ensure!(!rest.is_empty());
                        json!({"rename":rest})
                    }
                    "hardsub_cmd" => json!({"subtitle_mode":"hardsub"}),
                    "trim_cmd" => {
                        let (a, b) = rest.split_once(' ').context("time range")?;
                        json!({"trim_from":a.parse::<u32>()?,"trim_to":b.parse::<u32>()?})
                    }
                    _ => {
                        let track = rest.parse::<u32>()?;
                        ensure!(track < 64);
                        json!({"audio_map":track})
                    }
                };
                let result = self
                    .api(
                        "/api/queue/configure",
                        json!({"id":row.id,"revision":q.revision,"options":options}),
                    )
                    .await?;
                format!("Saved at revision {}.", result["revision"])
            }
            "qbulk_cmd" => {
                let data = if first == "confirm" {
                    json!({"review":rest})
                } else {
                    json!({"revision":head.generation,"action":first,"filters":{"q":rest}})
                };
                let result = self.api("/api/queue/bulk", data).await?;
                if let Some(token) = result["review"].as_str() {
                    self.admin.panel = vec![
                        ("Apply".into(), format!("cfmy_{token}")),
                        ("Cancel".into(), format!("cfmn_{token}")),
                    ]
                }
                safe_text(&result)
            }
            "failed_cmd" => {
                for key in head.control.transient.keys().take(4) {
                    self.admin.retry_panel(head.generation, key.clone());
                }
                self.admin
                    .panel
                    .push(("Clear permanent".into(), "fail_clr_perm".into()));
                format!(
                    "{} transient failures. {}",
                    head.control.transient.len(),
                    safe_text(&self.api("/api/quarantine", json!({})).await?["items"])
                )
            }
            _ => return Ok(None),
        };
        Ok(Some(reply))
    }
}
pub(crate) fn button_action(data: &str) -> Option<(&'static str, String)> {
    let mut arg = "";
    let action = match data {
        "hlth_ref" => "health_cmd",
        "dsk_ref" => "disk_cmd",
        "status" | "status 🙆" | "more" | "back" => "status",
        "fail_list" | "fail_all" => "failed_cmd",
        "pre_ref" => "preset_cmd",
        "hst_rec" | "hst_main" | "hst_w_all" | "hst_chart_all" => "history_cmd",
        "stats0" | "stats1" | "stats2" => "health_cmd",
        _ if data.starts_with("pre_use_") => {
            return Some(("preset_cmd", format!("use {}", &data[8..])));
        }
        _ if data.starts_with("hst_w_") || data.starts_with("hst_chart_") => {
            return Some(("wrapped_cmd", data.rsplit('_').next()?.into()));
        }
        _ if data.starts_with("cfg_i_") || data.starts_with("cfg_tab_") => "settings_cmd",

        "qm_back" | "qm_open_1" => "listqueue",
        "ihelp" | "beck" | "icommands" => "help_",
        "cfg_tog_quiet_pipeline" => "quiet_cmd",
        "fail_ref" => "failed_cmd",
        _ if data.starts_with("icmd_") => "help_",
        _ if data.starts_with("cfg_profile_") => {
            return Some(("settings_cmd", format!("profile {}", &data[12..])));
        }
        _ if data.starts_with("cfg_tog_") => {
            let (short, _) = data[8..].rsplit_once('_')?;
            let key = match short {
                "remux" => "smart_remux",
                "hwfb" => "hw_sw_fallback",
                "sample" => "auto_sample",
                "sheet" => "auto_sheet",
                "bloat" => "bloat_guard",
                "autocrop" => "auto_crop",
                "sthumb" => "smart_auto_thumb_enabled",
                _ => return None,
            };
            return Some(("settings_cmd", format!("{key} toggle")));
        }
        _ if data.starts_with("cfg_cycle_") => {
            let (_, key) = data[10..].split_once('_')?;
            return Some(("settings_cmd", format!("{key} cycle")));
        }
        _ if data.starts_with("qpage_")
            || data.starts_with("qm_p_")
            || data.starts_with("qm_open_1_") =>
        {
            arg = data.rsplit('_').next()?;
            arg.parse::<u32>().ok()?;
            "listqueue"
        }
        _ => return None,
    };
    Some((action, arg.to_owned()))
}
async fn anime(raw: &str, airing: bool) -> Result<String> {
    let query = raw.trim();
    ensure!(!query.is_empty() && query.len() <= 160);
    let mut vars = json!({});
    if let Some(id) = query.strip_prefix("-m ") {
        vars["mal"] = json!(id.trim().parse::<u32>()?)
    } else {
        vars["title"] = json!(query)
    }
    let payload = json!({"query":"query($title:String,$mal:Int){ Media(search:$title,idMal:$mal,type:ANIME){title{romaji english} status episodes seasonYear nextAiringEpisode{episode airingAt}}}","variables":vars});
    let url = crate::ingress::parse("https://graphql.anilist.co/")?;
    let resp = crate::delivery::turbo::pinned(&url)
        .await?
        .post(url)
        .timeout(std::time::Duration::from_secs(12))
        .header("Content-Type", "application/json")
        .body(payload.to_string())
        .send()
        .await
        .map_err(|_| anyhow::anyhow!("catalog unavailable"))?;
    ensure!(resp.status().is_success());
    let body = crate::ingress::bounded(resp, 65536, false).await?;
    let doc: Value = serde_json::from_slice(&body)?;
    let item = &doc["data"]["Media"];
    let title = item["title"]["romaji"].as_str().context("no results")?;
    Ok(if airing {
        format!(
            "{title} · {} · next {}",
            item["status"], item["nextAiringEpisode"]
        )
    } else {
        format!(
            "{title} · {} · {} episodes · {}",
            item["seasonYear"], item["episodes"], item["status"]
        )
    })
}
impl Actions<'_> {
    async fn rss(&mut self, op: &str, rest: &str) -> Result<String> {
        let h = self.db.local.current().await?;
        let mut feeds = logical_value(self.db, &h, "rss")
            .await
            .map_err(|_| anyhow::anyhow!("storage unavailable"))?
            .as_object()
            .cloned()
            .unwrap_or_default();
        if matches!(op, "list" | "") {
            return Ok(format!(
                "{} feeds: {}",
                feeds.len(),
                feeds.keys().cloned().collect::<Vec<_>>().join(", ")
            ));
        }
        if op == "check" {
            let mut added = 0;
            for (_, feed) in feeds
                .iter()
                .filter(|(k, f)| (rest.is_empty() || k.as_str() == rest) && f["paused"] != true)
                .take(8)
            {
                let links = ops::poll(feed["link"].as_str().context("missing feed URL")?).await?;
                if !links.is_empty() {
                    let r = self
                        .api(
                            "/api/queue/enqueue_bulk",
                            json!({"urls":links.into_iter().take(25).collect::<Vec<_>>()}),
                        )
                        .await?;
                    added += r["enqueued"].as_u64().context("admission failed")?;
                }
            }
            return Ok(format!("Queued {added} feed entries."));
        }
        let (name, url) = rest.split_once(' ').unwrap_or((rest, ""));
        ensure!(
            !name.is_empty()
                && name.len() <= 48
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
        );
        match op {
            "add" | "subscribe" => {
                let u = crate::ingress::parse(url)?;
                crate::ingress::resolve(&u).await?;
                ensure!(feeds.len() < 64);
                feeds.insert(name.into(), json!({"link":u.as_str(),"paused":false}));
            }
            "pause" | "resume" => {
                let entry = feeds.get_mut(name).context("unknown feed")?;
                ensure!(entry.is_object());
                entry["paused"] = json!(op == "pause")
            }
            "delete" | "remove" | "unsubscribe" => ensure!(feeds.remove(name).is_some()),
            _ => anyhow::bail!("unknown feed action"),
        }
        crate::queue_admin::write_store(self.db, self.web, "rss", &Value::Object(feeds))
            .await
            .map_err(|_| anyhow::anyhow!("save failed"))?;
        Ok(format!("Saved feed changes for {name}."))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn settings_contract() {
        let s = crate::catalog::Catalog::default().settings();
        assert!(settings_patch("unknown", "1", &s).is_err());
        assert_eq!(
            settings_patch("quiet_mode", "on", &s).unwrap()["quiet_mode"],
            true
        );
        assert!(settings_patch("queue_scheduler", "random", &s).is_err());
        assert!(settings_patch("queue_scheduler", "cycle", &s).is_ok());
    }
    #[test]
    fn callbacks_are_scoped() {
        assert_eq!(button_action("qpage_3").unwrap().1, "3");
        assert!(button_action("qm_p_-1").is_none());
        assert_eq!(
            button_action("cfg_tog_autocrop_perf").unwrap().1,
            "auto_crop toggle"
        );
        assert!(button_action("cfg_tog_secret_x").is_none());
    }
}
