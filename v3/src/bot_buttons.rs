//! Mutations always resolve against a current stable identity or a reviewed generation.
use crate::{bot_actions::Actions, ops};
use anyhow::{Context, Result, ensure};
use enc_state::queue::mutations::Action;
use serde_json::{Value, json};
use std::time::Instant;

pub(crate) struct Pending {
    token: String,
    kind: &'static str,
    body: String,
    revision: i64,
    started: Instant,
}
impl crate::queue_admin::QueueAdmin {
    pub(crate) fn issue(
        &mut self,
        kind: &'static str,
        body: &str,
        revision: i64,
        actions: &[(&str, &str)],
    ) {
        let token = format!("{:032x}", rand::random::<u128>());
        self.panel = actions
            .iter()
            .map(|(s, p)| (s.to_string(), format!("{p}_{token}")))
            .collect();
        self.pending = Some(Pending {
            token,
            kind,
            body: body.into(),
            revision,
            started: Instant::now(),
        });
    }
}
pub(crate) struct Batch {
    key: String,
    revision: i64,
    started: Instant,
    page: usize,
    parse: bool,
    items: Vec<(u32, bool, String)>,
}
impl Batch {
    fn select(&mut self, args: &str) -> Result<()> {
        let mut wanted = std::collections::BTreeSet::new();
        for flag in args.split_whitespace().filter(|s| !s.is_empty()) {
            if flag == "all" {
                wanted.extend(self.items.iter().map(|i| i.0));
                continue;
            }
            let (a, b) = flag.split_once('-').unwrap_or((flag, flag));
            let (a, b) = (a.parse::<u32>()?, b.parse::<u32>()?);
            ensure!(a <= b && b - a < 4096);
            wanted.extend(a..=b);
        }
        ensure!(
            !wanted.is_empty()
                && wanted
                    .iter()
                    .all(|id| self.items.iter().any(|i| i.0 == *id))
        );
        for (id, yes, _) in &mut self.items {
            *yes = wanted.contains(id)
        }
        Ok(())
    }
    fn view(&self) -> String {
        self.items
            .iter()
            .skip(self.page * 8)
            .take(8)
            .map(|(id, on, name)| {
                let title = if self.parse {
                    crate::bot_preferences::clean_name(name)
                } else {
                    name.clone()
                };
                format!("{} {id} {title}", if *on { "✓" } else { "-" })
            })
            .collect::<Vec<_>>()
            .join("\n")
    }
}
impl Actions<'_> {
    pub async fn batch(&mut self, op: &str, args: &str) -> Result<String> {
        let head = self.db.local.current().await?;
        if op == "open" {
            let n = if args.is_empty() {
                0
            } else {
                args.parse::<u32>()?
            };
            let (key,raw):(String,String)=sqlx::query_as("SELECT b.key,b.value FROM records b JOIN records q ON q.key=b.key AND q.epoch=b.epoch AND q.store='queue' WHERE b.epoch=? AND b.store='batches' ORDER BY q.pos LIMIT 1 OFFSET ?").bind(&head.epoch).bind(i64::from(n)).fetch_one(&self.db.local.readers).await?;
            ensure!(!head.control.owns(&key) && raw.len() <= 2 << 20);
            let b: Value = serde_json::from_str(&raw)?;
            let torrent = enc_state::queue::scheduler::plain(&b[1][0]);
            let mut items = Vec::new();
            for pair in b[1][1][1].as_array().context("selection")? {
                if matches!(pair[1].as_u64(), Some(0 | 1)) {
                    let id = u32::try_from(pair[0].as_u64().context("index")?)?;
                    let name = torrent["file_list"][id as usize]
                        .as_str()
                        .unwrap_or("file")
                        .rsplit('/')
                        .next()
                        .unwrap_or("")
                        .chars()
                        .take(80)
                        .collect();
                    items.push((id, pair[1] == 1, name))
                }
            }
            ensure!((1..=4096).contains(&items.len()));
            self.admin.batch = Some(Batch {
                key,
                revision: head.generation,
                started: Instant::now(),
                page: 0,
                parse: false,
                items,
            });
        }
        let b = self.admin.batch.as_mut().context("no batch")?;
        ensure!(b.revision == head.generation && b.started.elapsed().as_secs() < 300);
        match op {
            "open" => (),
            "select" => b.select(args)?,
            "cancel" => {
                self.admin.batch = None;
                return Ok("Selection discarded.".into());
            }
            "parse" => b.parse = !b.parse,
            "prev" => b.page = b.page.saturating_sub(1),
            "next" => b.page = (b.page + 1).min((b.items.len() - 1) / 8),
            "done" => {
                let action = Action::BatchSelection {
                    key: b.key.clone(),
                    revision: b.revision,
                    selected: b.items.iter().filter(|i| i.1).map(|i| i.0).collect(),
                };
                let saved = ops::mutate(self.db, self.web, action).await?;
                self.admin.batch = None;
                return Ok(format!("Batch committed at {saved}."));
            }
            _ => anyhow::bail!("invalid batch command"),
        }
        Ok(b.view())
    }
    pub async fn button_effect(&mut self, data: &str) -> Result<Option<String>> {
        if let Some(reply) = self.interactive(data).await? {
            return Ok(Some(reply));
        }
        let (prefix, arg) = data.split_once('_').unwrap_or((data, ""));
        let (verb, rest) = arg.split_once('_').unwrap_or((arg, ""));
        let token = if matches!(prefix, "ytc" | "ar") {
            rest
        } else {
            arg
        };
        if matches!(prefix, "cfmy" | "cfmn" | "dupf" | "ytc" | "ar")
            && self
                .admin
                .pending
                .as_ref()
                .is_some_and(|p| p.token == token)
        {
            let pending = self.admin.pending.take().unwrap();
            let h = self.db.local.current().await?;
            ensure!(
                pending.started.elapsed().as_secs() < 120 && h.generation == pending.revision,
                "expired review"
            );
            return Ok(Some(match (prefix, pending.kind) {
                ("cfmn", _) | ("ytc", "collection") if prefix == "cfmn" || verb == "no" => {
                    "Cancelled.".into()
                }
                ("ar", "rule") if verb == "cancel" => "Rule discarded.".into(),
                ("ar", "rule") if verb == "apply" => self
                    .api("/api/workflows/save", serde_json::from_str(&pending.body)?)
                    .await?
                    .to_string(),
                ("cfmy", "clear") => self
                    .api(
                        "/api/quarantine/clear_all",
                        json!({"revision":pending.body,"confirm":true}),
                    )
                    .await?
                    .to_string(),
                ("cfmy", "nuke") => {
                    ensure!(!h.control.busy());
                    ops::mutate(self.db, self.web, Action::Drain).await?;
                    self.admin.shutdown = Some(false);
                    "Draining for shutdown.".into()
                }
                ("dupf", "duplicate") => self
                    .api(
                        "/api/queue/enqueue",
                        json!({"url":pending.body,"yt":false,"allow_duplicate":true}),
                    )
                    .await?
                    .to_string(),
                ("ytc", "collection") if matches!(verb, "all" | "10") => self
                    .api(
                        "/api/queue/enqueue",
                        json!({"url":pending.body,"collection":true,"first_ten":verb=="10"}),
                    )
                    .await?
                    .to_string(),
                _ => anyhow::bail!("wrong review action"),
            }));
        }
        let result = match prefix {
            "cfg" if matches!(verb, "tog" | "stp") => {
                let (short, _) = rest.split_once('_').context("tab")?;
                if verb == "tog" {
                    self.prefs("flag", &format!("{short} toggle")).await?
                } else {
                    self.prefs("step", short).await?
                }
            }
            "flex" if verb == "q" => {
                let parts = rest.split('_').collect::<Vec<_>>();
                let [action, target, page, rev] = parts.as_slice() else {
                    anyhow::bail!("invalid decision")
                };
                let page = page.parse::<usize>()?;
                ensure!((1..=10000).contains(&page));
                let head = self.db.local.current().await?;
                let view = crate::queue_admin::quarantine_view(&head);
                ensure!(view["revision"] == *rev, "stale quarantine");
                match *action {
                    "page" => view["items"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .skip((page - 1) * 8)
                        .take(8)
                        .map(|row| format!("{} {}", row["id"], row["name"]))
                        .collect::<Vec<_>>()
                        .join("\n"),
                    "drop" | "replay" | "all" => {
                        let path = match *action {
                            "drop" => "/api/quarantine/clear",
                            "all" => "/api/quarantine/replay_all",
                            _ => "/api/quarantine/replay",
                        };
                        self.api(path, json!({"revision":rev,"id":target,"confirm":true}))
                            .await?
                            .to_string()
                    }
                    _ => anyhow::bail!("unknown quarantine action"),
                }
            }
            "fail" if arg == "clr" => {
                let h = self.db.local.current().await?;
                let view = crate::queue_admin::quarantine_view(&h);
                ensure!(!view["items"].as_array().unwrap().is_empty());
                self.admin.issue(
                    "clear",
                    view["revision"].as_str().unwrap(),
                    h.generation,
                    &[("Clear all", "cfmy"), ("Cancel", "cfmn")],
                );
                "Clear all quarantined items?".into()
            }
            "cancel" if arg.starts_with("upload:") => {
                let (id, cancel) = self.admin.upload.as_ref().context("no upload")?;
                ensure!(&arg[7..] == id);
                cancel.cancel();
                "Upload cancellation requested.".into()
            }
            "cfmy" => self
                .api("/api/queue/bulk", json!({"review":arg}))
                .await?
                .to_string(),
            "cfmn" => {
                ensure!(self.admin.retract(arg, &format!("telegram:{}", self.owner)));
                "Review cancelled.".into()
            }
            "fail" if arg == "retry_trans" => {
                let revision = self.db.local.current().await?.generation;
                let r = self
                    .api(
                        "/api/queue/bulk",
                        json!({"action":"retry_transient","revision":revision}),
                    )
                    .await?;
                if r["count"] == 0 {
                    "No transient failures.".into()
                } else {
                    self.api("/api/queue/bulk", json!({"review":r["review"]}))
                        .await?
                        .to_string()
                }
            }
            "dsk" if arg == "tmp" => {
                let root = self
                    .web
                    .lock()
                    .unwrap()
                    .workspace
                    .clone()
                    .context("workspace")?;
                tokio::task::spawn_blocking(move || crate::diagnostics::cleanup(&root))
                    .await??
                    .to_string()
            }
            "crfa" => {
                self.prefs("change", &format!("-crf {}", arg.parse::<u8>()?))
                    .await?
            }
            "qv" if verb == "open" => {
                let q = ops::snapshot(self.db).await?;
                q.rows
                    .iter()
                    .filter(|r| r.preset == rest || r.source_kind == rest || rest == "all")
                    .take(10)
                    .map(|r| format!("{} {}", r.position, r.name))
                    .collect::<Vec<_>>()
                    .join("\n")
            }
            "qm" | "qv" | "qf" | "trk" => {
                let mut tokens = rest.splitn(3, '_');
                let id = tokens.next().context("job")?;
                let q = ops::snapshot(self.db).await?;
                let r = q.rows.iter().find(|r| r.id == id).context("expired job")?;
                let mut body = json!({"id":id,"revision":q.revision});
                let path = match (prefix, verb) {
                    ("qm", "sel") => {
                        return Ok(Some(format!("#{} {} • {}", r.position, r.name, r.preset)));
                    }
                    ("qm", "pre") => {
                        let page = tokens.next().context("page")?.parse::<u32>()?;
                        self.admin.panel = q
                            .presets
                            .iter()
                            .take(15)
                            .map(|name| (name.clone(), format!("qm_setp_{id}_{page}_{name}")))
                            .collect();
                        self.admin
                            .panel
                            .push(("Default".into(), format!("qm_setp_{id}_{page}_-")));
                        return Ok(Some(q.presets.join(", ")));
                    }
                    ("qm", "setp") => {
                        tokens.next().context("page")?.parse::<usize>()?;
                        let preset = tokens.next().context("preset")?;
                        body["options"] = json!({"preset":if preset=="-"{""}else{preset}});
                        "/api/queue/configure"
                    }
                    ("trk", "t") => {
                        let track = tokens.next().context("track")?.parse::<u8>()?;
                        ensure!(track < 64);
                        body["options"] = json!({"audio_map":track});
                        "/api/queue/configure"
                    }
                    ("qm" | "qv" | "qf", "del") => "/api/queue/remove",
                    ("qm" | "qv" | "qf", "top") => "/api/queue/promote",
                    _ => return Ok(None),
                };
                self.api(path, body).await?.to_string()
            }
            _ if data.starts_with("preview ") => self.batch(&data[8..], "").await?,
            _ if data.starts_with("pres:") || data.starts_with("dl_info") => {
                let media = self.web.lock().unwrap().media();
                let h = self.db.local.current().await?;
                format!(
                    "Active {}. Queue revision {}.",
                    media.identify(),
                    h.generation
                )
            }
            _ if data.starts_with("skip:")
                || data.starts_with("jskip:")
                || data.starts_with("stl_s_")
                || data.starts_with("stl_r_") =>
            {
                let id = data.split_once(':').map_or(rest, |p| p.1);
                ensure!(id.len() == 32 && id.bytes().all(|c| c.is_ascii_hexdigit()));
                self.api(
                    "/api/encode/cancel",
                    json!({"confirm":true,"id":id,"requeue":data.starts_with("stl_r_")}),
                )
                .await?
                .to_string()
            }
            _ => return Ok(None),
        };
        Ok(Some(result))
    }
}
#[test]
fn batch_selection_is_atomic() {
    let mut b = Batch {
        key: "k".into(),
        revision: 1,
        page: 0,
        parse: false,
        started: Instant::now(),
        items: (0..3).map(|id| (id, false, format!("file{id}"))).collect(),
    };
    b.select("0-1").unwrap();
    let old = b.view();
    assert!(b.select("0-4").is_err());
    assert_eq!(old, b.view());
    assert!(old.contains("✓ 1 file1"));
    assert!(old.contains("- 2 file2"));
}
