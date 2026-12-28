use super::*;
use futures_util::TryStreamExt;
use sqlx::{
    QueryBuilder, Row, Sqlite, SqlitePool,
    sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions, SqliteSynchronous},
};
use std::os::unix::fs::OpenOptionsExt;
use std::{
    fs::File,
    io::{BufRead, BufReader, BufWriter, Write},
    path::Path,
};

pub const MAX_ROW: usize = 16 * 1024 * 1024;
pub struct Wal {
    _lock: File,
    pub writer: SqlitePool,
    pub readers: SqlitePool,
}
impl Wal {
    pub async fn open(file: &Path) -> Result<Self> {
        let lock = File::options()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(file)?;
        lock.try_lock()?;
        if lock.metadata()?.len() != 0 {
            let probe = SqlitePoolOptions::new()
                .max_connections(1)
                .connect_with(SqliteConnectOptions::new().filename(file).read_only(true))
                .await?;
            let id: i64 = sqlx::query_scalar("PRAGMA application_id")
                .fetch_one(&probe)
                .await?;
            ensure!(id == 0x454e4333, "not a V3 database");
            probe.close().await;
        }
        let opts = SqliteConnectOptions::new()
            .filename(file)
            .create_if_missing(true)
            .journal_mode(SqliteJournalMode::Wal)
            .synchronous(SqliteSynchronous::Full)
            .pragma("cache_size", "-1536")
            .pragma("mmap_size", "0")
            .pragma("wal_autocheckpoint", "256")
            .pragma("temp_store", "FILE")
            .statement_cache_capacity(32);
        let writer = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(opts.clone())
            .await?;
        sqlx::raw_sql(include_str!("schema.sql"))
            .execute(&writer)
            .await?;
        let readers = SqlitePoolOptions::new()
            .min_connections(2)
            .max_connections(2)
            .connect_with(opts.pragma("query_only", "ON"))
            .await?;
        Ok(Self {
            _lock: lock,
            writer,
            readers,
        })
    }
    pub async fn current(&self) -> Result<Manifest> {
        let mut c = self.readers.acquire().await?;
        head(&mut c).await
    }
    pub async fn export(&self, path: &Path) -> Result<()> {
        let mut tx = self.readers.begin().await?;
        let h = head(&mut tx).await?;
        ensure!(h.generation > 0, "unhydrated");
        let mut out = BufWriter::new(
            File::options()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(path)?,
        );
        let mut rows =
            sqlx::query("SELECT store,key,pos,value FROM records WHERE epoch=? ORDER BY store,pos")
                .bind(h.epoch)
                .fetch(&mut *tx);
        while let Some(r) = rows.try_next().await? {
            serde_json::to_writer(&mut out, &record(r))?;
            out.write_all(b"\n")?;
        }
        out.flush()?;
        out.get_ref().sync_all()?;
        Ok(())
    }
}
pub fn record(r: sqlx::sqlite::SqliteRow) -> Record {
    Record {
        store: r.get(0),
        key: r.get(1),
        pos: r.get(2),
        value: r.get(3),
    }
}
pub async fn head(c: &mut SqliteConnection) -> Result<Manifest> {
    let s: Option<String> = sqlx::query_scalar("SELECT body FROM head WHERE id=1")
        .fetch_optional(c)
        .await?;
    Ok(if let Some(v) = s {
        serde_json::from_str(&v)?
    } else {
        Manifest::default()
    })
}
pub async fn publish(c: &mut SqliteConnection, h: &Manifest) -> Result<()> {
    let previous = head(c).await?;
    sqlx::query("INSERT OR REPLACE INTO head VALUES(1,?)")
        .bind(serde_json::to_string(h)?)
        .execute(&mut *c)
        .await?;
    sqlx::query("DELETE FROM outbox").execute(&mut *c).await?;
    if previous.epoch == h.epoch {
        return Ok(());
    }
    sqlx::query("DELETE FROM cooldown WHERE epoch<>?")
        .bind(&h.epoch)
        .execute(&mut *c)
        .await?;
    sqlx::query("DELETE FROM records WHERE epoch<>? AND epoch NOT IN (SELECT epoch FROM undo)")
        .bind(&h.epoch)
        .execute(&mut *c)
        .await?;
    sqlx::query("DELETE FROM jobs WHERE epoch<>?")
        .bind(&h.epoch)
        .execute(c)
        .await?;
    Ok(())
}
pub async fn insert(c: &mut SqliteConnection, epoch: &str, batch: &mut Vec<Record>) -> Result<()> {
    if batch.is_empty() {
        return Ok(());
    }
    for r in batch.iter() {
        collection(&r.store)?;
        ensure!(
            r.pos >= 0 && r.key.len() <= 2048 && r.value.len() <= MAX_ROW,
            "invalid record"
        );
        let k: serde_json::Value = serde_json::from_str(&r.key)?;
        if matches!(r.store.as_str(), "queue" | "batches" | "queue_meta") {
            ensure!(
                k[0] == "tuple"
                    && k[1].as_array().is_some_and(|v| v.len() == 2
                        && v.iter()
                            .all(|x| x.is_i64() || x.as_str().is_some_and(|s| !s.is_empty()))),
                "invalid composite key"
            );
        } else {
            ensure!(r.key == "null" && r.pos == 0, "invalid singleton")
        }
    }
    let mut q = QueryBuilder::<Sqlite>::new("INSERT INTO records ");
    q.push_values(batch.iter(), |mut b, r| {
        b.push_bind(epoch)
            .push_bind(collection(&r.store).unwrap())
            .push_bind(&r.store)
            .push_bind(&r.key)
            .push_bind(r.pos)
            .push_bind(&r.value);
    });
    q.build().persistent(false).execute(c).await?;
    batch.clear();
    Ok(())
}
pub async fn load(
    c: &mut SqliteConnection,
    epoch: &str,
    path: &Path,
    expected: &str,
) -> Result<()> {
    use std::io::Read;
    let mut f = BufReader::new(File::open(path)?);
    let mut digest = Sha256::new();
    let mut batch = Vec::with_capacity(128);
    let mut bytes = 0;
    loop {
        let mut line = Vec::new();
        if f.by_ref()
            .take((MAX_ROW + 1) as u64)
            .read_until(b'\n', &mut line)?
            == 0
        {
            break;
        }
        ensure!(line.len() <= MAX_ROW, "record exceeds limit");
        digest.update(&line);
        bytes += line.len();
        batch.push(serde_json::from_slice(&line)?);
        if batch.len() >= 128 || bytes >= 1024 * 1024 {
            insert(c, epoch, &mut batch).await?;
            bytes = 0;
        }
    }
    ensure!(
        format!("{:x}", digest.finalize()) == expected,
        "import changed"
    );
    insert(c, epoch, &mut batch).await
}
