use super::live::Config;
use anyhow::{Context, Result, ensure};
use enc_state::{
    queue::{
        mutations::Action,
        scheduler::{Options, plain},
    },
    storage::State,
};
use enc_v3::{
    delivery::{Coordinator, Destination, Receipt},
    lifecycle::Render,
    media_control::MediaControl,
    ops::mutate,
    projection::digest,
    queue_admin::QueueAdmin,
    session::BotSession,
    telegram::{Request, Transport},
    web::Shared,
};
use grammers_session::types::PeerId;
use serde_json::{Value, json};
use std::{
    path::Path,
    sync::Arc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio_util::sync::CancellationToken;
pub enum Step {
    Rendered(Render, tempfile::TempDir),
    Sent(Vec<Result<Receipt>>),
}
pub struct Worker<T> {
    tg: Arc<T>,
    session: Arc<BotSession>,
    cfg: Arc<Config>,
    key: String,
    progress: Option<i32>,
    task: Option<tokio::task::JoinHandle<Result<Step>>>,
    stop: CancellationToken,
}
impl<T: Transport + Send + Sync + 'static> Worker<T> {
    pub fn new(tg: Arc<T>, session: Arc<BotSession>, cfg: Arc<Config>) -> Self {
        Self {
            tg,
            session,
            cfg,
            key: String::new(),
            progress: None,
            task: None,
            stop: CancellationToken::new(),
        }
    }
    pub fn busy(&self) -> bool {
        self.task.is_some()
    }
    pub async fn start(&mut self, db: &mut State, web: &Shared) -> Result<()> {
        let h = db.local.current().await?;
        if h.control.active.is_some()
            || h.control.uploads.len() >= 2
            || !sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM jobs WHERE epoch=?)")
                .bind(&h.epoch)
                .fetch_one(&db.local.readers)
                .await?
        {
            return Ok(());
        }
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs_f64();
        let settings: Option<String> = sqlx::query_scalar(
            "SELECT value FROM records WHERE epoch=? AND store='overrides' AND key='null'",
        )
        .bind(&h.epoch)
        .fetch_optional(&db.local.readers)
        .await?;
        let settings = settings
            .map(|raw| serde_json::from_str(&raw))
            .transpose()?
            .map(|encoded| plain(&encoded))
            .unwrap_or_default();
        use enc_state::queue::scheduler::Mode;
        let options = Options {
            mode: match settings["queue_scheduler"].as_str() {
                Some("sjf") => Mode::Sjf,
                Some("smart_hybrid") => Mode::SmartHybrid,
                Some("fifo") => Mode::Fifo,
                _ => self.cfg.mode.clone(),
            },
            ..Default::default()
        };
        if let Err(e) = mutate(db, web, Action::Claim { now, options }).await {
            if e.to_string() == "no eligible job" {
                return Ok(());
            }
            return Err(e);
        }
        let h = db.local.current().await?;
        let key = h.control.active.context("missing owner")?;
        let (row,raw):(String,Option<String>)=sqlx::query_as("SELECT q.value,m.value FROM records q LEFT JOIN records m ON q.epoch=m.epoch AND q.key=m.key AND m.store='queue_meta' WHERE q.epoch=? AND q.store='queue' AND q.key=?").bind(h.epoch).bind(&key).fetch_one(&db.local.readers).await?;
        let mut meta = match raw {
            Some(raw) => plain(&serde_json::from_str(&raw)?),
            None => json!({}),
        };
        let entry = plain(&serde_json::from_str(&row)?);
        if meta["source_url"].is_null()
            && let Some(url) = entry[2][4][1].as_str()
        {
            meta["source_url"] = json!(url)
        }
        enc_v3::bot_preferences::merge(db, &mut meta).await?;
        self.key = key.clone();
        let owner = PeerId::user(self.cfg.owner)
            .context("owner")?
            .to_ambient_ref();
        self.progress = self
            .tg
            .call(Request::Text(
                owner,
                "Downloading and encoding media…".into(),
            ))
            .await
            .ok();
        let media = web.lock().unwrap().media().for_job(key.clone());
        self.stop = CancellationToken::new();
        self.task = Some(tokio::spawn(render(
            self.tg.clone(),
            key,
            meta,
            media,
            self.stop.clone(),
        )));
        Ok(())
    }
    pub async fn next(&mut self) -> Result<Step> {
        self.task.as_mut().unwrap().await?
    }
    pub async fn advance(
        &mut self,
        result: Result<Step>,
        db: &mut State,
        web: &Shared,
        admin: &mut QueueAdmin,
    ) -> Result<()> {
        self.task = None;
        admin.upload = None;
        let key = self.key.clone();
        let ctrl = db.local.current().await?.control;
        if !ctrl.owns(&key) {
            return Ok(());
        }
        if let Some(id) = self.progress {
            let text = match &result {
                Ok(Step::Rendered(..)) => "Uploading media…",
                Ok(Step::Sent(rows)) if rows.iter().all(Result::is_ok) => "Delivery received.",
                Ok(Step::Sent(_)) => "Delivery incomplete. Check target receipts before retrying.",
                Err(_) => "Job failed. Check the queue.",
            };
            let _ = self
                .tg
                .call(Request::Edit(
                    PeerId::user(self.cfg.owner)
                        .context("owner")?
                        .to_ambient_ref(),
                    id,
                    text.into(),
                ))
                .await;
        }
        match result {
            Ok(Step::Rendered(render, root)) => {
                let revision = mutate(db, web, Action::Deliver { key: key.clone() }).await?;
                let (cfg, tg, session, stop) = (
                    self.cfg.clone(),
                    self.tg.clone(),
                    self.session.clone(),
                    self.stop.clone(),
                );
                admin.upload = Some((key.clone(), stop.clone()));
                self.task = Some(tokio::spawn(async move {
                    // Render owns a subdirectory of this attempt. Keep its parent
                    // alive until both targets settle, including on cancellation.
                    let _attempt = root;
                    let mut targets = vec![];
                    if cfg.telegram {
                        targets.push(Destination::Telegram(
                            PeerId::user(cfg.owner).context("owner")?.to_ambient_ref(),
                        ))
                    }
                    if let Some(secret) = &cfg.turbo {
                        targets.push(match cfg.folder_name.as_deref() {
                            Some(name) => Destination::TurboNamed(secret, name),
                            None => Destination::Turbo(secret, cfg.folder),
                        })
                    }
                    let coordinator = Coordinator {
                        store: &session,
                        transport: tg.as_ref(),
                    };
                    Ok(Step::Sent(
                        coordinator
                            .send_receipts(
                                &digest(format!("{key}:{revision}")),
                                &render.output(),
                                &targets,
                                &stop,
                            )
                            .await?,
                    ))
                }));
            }
            Ok(Step::Sent(receipts)) => {
                let complete = receipts.iter().all(Result::is_ok);
                let ids: Vec<_> = receipts
                    .into_iter()
                    .enumerate().map(|(n,r)| match r {
                        Ok(Receipt::Telegram { message }) => json!({"message":message}),
                        Ok(Receipt::Turbo(r)) => json!({"video_id":r.video_id}),
                        Err(_)=>json!({"unconfirmed":if n==0 && self.cfg.telegram{"telegram"}else{"turbo"}}),
                    })
                    .collect();
                mutate(
                    db,
                    web,
                    Action::Delivered {
                        key,
                        receipts: json!(ids),
                        complete,
                    },
                )
                .await?;
            }
            Err(error) if ctrl.active.as_ref() == Some(&key) => {
                let stage = error
                    .downcast_ref::<MediaStage>()
                    .copied()
                    .unwrap_or(MediaStage::Input);
                eprintln!("media failed stage={stage:?}; holding for retry");
                let batch:bool=sqlx::query_scalar(
                    "SELECT EXISTS(SELECT 1 FROM records WHERE epoch=? AND store='batches' AND key=?)"
                ).bind(db.local.current().await?.epoch).bind(&key).fetch_one(&db.local.readers).await?;
                if ctrl.transient.len() >= 128 || batch {
                    mutate(db, web, Action::Pause).await?;
                    mutate(db, web, Action::Release { key }).await?;
                } else {
                    mutate(db, web, Action::FailTransient { key }).await?;
                }
            }
            Err(_) => eprintln!("delivery uncertain; manual reconciliation required"),
        }
        Ok(())
    }
    pub async fn stop(&mut self) {
        self.stop.cancel();
        if let Some(mut task) = self.task.take() {
            if tokio::time::timeout(Duration::from_secs(2), &mut task)
                .await
                .is_err()
            {
                task.abort();
                let _ = task.await;
            }
            enc_v3::process::drain().await;
        }
    }
}
// Only these fixed labels may reach the logs. Provider errors can contain URLs.
#[derive(Clone, Copy, Debug)]
enum MediaStage {
    Input,
    Extraction,
    Download,
    Telegram,
    Encode,
}
impl std::fmt::Display for MediaStage {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{self:?}")
    }
}
async fn render<T: Transport>(
    tg: Arc<T>,
    key: String,
    meta: Value,
    media: MediaControl,
    stop: CancellationToken,
) -> Result<Step> {
    let root = tempfile::tempdir()?;
    let dest = root.path().join("input");
    const LIMIT: u64 = 2_000_000_000;
    if let Some(url) = meta["yt_url"]
        .as_str()
        .or_else(|| meta["source_url"].as_str())
    {
        if meta["yt_url"].is_string()
            || enc_v3::ingress::fetch(url, &[], &dest, LIMIT)
                .await
                .is_err()
        {
            if dest.exists() {
                std::fs::remove_file(&dest)?
            }
            let data = enc_v3::extract::extract(
                Path::new("python3"),
                Path::new("milestone4/worker.py"),
                url,
            )
            .await
            .context(MediaStage::Extraction)?;
            ensure!(data["entries"].as_array().is_some_and(|a| a.len() == 1));
            enc_v3::ingress::fetch(
                data["entries"][0]["url"].as_str().context("media url")?,
                &[],
                &dest,
                LIMIT,
            )
            .await
            .context(MediaStage::Download)?;
        }
    } else {
        let id = plain(&serde_json::from_str(&key)?);
        let peer = id[0]
            .as_i64()
            .and_then(PeerId::from_bot_api_dialog_id)
            .context("peer")?
            .to_ambient_ref();
        let message = id[1].as_i64().context("message")?.try_into()?;
        tg.call(Request::Download {
            peer,
            message,
            stop,
            destination: dest,
            limit: LIMIT as usize,
        })
        .await
        .context(MediaStage::Telegram)?;
    }
    Ok(Step::Rendered(
        Render::run(root.path(), &meta, Some(&media), false)
            .await
            .context(MediaStage::Encode)?,
        root,
    ))
}
