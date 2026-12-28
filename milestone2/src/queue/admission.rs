//! Admit one V2 entry plus optional metadata and batch in the same epoch.
use super::scheduler::{Control, int, plain};
use crate::storage::{Record, wal};
use anyhow::{Result, ensure};
use futures_util::TryStreamExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::{Row, SqliteConnection};

#[derive(Debug, Deserialize, Serialize)]
pub struct Entry {
    pub key: String,
    pub entry: String,
    pub metadata: Option<String>,
    pub batch: Option<String>,
}

impl Entry {
    pub async fn insert(
        &self,
        c: &mut SqliteConnection,
        epoch: &str,
        ctrl: &Control,
    ) -> Result<()> {
        let fields = plain(&serde_json::from_str(&self.entry)?);
        ensure!(
            fields.as_array().is_some_and(|v| v.len() >= 2),
            "invalid entry"
        );
        let mut priority = 1;
        if let Some(v) = &self.metadata {
            let m: Value = serde_json::from_str(v)?;
            ensure!(m[0] == "dict", "invalid metadata");
            priority = int(&plain(&m)["priority"], 1);
        }
        if let Some(v) = &self.batch {
            let b: Value = serde_json::from_str(v)?;
            ensure!(
                b[1].as_array().is_some_and(|v| v.len() >= 2),
                "invalid batch"
            );
        }
        let mut pos = 0;
        // Match the V2 protected prefix, even if an upload owns a later slot.
        let mut lower = None;
        {
            let mut rows=sqlx::query("SELECT q.key,q.pos,m.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.store='queue_meta' AND q.key=m.key WHERE q.epoch=? AND q.store='queue' ORDER BY q.pos").bind(epoch).fetch(&mut *c);
            while let Some(r) = rows.try_next().await? {
                let key: &str = r.get(0);
                let i: i64 = r.get(1);
                if pos == 0 || ctrl.owns(key) {
                    lower = None;
                } else if priority > 0 && lower.is_none() {
                    let meta = plain(&serde_json::from_str(
                        r.get::<Option<&str>, _>(2).unwrap_or("null"),
                    )?);
                    if int(&meta["priority"], 1) < priority {
                        lower = Some(i)
                    }
                }
                pos = i
                    .checked_add(1)
                    .ok_or_else(|| anyhow::anyhow!("ordinal overflow"))?;
            }
        }
        if let Some(i) = lower {
            sqlx::query("UPDATE records SET pos=-pos-1 WHERE epoch=? AND store='queue' AND pos>=?")
                .bind(epoch)
                .bind(i)
                .execute(&mut *c)
                .await?;
            sqlx::query("UPDATE records SET pos=-pos WHERE epoch=? AND store='queue' AND pos<0")
                .bind(epoch)
                .execute(&mut *c)
                .await?;
            pos = i;
        }
        let mut batch = vec![Record {
            key: self.key.clone(),
            value: self.entry.clone(),
            pos,
            store: "queue".into(),
        }];
        for (store, value) in [("queue_meta", &self.metadata), ("batches", &self.batch)] {
            if let Some(v) = value {
                let pos = sqlx::query_scalar(
                    "SELECT coalesce(max(pos)+1,0) FROM records WHERE epoch=? AND store=?",
                )
                .bind(epoch)
                .bind(store)
                .fetch_one(&mut *c)
                .await?;
                batch.push(Record {
                    key: self.key.clone(),
                    value: v.clone(),
                    store: store.into(),
                    pos,
                });
            }
        }
        wal::insert(c, epoch, &mut batch).await
    }
}
