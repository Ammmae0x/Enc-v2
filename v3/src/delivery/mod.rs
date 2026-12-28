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
    ) -> Result<String> {
        let channel = match d {
            Destination::Telegram(_) => "telegram",
            Destination::Turbo(..) => "turbo",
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
            return previous.ok_or_else(|| anyhow::anyhow!("in flight or uncertain receipt"));
        }
        for i in 0..3 {
            let result = tokio::select! {biased;_=stop.cancelled()=>anyhow::bail!("cancelled, reconcile receipt"),r=async{
            match d{
            Destination::Telegram(peer)=>self.transport.call(Request::File(peer,path.to_owned())).await.map(|i|i.to_string()),
            Destination::Turbo(key,folder)=>turbo::upload(key,path,folder).await
            }}=>r};
            match result {
                Ok(id) => {
                    sqlx::query("UPDATE receipts SET receipt=? WHERE job=? AND dest=?")
                        .bind(&id)
                        .bind(job)
                        .bind(channel)
                        .execute(db)
                        .await?;
                    return Ok(id);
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
