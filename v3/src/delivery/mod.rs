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
    TurboNamed(&'a str, &'a str),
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
    TurboNamed(String),
}

#[derive(serde::Serialize, serde::Deserialize)]
struct StoredReceipt {
    target: Target,
    receipt: Receipt,
}

fn destination(d: Destination<'_>) -> Result<(&'static str, Target)> {
    let (channel, target) = match d {
        Destination::Telegram(peer) => (
            "telegram",
            Target::Telegram(
                peer.id
                    .bot_api_dialog_id()
                    .ok_or_else(|| anyhow::anyhow!("invalid delivery peer"))?,
            ),
        ),
        Destination::TurboNamed(_, name) => ("turbo", Target::TurboNamed(name.to_owned())),
        Destination::Turbo(_, folder) => ("turbo", Target::Turbo(folder)),
    };
    Ok((channel, target))
}
pub struct Coordinator<'a, T> {
    pub transport: &'a T,
    pub store: &'a BotSession,
}
impl<T: Transport> Coordinator<'_, T> {
    // A cancelled HTTP/RPC request can have reached its destination. Only an
    // explicit provider check may authorize another attempt in this case.
    pub async fn reconcile(
        &self,
        job: &str,
        d: Destination<'_>,
        confirmed: Option<Receipt>,
    ) -> Result<()> {
        let (channel, target) = destination(d)?;
        let pending = format!("uncertain:{}", serde_json::to_string(&target)?);
        let db = &self.store.db;
        let result = if let Some(receipt) = confirmed {
            ensure!(
                matches!((&target,&receipt),(Target::Telegram(_),Receipt::Telegram{message}) if *message>0)
                    || matches!((&target,&receipt),(Target::Turbo(_)|Target::TurboNamed(_),Receipt::Turbo(r)) if !r.video_id.is_empty())
            );
            let value = serde_json::to_string(&StoredReceipt { target, receipt })?;
            sqlx::query("UPDATE receipts SET receipt=? WHERE job=? AND dest=? AND receipt=?")
                .bind(value)
                .bind(job)
                .bind(channel)
                .bind(pending)
                .execute(db)
                .await?
        } else {
            sqlx::query("DELETE FROM receipts WHERE job=? AND dest=? AND receipt=?")
                .bind(job)
                .bind(channel)
                .bind(pending)
                .execute(db)
                .await?
        };
        ensure!(
            result.rows_affected() == 1,
            "no matching uncertain delivery"
        );
        Ok(())
    }

    async fn once(
        &self,
        job: &str,
        path: &Path,
        d: Destination<'_>,
        stop: &CancellationToken,
    ) -> Result<Receipt> {
        let (channel, target) = destination(d)?;
        let uncertain = format!("uncertain:{}", serde_json::to_string(&target)?);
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
            let result = tokio::select! {biased;r=async{
            match d{
            Destination::Telegram(peer)=>self.transport.call(Request::File(peer,path.to_owned())).await.map(|message|Receipt::Telegram{message}),
            Destination::TurboNamed(key,name)=>turbo::upload_to(key,path,Some(name)).await.map(Receipt::Turbo),
            Destination::Turbo(key,folder)=>turbo::upload_receipt(key,path,folder).await.map(Receipt::Turbo)
            }}=>r,_=stop.cancelled()=>{
            sqlx::query("UPDATE receipts SET receipt=? WHERE job=? AND dest=? AND receipt IS NULL").bind(&uncertain).bind(job).bind(channel).execute(db).await?;
            anyhow::bail!("cancelled, reconcile receipt")
            }};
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
                        tokio::select! {_=stop.cancelled()=>{
                        sqlx::query("DELETE FROM receipts WHERE job=? AND dest=? AND receipt IS NULL").bind(job).bind(channel).execute(db).await?;
                        anyhow::bail!("cancelled")},_=tokio::time::sleep(Duration::from_secs(wait.0<<i))=>{}}
                    } else {
                        if e.is::<turbo::Retry>() {
                            sqlx::query(
                                "DELETE FROM receipts WHERE job=? AND dest=? AND receipt IS NULL",
                            )
                            .bind(job)
                            .bind(channel)
                            .execute(db)
                            .await?;
                        } else {
                            sqlx::query("UPDATE receipts SET receipt=? WHERE job=? AND dest=? AND receipt IS NULL").bind(&uncertain).bind(job).bind(channel).execute(db).await?;
                        }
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
            ensure!(destination(*a)?.0 != destination(*b)?.0);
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
    #[tokio::test]
    async fn cancelled_rpc_requires_target_specific_reconciliation() -> Result<()> {
        struct Slow(CancellationToken);
        impl Transport for Slow {
            async fn call(&self, _: Request) -> Result<i32> {
                self.0.cancel();
                std::future::pending().await
            }
        }
        let dir = tempfile::tempdir()?;
        let store = BotSession::open(&dir.path().join("session")).await?;
        let stop = CancellationToken::new();
        let transport = Slow(stop.clone());
        let c = Coordinator {
            store: &store,
            transport: &transport,
        };
        let d = Destination::Telegram(
            grammers_session::types::PeerId::user(42)
                .unwrap()
                .to_ambient_ref(),
        );
        for job in ["absent", "accepted"] {
            let token = CancellationToken::new();
            let slow = Slow(token.clone());
            let attempt = Coordinator {
                store: &store,
                transport: &slow,
            };
            assert!(attempt.once(job, dir.path(), d, &token).await.is_err());
            assert!(
                c.reconcile(job, Destination::Turbo("fixture", None), None)
                    .await
                    .is_err()
            );
            c.reconcile(
                job,
                d,
                (job == "accepted").then_some(Receipt::Telegram { message: 45 }),
            )
            .await?;
        }
        let fake = Fake(0.into());
        let sender = Coordinator {
            store: &store,
            transport: &fake,
        };
        assert_eq!(
            sender.once("accepted", dir.path(), d, &stop).await?,
            Receipt::Telegram { message: 45 }
        );
        assert_eq!(
            sender.once("absent", dir.path(), d, &stop).await?,
            Receipt::Telegram { message: 33 }
        );
        assert_eq!(fake.0.load(Ordering::Relaxed), 1);
        Ok(())
    }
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
