//! Owner panels use short-lived opaque handles. Never recover a target from the
//! current queue position when a handle expires.
use crate::{
    bot_actions::Actions,
    ops,
    queue_admin::{QueueAdmin, encode, logical_value, write_store},
};
use anyhow::{Context, Result, ensure};
use enc_state::queue::{
    mutations::{Action, permanent},
    scheduler::plain,
};
use serde_json::{Value as V, json};
use std::{collections::VecDeque, time::Instant};
use tokio_util::sync::CancellationToken;

type Panel = Vec<(String, String)>;
#[derive(Clone)]
pub(crate) struct Source {
    pub chat: i64,
    pub message: i32,
}
#[derive(Clone)]
pub(crate) struct Tracks {
    pub src: Source,
    pub streams: Vec<(u8, String)>,
    pub chosen: Vec<u8>,
    pub page: usize,
}
impl Tracks {
    pub fn buttons(&self, t: &str) -> Panel {
        let mut p: Panel = self
            .streams
            .iter()
            .skip(self.page * 8)
            .take(8)
            .map(|(i, name)| {
                (
                    format!(
                        "{} {i} {}",
                        if self.chosen.contains(i) {
                            "✓"
                        } else {
                            "○"
                        },
                        name
                    ),
                    format!("trk_t_{t}_{i}"),
                )
            })
            .collect();
        for ix in [self.page.checked_sub(1), Some(self.page + 1)]
            .into_iter()
            .flatten()
            .filter(|n| n * 8 < self.streams.len())
        {
            p.push((format!("Page {}", ix + 1), format!("trk_p_{t}_{ix}")))
        }
        for (label, k) in [
            ("Remux", "m"),
            ("Save map", "s"),
            ("Queue", "q"),
            ("Close", "x"),
        ] {
            p.push((label.into(), format!("trk_{k}_{t}")))
        }
        p
    }
    pub fn mapping(&self) -> Result<String> {
        ensure!(!self.chosen.is_empty() && self.chosen.len() <= 16);
        Ok(self
            .chosen
            .iter()
            .map(|i| format!("-map 0:{i}"))
            .collect::<Vec<_>>()
            .join(" "))
    }
}
#[derive(Clone)]
pub(crate) enum Item {
    Overflow(String),
    Estimate(Source),
    Retry(i64, String),
    Compare(String),
    Tracks(Tracks),
    Clear(i64, Vec<String>),
}
#[derive(Default)]
pub(crate) struct Sessions(VecDeque<(Instant, String, Item)>);
impl Sessions {
    pub fn add(&mut self, item: Item) -> String {
        if self.0.len() >= 128 {
            self.0.pop_front();
        }
        let token = format!("{:032x}", rand::random::<u128>());
        self.0.push_back((Instant::now(), token.clone(), item));
        token
    }
    pub fn get(&self, t: &str) -> Result<Item> {
        self.0
            .iter()
            .find(|(at, k, _)| k == t && at.elapsed().as_secs() < 300)
            .map(|x| x.2.clone())
            .context("expired action")
    }
    pub fn remove(&mut self, t: &str) {
        self.0.retain(|(_, k, _)| k != t)
    }
    pub fn pack(&mut self, data: String) -> Result<String> {
        ensure!(
            !data.is_empty()
                && data.len() <= 2048
                && !data.starts_with("cbo_")
                && !data.chars().any(char::is_control)
        );
        if data.len() <= 48 {
            return Ok(data);
        }
        Ok(format!("cbo_{}", self.add(Item::Overflow(data))))
    }
    pub fn resolve(&self, data: &str) -> Result<String> {
        ensure!(data.len() <= 64);
        if let Some(token) = data.strip_prefix("cbo_") {
            let Item::Overflow(raw) = self.get(token)? else {
                anyhow::bail!("wrong action")
            };
            Ok(raw)
        } else {
            Ok(data.to_owned())
        }
    }
}
impl QueueAdmin {
    pub fn take_panel(&mut self) -> Result<Panel> {
        std::mem::take(&mut self.panel)
            .into_iter()
            .map(|(label, d)| Ok((label, self.ui.pack(d)?)))
            .collect()
    }
    pub(crate) fn retry_panel(&mut self, revision: i64, key: String) {
        let t = self.ui.add(Item::Retry(revision, key));
        for (name, code) in [("CRF +2", "c"), ("Remux", "m"), ("Railway", "p")] {
            self.panel.push((name.into(), format!("rjob_{code}_{t}")))
        }
    }
}
fn retry_options(record: &V, op: &str) -> Result<String> {
    let mut m = match record["queue_meta"].as_str() {
        Some(raw) => plain(&serde_json::from_str(raw)?),
        None => json!({}),
    };
    let map = m.as_object_mut().context("bad metadata")?;
    for key in [
        "retry",
        "skip",
        "retry_crf",
        "target_size",
        "target_size_bytes",
    ] {
        map.remove(key);
    }
    match op {
        "c" => {
            let old = m["crf"]
                .as_u64()
                .or_else(|| m["studio"]["crf"].as_u64())
                .context("no usable CRF")?;
            let av1 = m["retry_codec"].as_str().is_some_and(|c| c.contains("av1"))
                || m["studio"]["codec"] == "av1"
                || m["preset"].as_str().is_some_and(|p| p.starts_with("av1_"));
            ensure!(old <= if av1 { 61 } else { 49 });
            m["retry_crf"] = json!(old + 2)
        }
        "m" => m["skip"] = json!("copy"),
        "p" => {
            m["preset"] = json!("hevc720_railway");
            if let Some(s) = m["studio"].as_object_mut() {
                s.remove("crf");
            }
        }
        _ => anyhow::bail!("bad retry"),
    }
    crate::encode::from_metadata(&m)?;
    Ok(encode(&m).to_string())
}
impl Actions<'_> {
    async fn attach(&mut self, src: &Source, metadata: V) -> Result<String> {
        let Action::Enqueue(mut entry) = ops::attachment(
            src.chat,
            src.message,
            self.owner,
            &format!("telegram-{}.mkv", src.message),
        )?
        else {
            unreachable!()
        };
        entry.metadata = Some(encode(&metadata).to_string());
        let rev = ops::mutate(self.db, self.web, Action::Enqueue(entry)).await?;
        Ok(format!("Queued at revision {rev}."))
    }
    pub async fn interactive(&mut self, d: &str) -> Result<Option<String>> {
        let parts = d.splitn(4, '_').collect::<Vec<_>>();
        let result = match parts.as_slice() {
            ["rjob", op, t] => {
                let Item::Retry(revision, key) = self.admin.ui.get(t)? else {
                    anyhow::bail!("wrong target")
                };
                let h = self.db.local.current().await?;
                ensure!(revision == h.generation && !h.control.draining);
                let metadata = retry_options(
                    h.control.transient.get(&key).context("expired failure")?,
                    op,
                )?;
                let rev = ops::mutate(
                    self.db,
                    self.web,
                    Action::RetryAs {
                        key,
                        metadata,
                        revision,
                    },
                )
                .await?;
                self.admin.ui.remove(t);
                format!("Retry queued at revision {rev}.")
            }
            ["crfe", t, op] => {
                let Item::Estimate(src) = self.admin.ui.get(t)? else {
                    anyhow::bail!("wrong target")
                };
                let result = match *op {
                    "skip" => "Estimate discarded.".into(),
                    "fast" | "10bit" => {
                        self.attach(&src, json!({"preset":format!("hevc720_{op}")}))
                            .await?
                    }
                    _ => anyhow::bail!("unknown choice"),
                };
                self.admin.ui.remove(t);
                result
            }
            ["flex", "ab", t] => {
                let Item::Compare(name) = self.admin.ui.get(t)? else {
                    anyhow::bail!("wrong target")
                };
                let r = self.prefs("active_preset", &name).await?;
                self.admin.ui.remove(t);
                r
            }
            ["trk", op, t, tail @ ..] if t.len() == 32 => {
                let Item::Tracks(mut tracks) = self.admin.ui.get(t)? else {
                    anyhow::bail!("wrong target")
                };
                let r = match *op {
                    "x" => "Closed track picker.".into(),
                    "p" | "t" => {
                        let n = tail.first().context("selection")?.parse::<u8>()?;
                        if *op == "p" {
                            ensure!(usize::from(n) * 8 < tracks.streams.len());
                            tracks.page = usize::from(n)
                        } else {
                            ensure!(tracks.streams.iter().any(|s| s.0 == n));
                            if tracks.chosen.contains(&n) {
                                tracks.chosen.retain(|i| *i != n)
                            } else {
                                ensure!(tracks.chosen.len() < 16);
                                tracks.chosen.push(n);
                                tracks.chosen.sort_unstable()
                            }
                        }
                        let new = self.admin.ui.add(Item::Tracks(tracks.clone()));
                        self.admin.panel = tracks.buttons(&new);
                        format!("Selected {:?}", tracks.chosen)
                    }
                    "s" => self.prefs("set_mux_args", &tracks.mapping()?).await?,
                    "q" => {
                        let args = crate::bot_preferences::mux(&tracks.mapping()?)?;
                        self.attach(&tracks.src, json!({"mux_args":args})).await?
                    }
                    _ => anyhow::bail!("requires message transport"),
                };
                self.admin.ui.remove(t);
                r
            }
            ["stl", "w", id] => {
                self.web.lock().unwrap().media().wait_longer(id)?;
                "Watchdog deferred for five minutes.".into()
            }
            ["dsk", "dl"] => {
                ensure!(
                    !self.db.local.current().await?.control.busy()
                        && self.web.lock().unwrap().media().identify().is_null()
                );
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
            ["fail", "clr", "perm"] => {
                let h = self.db.local.current().await?;
                let keys: Vec<_> = h
                    .control
                    .quarantine
                    .iter()
                    .filter(|(_, v)| v.held && permanent(&v.record))
                    .map(|(k, _)| k.clone())
                    .take(5000)
                    .collect();
                if keys.is_empty() {
                    return Ok(Some("No permanent failures.".into()));
                }
                let n = keys.len();
                let t = self.admin.ui.add(Item::Clear(h.generation, keys));
                self.admin.panel = vec![
                    ("Confirm".into(), format!("cfmy_{t}")),
                    ("Cancel".into(), format!("cfmn_{t}")),
                ];
                format!("Clear {n} permanent failures?")
            }
            ["cfmy" | "cfmn", t] if matches!(self.admin.ui.get(t), Ok(Item::Clear(..))) => {
                let Item::Clear(rev, keys) = self.admin.ui.get(t)? else {
                    unreachable!()
                };
                if parts[0] == "cfmy" {
                    ensure!(self.db.local.current().await?.generation == rev);
                    ops::mutate(self.db, self.web, Action::QuarantineClear { keys }).await?;
                }
                self.admin.ui.remove(t);
                if parts[0] == "cfmy" {
                    "Cleared."
                } else {
                    "Cancelled."
                }
                .into()
            }
            _ if d.starts_with("pre_ins_") || d.starts_with("pre_del_") => {
                let name = &d[8..];
                self.personal_preset(
                    if d.starts_with("pre_del_") {
                        "delete"
                    } else {
                        "inspect"
                    },
                    name,
                )
                .await?
            }
            _ => return Ok(None),
        };
        Ok(Some(result))
    }
    pub async fn personal_preset(&mut self, op: &str, name: &str) -> Result<String> {
        ensure!(
            !name.is_empty()
                && name.len() <= 48
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b))
        );
        let head = self.db.local.current().await?;
        let mut settings = logical_value(self.db, &head, "overrides")
            .await
            .map_err(|_| anyhow::anyhow!("storage"))?;
        if settings.is_null() {
            settings = json!({})
        }
        ensure!(settings.is_object());
        let mut presets = settings["personal_presets"]
            .as_object()
            .cloned()
            .unwrap_or_default();
        if op == "inspect" && self.web.lock().unwrap().has_preset(name) {
            return Ok(crate::encode::from_metadata(&json!({"preset":name}))?
                .1
                .to_string());
        }
        match op {
            "inspect" => return Ok(presets.get(name).context("unknown preset")?.to_string()),
            "save" => {
                ensure!(
                    presets.len() < 32
                        && !self.web.lock().unwrap().has_preset(name)
                        && !presets.contains_key(name)
                );
                let opts = settings["encoder_options"].clone();
                ensure!(opts.is_object());
                crate::encode::from_metadata(&json!({"studio":opts}))?;
                presets.insert(name.into(), opts);
            }
            "delete" => {
                ensure!(presets.remove(name).is_some());
            }
            "use" => {
                settings["encoder_options"] = presets.get(name).context("unknown preset")?.clone();
                settings["active_preset"] = V::Null;
            }
            _ => anyhow::bail!("unknown preset operation"),
        }
        settings["personal_presets"] = V::Object(presets);
        write_store(self.db, self.web, "overrides", &settings)
            .await
            .map_err(|_| anyhow::anyhow!("storage"))?;
        if op == "save" {
            self.admin.panel = vec![
                ("Use".into(), format!("pre_use_{name}")),
                ("Inspect".into(), format!("pre_ins_{name}")),
                ("Delete".into(), format!("pre_del_{name}")),
            ]
        }
        Ok(format!("Preset {name} • {op}"))
    }
}
#[derive(Default)]
pub(crate) struct Transfers(std::sync::Mutex<Vec<(String, CancellationToken)>>);
pub(crate) struct Ticket<'a> {
    registry: &'a Transfers,
    pub token: String,
    pub stop: CancellationToken,
}
impl Drop for Ticket<'_> {
    fn drop(&mut self) {
        self.registry
            .0
            .lock()
            .unwrap()
            .retain(|(k, _)| *k != self.token)
    }
}
impl Transfers {
    pub fn enter(&self) -> Result<Ticket<'_>> {
        let mut jobs = self.0.lock().unwrap();
        ensure!(jobs.len() < 8);
        let t = Ticket {
            registry: self,
            token: format!("{:032x}", rand::random::<u128>()),
            stop: CancellationToken::new(),
        };
        jobs.push((t.token.clone(), t.stop.clone()));
        Ok(t)
    }
    pub fn cancel(&self, d: &str) -> Option<bool> {
        let token = ["cancel_download:", "cancel_turn ", "cancel_dl "]
            .iter()
            .find_map(|prefix| d.strip_prefix(prefix))?;
        let jobs = self.0.lock().unwrap();
        let (_, stop) = jobs.iter().find(|(id, _)| id == token)?;
        if stop.is_cancelled() {
            return Some(false);
        }
        stop.cancel();
        Some(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        bot_effects::Effects,
        bot_media::Transfer,
        process::Group,
        telegram::{Request, Transport},
        web::{Access, Web},
    };
    use enc_state::{
        queue::scheduler::{Control, Failure},
        storage::{Fault, State, hex, mongo::Mongo, wal::Wal},
    };
    use std::{
        sync::{Arc, Mutex},
        time::Duration,
    };
    #[tokio::test]
    async fn cancel_stale_and_overflow() -> Result<()> {
        let effects = Effects::new("_m1", "FixtureBot", 101);
        let transfers = &effects.transfers;
        for prefix in ["cancel_download:", "cancel_dl ", "cancel_turn "] {
            let t = transfers.enter()?;
            let data = format!("{prefix}{}", t.token);
            let stop = t.stop.clone();
            let pending = tokio::spawn(async move {
                stop.cancelled().await;
                42
            });
            assert_eq!(effects.cancel_transfer(102, &data), None);
            assert_eq!(effects.cancel_transfer(101, &data), Some(true));
            assert_eq!(pending.await?, 42);
            drop(t);
            assert!(transfers.cancel(&data).is_none())
        }
        let mut sessions = Sessions::default();
        let raw = format!("pre_ins_{}", "a".repeat(48));
        let alias = sessions.pack(raw.clone())?;
        assert!(alias.starts_with("cbo_"));
        assert_eq!(sessions.resolve(&alias)?, raw);
        for _ in 0..128 {
            sessions.add(Item::Compare("x".into()));
        }
        assert!(sessions.resolve(&alias).is_err());
        Ok(())
    }
    #[tokio::test]
    async fn picker_remuxes_into_transport() -> Result<()> {
        let root = tempfile::tempdir()?;
        let path = root.path().join("clip.mp4");
        let mut cmd = tokio::process::Command::new("ffmpeg");
        cmd.args([
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=size=160x90:rate=24",
            "-t",
            "1",
            "-threads",
            "1",
            "-c:v",
            "libx264",
        ])
        .arg(&path);
        ensure!(
            Group::spawn(&mut cmd, Duration::from_secs(15))?
                .finish(false)
                .await?
                .success()
        );
        struct Replay(std::path::PathBuf);
        impl Transport for Replay {
            async fn call(&self, req: Request) -> Result<i32> {
                match req {
                    Request::Download { destination, .. } => {
                        std::fs::copy(&self.0, destination)?;
                    }
                    Request::Panel(_, _, rows) => {
                        ensure!(rows[0].1.starts_with("cancel_download:"))
                    }
                    Request::File(_, path) => {
                        ensure!(
                            path.metadata()?.len() > 0
                                && std::fs::read(&path)?.starts_with(&[26, 69, 223, 163])
                        );
                    }
                    _ => anyhow::bail!("unexpected operation"),
                }
                Ok(1)
            }
        }
        let tr = Transfers::default();
        let transfer = Transfer {
            registry: &tr,
            transport: &Replay(path),
            peer: grammers_session::types::PeerId::user(1)
                .unwrap()
                .to_ambient_ref(),
            reply: Some(1),
        };
        let tracks = Tracks {
            src: Source {
                chat: 1,
                message: 1,
            },
            streams: vec![(0, "video".into())],
            chosen: vec![0],
            page: 0,
        };
        assert!(tracks.buttons("abc").iter().any(|b| b.1 == "trk_m_abc"));
        transfer.remux(&tracks).await?;
        let opts = json!({"skip":"copy"});
        let remux = crate::lifecycle::Render::run(root.path(), &opts, None, false);
        std::fs::copy(root.path().join("clip.mp4"), root.path().join("input"))?;
        assert_eq!(remux.await?.report["mode"], "copy");
        Ok(())
    }
    #[tokio::test]
    #[ignore = "requires disposable milestone2 Mongo replica on loopback 27862"]
    async fn owner_panel_replay() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let file = dir.path().join("queue");
        let mut control = Control::default();
        let mut rows = String::new();
        for i in 1..=5 {
            let Action::Enqueue(entry) = ops::attachment(101, i, 101, "test.mp4")? else {
                unreachable!()
            };
            if i <= 2 {
                rows.push_str(
                    &json!({"store":"queue","pos":i-1,"key":entry.key,"value":entry.entry})
                        .to_string(),
                );
                rows.push('\n');
            } else {
                control.transient.insert(entry.key,json!({"job_entry":entry.entry,"queue_meta":encode(&json!({"crf":24})).to_string()}));
            }
        }
        for (id, reason) in [(6, "CORRUPT_MEDIA"), (7, "TIMEOUT")] {
            control.quarantine.insert(
                json!(["tuple", [101, id]]).to_string(),
                Failure {
                    count: 3,
                    held: true,
                    record: json!({"category":reason}),
                },
            );
        }
        std::fs::write(&file, &rows)?;
        let bot = format!("replay-{}", rand::random::<u128>());
        let mut db = State::open(
            Wal::open(&dir.path().join("state")).await?,
            Mongo::connect(27862, &bot).await?,
        )
        .await?;
        db.apply(
            0,
            "initial",
            &Action::Import {
                file,
                sha256: hex(rows.as_bytes()),
                control,
            },
            Fault::None,
        )
        .await?;
        let web = Arc::new(Mutex::new(Web::new(
            Access {
                keys: Default::default(),
                bot: String::new(),
                origin: "http://localhost".into(),
                owner: 101,
                codes: tokio::sync::mpsc::channel(1).0,
            },
            ops::snapshot(&db).await?,
        )));
        web.lock().unwrap().set_workspace(dir.path());
        let effects = Effects::new("_m1", "FixtureBot", 101);
        let mut admin = QueueAdmin::default();
        macro_rules! click {
            ($data:expr) => {{
                let d = $data.to_string();
                assert!(
                    effects
                        .button(&mut db, &web, &mut admin, 102, &d)
                        .await?
                        .is_none()
                );
                effects
                    .button(&mut db, &web, &mut admin, 101, &d)
                    .await?
                    .context("missing action")?
            }};
        }
        for op in ["c", "m", "p"] {
            effects
                .command(&mut db, &web, &mut admin, 101, "/failed_m1")
                .await?;
            let panel = admin.take_panel()?;
            let data = panel
                .iter()
                .find(|b| b.1.starts_with(&format!("rjob_{op}_")))
                .unwrap()
                .1
                .clone();
            assert!(click!(data).contains("queued"));
            assert!(
                effects
                    .button(&mut db, &web, &mut admin, 101, &data)
                    .await
                    .is_err()
            );
        }
        let h = db.local.current().await?;
        assert!(h.control.transient.is_empty());
        let raw: Vec<String> =
            sqlx::query_scalar("SELECT value FROM records WHERE epoch=? AND store='queue_meta'")
                .bind(h.epoch)
                .fetch_all(&db.local.readers)
                .await?;
        let all = raw.join(" ");
        for s in ["retry_crf", "copy", "hevc720_railway"] {
            assert!(all.contains(s))
        }
        assert!(click!("fail_clr_perm").contains("1 permanent"));
        let token = admin.take_panel()?[0].1.clone();
        assert!(click!(token).contains("Cleared"));
        assert_eq!(db.local.current().await?.control.quarantine.len(), 1);
        let tmp = dir.path().join("enc-idle.tmp");
        std::fs::write(&tmp, b"abcd")?;
        std::fs::File::open(&tmp)?.set_modified(std::time::SystemTime::UNIX_EPOCH)?;
        assert!(click!("dsk_dl").contains("reclaimed_bytes"));
        assert!(!tmp.exists());
        let name = "p".repeat(48);
        for cmd in ["/set_m1 -crf 25".into(), format!("/preset_m1 save {name}")] {
            ensure!(
                effects
                    .command(&mut db, &web, &mut admin, 101, &cmd)
                    .await?
                    .is_some()
            )
        }
        let panel = admin.take_panel()?;
        assert!(panel[1].1.starts_with("cbo_"));
        assert!(click!(panel[1].1).contains("25"));
        assert!(click!(panel[2].1).contains("delete"));
        let t = admin.ui.add(Item::Compare("hevc720_10bit".into()));
        assert!(click!(format!("flex_ab_{t}")).contains("hevc720_10bit"));
        for (id, op) in [(11, "fast"), (12, "10bit"), (13, "skip")] {
            let t = admin.ui.add(Item::Estimate(Source {
                chat: 101,
                message: id,
            }));
            let before = ops::snapshot(&db).await?.rows.len();
            click!(format!("crfe_{t}_{op}"));
            assert_eq!(
                ops::snapshot(&db).await?.rows.len(),
                before + usize::from(op != "skip")
            )
        }
        let tracks = Tracks {
            src: Source {
                chat: 101,
                message: 14,
            },
            streams: (0..10).map(|i| (i, "audio".into())).collect(),
            chosen: vec![0],
            page: 0,
        };
        let mut t = admin.ui.add(Item::Tracks(tracks.clone()));
        for (op, n) in [("p", 1), ("p", 0), ("t", 1)] {
            click!(format!("trk_{op}_{t}_{n}"));
            t = admin.take_panel()?.last().unwrap().1[6..].to_owned();
        }
        assert!(click!(format!("trk_s_{t}")).contains("0:1"));
        for op in ["x", "q"] {
            let t = admin.ui.add(Item::Tracks(tracks.clone()));
            click!(format!("trk_{op}_{t}"));
            assert!(admin.ui.get(&t).is_err())
        }
        let row = ops::snapshot(&db).await?.rows[1].id.clone();
        click!(format!("qm_pre_{row}_1"));
        let preset = admin
            .take_panel()?
            .into_iter()
            .find(|b| b.0 == "av1_railway720_hq_lowmem")
            .unwrap();
        click!(preset.1);
        assert_eq!(ops::snapshot(&db).await?.rows[1].preset, preset.0);
        ops::mutate(
            &mut db,
            &web,
            Action::Claim {
                now: 1.,
                options: Default::default(),
            },
        )
        .await?;
        let key = db.local.current().await?.control.active.context("claim")?;
        let media = web.lock().unwrap().media().for_job(key);
        let mut cmd = tokio::process::Command::new("/bin/sleep");
        cmd.arg("20");
        let group = Group::spawn(&mut cmd, Duration::from_secs(22))?;
        let registration = media.register(dir.path(), group.control(), 0.)?;
        let id = media.identify().as_str().unwrap().to_owned();
        assert!(media.watchdog_due());
        click!(format!("stl_w_{id}"));
        assert!(!media.watchdog_due());
        click!(format!("skip{id}"));
        assert!(!group.finish(false).await?.success());
        drop(registration);
        let stop = CancellationToken::new();
        admin.upload = Some(("receipt".into(), stop.clone()));
        click!("cancel_upload:receipt");
        ensure!(stop.is_cancelled());
        let mut restored = State::open(
            Wal::open(&dir.path().join("restored")).await?,
            Mongo::connect(27862, &bot).await?,
        )
        .await?;
        ensure!(restored.hydrate().await? == db.local.current().await?);
        Ok(())
    }
}
