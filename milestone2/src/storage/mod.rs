pub mod mongo;
pub mod wal;
use crate::queue::scheduler::Control;
use anyhow::{Result, bail, ensure};
use mongodb::bson::oid::ObjectId;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::SqliteConnection;

pub const STORES: [&str; 18] = [
    "adaptive_calibration",
    "alerts_hub",
    "api_keys",
    "batches",
    "cus_rename",
    "history",
    "history_manual_tags",
    "job_timelines",
    "memory_blackbox",
    "overrides",
    "queue",
    "queue_meta",
    "rss",
    "thumb",
    "users",
    "web_sessions",
    "webhooks",
    "workflows",
];
pub const COLLECTIONS: [&str; 5] = ["queue", "users", "code", "rss", "filter"];
pub fn collection(store: &str) -> Result<&'static str> {
    ensure!(STORES.contains(&store), "unknown logical store");
    Ok(match store {
        "queue" | "queue_meta" | "batches" => "queue",
        "users" => "users",
        "overrides" => "code",
        "rss" => "rss",
        _ => "filter",
    })
}
#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub struct Record {
    pub store: String,
    pub key: String,
    pub pos: i64,
    pub value: String,
}
#[derive(Serialize, Deserialize, Clone, Default, Debug, PartialEq)]
pub struct Part {
    /// Absent on 0.2 manifests, where every stream used the head epoch.
    #[serde(default)]
    pub epoch: String,
    pub count: i64,
    pub rows: i64,
    pub digest: String,
}
#[derive(Serialize, Deserialize, Clone, Default, Debug, PartialEq)]
pub struct Manifest {
    pub bot: String,
    pub generation: i64,
    pub operation_id: String,
    pub request: String,
    pub epoch: String,
    pub parts: [Part; 5],
    pub control: Control,
}
#[derive(Debug, Clone, Copy, PartialEq, Default, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Fault {
    #[default]
    None,
    PreSql,
    PostSql,
    PostChunks,
    PostCas,
    LostReply,
    Outage,
}
impl Fault {
    fn boundary(self, at: Self) {
        if self == at {
            std::process::abort()
        }
    }
}
pub struct State {
    pub local: wal::Wal,
    pub remote: mongo::Mongo,
    fenced: bool,
}
impl State {
    pub async fn open(local: wal::Wal, remote: mongo::Mongo) -> Result<Self> {
        let head = local.current().await?;
        ensure!(
            head.bot.is_empty() || head.bot == remote.bot,
            "wrong namespace"
        );
        let mut db = Self {
            local,
            remote,
            fenced: false,
        };
        // A local image is only a projection, including on process restart.
        if head.generation > 0 {
            db.hydrate().await?;
        }
        Ok(db)
    }
    pub async fn hydrate(&mut self) -> Result<Manifest> {
        self.fenced = true;
        let result = self.restore().await;
        self.fenced = result.is_err();
        result
    }
    async fn restore(&mut self) -> Result<Manifest> {
        let head = self
            .remote
            .head()
            .await?
            .ok_or_else(|| anyhow::anyhow!("no committed generation"))?;
        let mut tx = self.local.writer.begin_with("BEGIN IMMEDIATE").await?;
        let current = wal::head(&mut tx).await?;
        ensure!(
            head.bot == self.remote.bot
                && (current.bot.is_empty() || current.bot == head.bot)
                && head.generation >= current.generation,
            "wrong bot or stale restore"
        );
        sqlx::query("DELETE FROM records").execute(&mut *tx).await?;
        sqlx::query("DELETE FROM cooldown")
            .execute(&mut *tx)
            .await?;
        sqlx::query("DELETE FROM jobs").execute(&mut *tx).await?;
        sqlx::query("DELETE FROM undo").execute(&mut *tx).await?;
        self.remote.restore(&mut tx, &head).await?;
        crate::queue::scheduler::index(&mut tx, &head.epoch).await?;
        ensure!(
            self.remote.head().await?.as_ref() == Some(&head),
            "head advanced during hydration"
        );
        wal::publish(&mut tx, &head).await?;
        tx.commit().await?;
        Ok(head)
    }
    /// A request is scoped to the expected generation. Uncertain writes fence
    /// subsequent mutations until explicit reconciliation with the remote head.
    pub async fn apply(
        &mut self,
        base: i64,
        op: &str,
        action: &crate::queue::mutations::Action,
        fault: Fault,
    ) -> Result<Manifest> {
        ensure!(
            !op.is_empty() && op.len() <= 96 && (0..i64::MAX).contains(&base),
            "invalid operation"
        );
        ensure!(!self.fenced, "hydration required");
        let request = action.digest()?;
        let mut tx = self.local.writer.begin_with("BEGIN IMMEDIATE").await?;
        let old = wal::head(&mut tx).await?;
        ensure!(
            old.bot.is_empty() || old.bot == self.remote.bot,
            "wrong namespace"
        );
        if old.generation == base + 1 && old.operation_id == op && old.request == request {
            return Ok(old);
        }
        let pending: i64 = sqlx::query_scalar("SELECT count(*) FROM outbox")
            .fetch_one(&mut *tx)
            .await?;
        if pending != 0 {
            tx.rollback().await?;
            if old.generation == 0 && self.remote.head().await?.is_none() {
                // Only an authoritative empty head permits retry of failed genesis.
                let mut clean = self.local.writer.begin().await?;
                sqlx::raw_sql("DELETE FROM outbox; DELETE FROM records; DELETE FROM jobs; DELETE FROM cooldown; DELETE FROM undo;").execute(&mut *clean).await?;
                clean.commit().await?;
                bail!("uncommitted initial import discarded, retry")
            }
            let h = self.hydrate().await?;
            if h.generation == base + 1 && h.operation_id == op && h.request == request {
                return Ok(h);
            }
            bail!("unconfirmed write reconciled, retry with observed generation")
        }
        ensure!(
            old.generation == base && old.operation_id != op,
            "revision conflict"
        );
        let mut next = old.clone();
        next.generation += 1;
        next.bot = self.remote.bot.clone();
        next.operation_id = op.into();
        next.request = request;
        let changed = action.stage(&mut tx, &old, &mut next).await?;
        if changed {
            crate::queue::scheduler::index(&mut tx, &next.epoch).await?;
        }
        ensure!(!next.epoch.is_empty(), "missing initial import");
        sqlx::query("INSERT INTO outbox VALUES(1,?,?)")
            .bind(base)
            .bind(serde_json::to_string(&next)?)
            .execute(&mut *tx)
            .await?;
        fault.boundary(Fault::PreSql);
        tx.commit().await?;
        fault.boundary(Fault::PostSql);
        ensure!(fault != Fault::Outage, "remote unavailable");
        if changed {
            // Sweep before publishing. A stale writer can only remove chunks
            // strictly older than its observed head, excluding its live epoch.
            self.remote.sweep(&old).await?;
            next.parts = self
                .remote
                .write(
                    &self.local.readers,
                    &next,
                    &old,
                    matches!(
                        action,
                        crate::queue::mutations::Action::Import { .. }
                            | crate::queue::mutations::Action::ReplaceStore { .. }
                            | crate::queue::mutations::Action::UserAccess { .. }
                    ),
                )
                .await?;
        }
        fault.boundary(Fault::PostChunks);
        self.remote
            .cas(base, &next, fault == Fault::LostReply)
            .await?;
        fault.boundary(Fault::PostCas);
        let mut tx = self.local.writer.begin_with("BEGIN IMMEDIATE").await?;
        ensure!(wal::head(&mut tx).await? == old, "local head changed");
        wal::publish(&mut tx, &next).await?;
        tx.commit().await?;
        Ok(next)
    }
}
pub async fn copy_epoch(
    db: &mut SqliteConnection,
    old: &Manifest,
    new: &mut Manifest,
) -> Result<()> {
    new.epoch = ObjectId::new().to_hex();
    sqlx::query(
        "INSERT INTO records SELECT ?,bucket,store,key,pos,value FROM records WHERE epoch=?",
    )
    .bind(&new.epoch)
    .bind(&old.epoch)
    .execute(db)
    .await?;
    Ok(())
}
pub fn hex(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}
