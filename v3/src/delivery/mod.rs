pub mod turbo;
use crate::{
    session::BotSession,
    telegram::{Request, Transport},
};
use anyhow::{Result, ensure};
use grammers_session::types::PeerRef;
use std::{path::Path, time::Duration};
use tokio_util::sync::CancellationToken;
#[derive(Clone, Copy)]
pub enum Destination<'a> {
    Telegram(PeerRef),
    Turbo(&'a str, Option<u64>),
}
#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
pub enum Receipt {
    Telegram { message: i32 },
    Turbo(turbo::Receipt),
}
impl Receipt {
    fn id(self) -> String {
        match self {
            Self::Telegram { message } => message.to_string(),
            Self::Turbo(receipt) => receipt.video_id,
        }
    }
}

#[derive(Debug, PartialEq, serde::Serialize, serde::Deserialize)]
enum Target {
    Telegram(i64),
    Turbo(Option<u64>),
}

#[derive(serde::Serialize, serde::Deserialize)]
struct StoredReceipt {
    target: Target,
    receipt: Receipt,
}

pub struct Coordinator<'a, T> {
    pub transport: &'a T,
    pub store: &'a BotSession,
}
impl<T: Transport> Coordinator<'_, T> {
    async fn once(
        &self,
        job: &str,
        path: &Path,
        d: Destination<'_>,
        stop: &CancellationToken,
    ) -> Result<Receipt> {
        let (channel, target) = match d {
            Destination::Telegram(peer) => (
                "telegram",
                Target::Telegram(
                    peer.id
                        .bot_api_dialog_id()
                        .ok_or_else(|| anyhow::anyhow!("invalid delivery peer"))?,
                ),
            ),
            Destination::Turbo(_, folder) => ("turbo", Target::Turbo(folder)),
        };
        let db = &self.store.db;
        sqlx::query("CREATE TABLE IF NOT EXISTS receipts(job TEXT,dest TEXT,receipt TEXT,PRIMARY KEY(job,dest))").execute(db).await?;
        ensure!(!stop.is_cancelled(), "cancelled");
        let lease = sqlx::query("INSERT OR IGNORE INTO receipts VALUES(?,?,NULL)")
            .bind(job)
            .bind(channel)
            .execute(db)
            .await?;
        if lease.rows_affected() == 0 {
            let previous: Option<String> =
                sqlx::query_scalar("SELECT receipt FROM receipts WHERE job=? AND dest=?")
                    .bind(job)
                    .bind(channel)
                    .fetch_one(db)
                    .await?;
            let stored =
                previous.ok_or_else(|| anyhow::anyhow!("in flight or uncertain receipt"))?;
            let known: StoredReceipt = serde_json::from_str(&stored).map_err(|_| {
                anyhow::anyhow!("legacy delivery receipt requires target reconciliation")
            })?;
            ensure!(known.target == target, "delivery target changed");
            return Ok(known.receipt);
        }
        for i in 0..3 {
            let result = tokio::select! {biased;_=stop.cancelled()=>anyhow::bail!("cancelled, reconcile receipt"),r=async{
            match d{
            Destination::Telegram(peer)=>self.transport.call(Request::File(peer,path.to_owned())).await.map(|message|Receipt::Telegram{message}),
            Destination::Turbo(key,folder)=>turbo::upload_receipt(key,path,folder).await.map(Receipt::Turbo)
            }}=>r};
            match result {
                Ok(receipt) => {
                    let stored = serde_json::to_string(&StoredReceipt {
                        target,
                        receipt: receipt.clone(),
                    })?;
                    sqlx::query("UPDATE receipts SET receipt=? WHERE job=? AND dest=?")
                        .bind(&stored)
                        .bind(job)
                        .bind(channel)
                        .execute(db)
                        .await?;
                    return Ok(receipt);
                }
                Err(e) => {
                    if let Some(wait) = e.downcast_ref::<turbo::Retry>()
                        && i < 2
                    {
                        tokio::select! {_=stop.cancelled()=>anyhow::bail!("cancelled"),_=tokio::time::sleep(Duration::from_secs(wait.0<<i))=>{}}
                    } else {
                        return Err(e);
                    }
                }
            }
        }
        anyhow::bail!("exhausted")
    }
    pub async fn send(
        &self,
        job: &str,
        path: &Path,
        targets: &[Destination<'_>],
        stop: &CancellationToken,
    ) -> Result<Vec<Result<String>>> {
        Ok(self
            .send_receipts(job, path, targets, stop)
            .await?
            .into_iter()
            .map(|receipt| receipt.map(Receipt::id))
            .collect())
    }

    pub async fn send_receipts(
        &self,
        job: &str,
        path: &Path,
        targets: &[Destination<'_>],
        stop: &CancellationToken,
    ) -> Result<Vec<Result<Receipt>>> {
        ensure!(!job.is_empty() && job.len() <= 128 && (1..=2).contains(&targets.len()));
        if let [a, b] = targets {
            ensure!(std::mem::discriminant(a) != std::mem::discriminant(b));
            let (x, y) = tokio::join!(
                self.once(job, path, *a, stop),
                self.once(job, path, *b, stop)
            );
            Ok(vec![x, y])
        } else {
            Ok(vec![self.once(job, path, targets[0], stop).await])
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};
    struct Fake(AtomicU32);
    impl Transport for Fake {
        async fn call(&self, _: Request) -> Result<i32> {
            self.0.fetch_add(1, Ordering::Relaxed);
            Ok(33)
        }
    }
    #[tokio::test]
    async fn idempotent_and_cancel() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let s = BotSession::open(&dir.path().join("test")).await?;
        let transport = Fake(0.into());
        let c = Coordinator {
            store: &s,
            transport: &transport,
        };
        let token = CancellationToken::new();
        let d = Destination::Telegram(
            grammers_session::types::PeerId::user(42)
                .unwrap()
                .to_ambient_ref(),
        );
        for _ in 0..2 {
            assert_eq!(
                c.send("one", dir.path(), &[d], &token).await?.remove(0)?,
                "33"
            )
        }
        let wrong_target = Destination::Telegram(
            grammers_session::types::PeerId::user(43)
                .unwrap()
                .to_ambient_ref(),
        );
        assert!(
            c.send_receipts("one", dir.path(), &[wrong_target], &token)
                .await?[0]
                .is_err()
        );
        assert_eq!(
            c.send_receipts("one", dir.path(), &[d], &token)
                .await?
                .remove(0)?,
            Receipt::Telegram { message: 33 }
        );
        token.cancel();
        assert!(
            c.send(
                "two",
                dir.path(),
                &[d, Destination::Turbo("", None)],
                &token
            )
            .await?
            .iter()
            .all(Result::is_err)
        );
        assert_eq!(transport.0.load(Ordering::Relaxed), 1);
        Ok(())
    }
}
