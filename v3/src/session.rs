//! One private file per bot, local to the node. Never include in UI backups.
type Result<T> = std::result::Result<T, SessionError>;
#[derive(Debug)]
pub struct SessionError;
impl std::fmt::Display for SessionError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("session storage failure")
    }
}
impl std::error::Error for SessionError {}
macro_rules! from_error {
    ($ty:ty) => {
        impl From<$ty> for SessionError {
            fn from(_: $ty) -> Self {
                Self
            }
        }
    };
}
from_error!(std::io::Error);
from_error!(sqlx::Error);
from_error!(serde_json::Error);
macro_rules! ensure {
    ($cond:expr $(,$msg:literal)?) => {
        if !$cond {
            return Err(SessionError);
        }
    };
}
use grammers_session::{
    BoxFuture, Session, SessionData,
    types::{ChannelState, DcOption, PeerId, PeerInfo, UpdateState, UpdatesState},
};
use sqlx::{
    SqlitePool,
    sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions, SqliteSynchronous},
};
use std::{
    collections::HashMap,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::Path,
    sync::{
        RwLock,
        atomic::{AtomicI32, Ordering},
    },
};
type Op<'a, T> = BoxFuture<'a, Result<T>>;
pub struct BotSession {
    pub(crate) db: SqlitePool,
    home: AtomicI32,
    options: RwLock<HashMap<i32, DcOption>>,
    writer: tokio::sync::Mutex<()>,
}
impl BotSession {
    pub async fn open(path: &Path) -> Result<Self> {
        let f = std::fs::OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(path)?;
        ensure!(
            f.metadata()?.mode() & 0o077 == 0 && f.metadata()?.is_file(),
            "private session required"
        );
        let db = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(
                SqliteConnectOptions::new()
                    .filename(path)
                    .journal_mode(SqliteJournalMode::Wal)
                    .synchronous(SqliteSynchronous::Full),
            )
            .await?;
        sqlx::query("CREATE TABLE IF NOT EXISTS tg(k TEXT PRIMARY KEY,v BLOB NOT NULL)")
            .execute(&db)
            .await?;
        let mut data = SessionData::default();
        for (k, v) in sqlx::query_as::<_, (String, Vec<u8>)>(
            "SELECT k,v FROM tg WHERE k='home' OR k LIKE 'dc:%' LIMIT 66",
        )
        .fetch_all(&db)
        .await?
        {
            if k == "home" {
                data.home_dc = serde_json::from_slice(&v)?;
            } else {
                let opt: DcOption = serde_json::from_slice(&v)?;
                data.dc_options.insert(opt.id, opt);
            }
        }
        ensure!(data.dc_options.len() <= 64);
        Ok(Self {
            db,
            home: data.home_dc.into(),
            options: RwLock::new(data.dc_options),
            writer: Default::default(),
        })
    }
    async fn put(&self, k: &str, v: impl serde::Serialize) -> Result<()> {
        let bytes = serde_json::to_vec(&v)?;
        ensure!(bytes.len() <= 2 << 20);
        sqlx::query("INSERT OR REPLACE INTO tg(k,v) VALUES(?,?)")
            .bind(k)
            .bind(bytes)
            .execute(&self.db)
            .await?;
        Ok(())
    }
    async fn get<T: serde::de::DeserializeOwned>(&self, k: &str) -> Result<Option<T>> {
        let b: Option<Vec<u8>> = sqlx::query_scalar("SELECT v FROM tg WHERE k=?")
            .bind(k)
            .fetch_optional(&self.db)
            .await?;
        Ok(b.map(|v| serde_json::from_slice(&v)).transpose()?)
    }
    pub async fn checkpoint(&self) -> Result<()> {
        let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
            .fetch_one(&self.db)
            .await?;
        ensure!(busy == 0);
        Ok(())
    }
}
impl Session for BotSession {
    type Error = SessionError;
    fn home_dc_id(&self) -> Result<i32> {
        Ok(self.home.load(Ordering::Acquire))
    }
    fn set_home_dc_id(&self, id: i32) -> Op<'_, ()> {
        Box::pin(async move {
            let _guard = self.writer.lock().await;
            self.put("home", id).await?;
            self.home.store(id, Ordering::Release);
            Ok(())
        })
    }
    fn dc_option(&self, id: i32) -> Result<Option<DcOption>> {
        Ok(self.options.read().unwrap().get(&id).cloned())
    }
    fn set_dc_option(&self, option: &DcOption) -> Op<'_, ()> {
        let o = option.clone();
        Box::pin(async move {
            let _guard = self.writer.lock().await;
            ensure!(self.dc_option(o.id)?.is_some() || self.options.read().unwrap().len() < 64);
            self.put(&format!("dc:{}", o.id), &o).await?;
            self.options.write().unwrap().insert(o.id, o);
            Ok(())
        })
    }
    fn peer(&self, id: PeerId) -> Op<'_, Option<PeerInfo>> {
        Box::pin(async move {
            match id.bot_api_dialog_id() {
                Some(i) => self.get(&format!("peer:{i}")).await,
                None => self.get("self").await,
            }
        })
    }
    fn cache_peer(&self, p: PeerInfo) -> Op<'_, ()> {
        Box::pin(async move {
            let _guard = self.writer.lock().await;
            let mut merged = self.peer(p.id()).await?.unwrap_or_else(|| p.clone());
            merged.extend_info(&p);
            let key = format!("peer:{}", p.id().bot_api_dialog_id().ok_or(SessionError)?);
            let mut tx = self.db.begin().await?;
            let bytes = serde_json::to_vec(&merged)?;
            sqlx::query("INSERT OR REPLACE INTO tg VALUES(?,?)")
                .bind(key)
                .bind(&bytes)
                .execute(&mut *tx)
                .await?;
            if matches!(
                merged,
                PeerInfo::User {
                    is_self: Some(true),
                    ..
                }
            ) {
                sqlx::query("INSERT OR REPLACE INTO tg VALUES('self',?)")
                    .bind(bytes)
                    .execute(&mut *tx)
                    .await?;
            }
            tx.commit().await?;
            Ok(())
        })
    }
    fn updates_state(&self) -> Op<'_, UpdatesState> {
        Box::pin(async move { Ok(self.get("updates").await?.unwrap_or_default()) })
    }
    fn set_update_state(&self, u: UpdateState) -> Op<'_, ()> {
        Box::pin(async move {
            let _guard = self.writer.lock().await;
            let mut a = self.updates_state().await?;
            match u {
                UpdateState::All(v) => a = v,
                UpdateState::Primary { pts, date, seq } => {
                    a.pts = pts;
                    a.date = date;
                    a.seq = seq
                }
                UpdateState::Secondary { qts } => a.qts = qts,
                UpdateState::Channel { id, pts } => {
                    a.channels.retain(|c| c.id != id);
                    a.channels.push(ChannelState { id, pts })
                }
            }
            ensure!(a.channels.len() <= 32768);
            self.put("updates", a).await
        })
    }
}
#[tokio::test]
async fn reopen() -> Result<()> {
    let temp = tempfile::tempdir()?;
    let file = temp.path().join("bot.sqlite");
    let s = BotSession::open(&file).await?;
    s.set_home_dc_id(4).await?;
    let mut opt = s.dc_option(4)?.unwrap();
    opt.auth_key = Some([7; 256]);
    s.set_dc_option(&opt).await?;
    let p = PeerInfo::Chat { id: 55 };
    s.cache_peer(p.clone()).await?;
    s.cache_peer(PeerInfo::User {
        id: 8,
        auth: None,
        is_self: Some(true),
        bot: Some(true),
    })
    .await?;
    s.set_update_state(UpdateState::Channel { id: 42, pts: 12 })
        .await?;
    s.db.close().await;
    let t = BotSession::open(&file).await?;
    assert_eq!(t.home_dc_id()?, 4);
    assert_eq!(
        t.peer(PeerId::self_user()).await?.unwrap().id(),
        PeerId::user(8).unwrap()
    );
    assert!(t.peer(p.id()).await?.is_some());
    assert!(t.dc_option(4)?.unwrap().auth_key == Some([7; 256]));
    assert_eq!(t.updates_state().await?.channels[0].pts, 12);
    t.checkpoint().await
}
