use anyhow::{Context, Result, ensure};
use enc_state::{
    queue::mutations::Action,
    storage::{Fault, State, hex, mongo::Mongo, wal::Wal},
};
use enc_v3::{
    ops::{mutate, snapshot},
    process::Group,
    projection::digest,
    queue_admin::QueueAdmin,
    session::BotSession,
    telegram::{Request, Telegram, Transport},
    web::{self, Access, Web},
};
use grammers_session::types::PeerId;
use std::{
    path::Path,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{
    net::TcpListener,
    signal::unix::{SignalKind, signal},
    sync::mpsc,
};

pub struct Config {
    api: i32,
    hash: String,
    token: String,
    id: i64,
    pub owner: i64,
    auth: Vec<i64>,
    suffix: String,
    uri: String,
    database: String,
    origin: String,
    port: u16,
    secret: Option<String>,
    pub telegram: bool,
    pub turbo: Option<String>,
    pub folder: Option<u64>,
    pub folder_name: Option<String>,
    pub mode: enc_state::queue::scheduler::Mode,
}
impl Config {
    pub fn load(read: impl Fn(&str) -> Option<String>) -> Result<Self, &'static str> {
        let get = |names: &[&str]| {
            names.iter().find_map(|name| {
                read(name)
                    .map(|s| s.trim().to_owned())
                    .filter(|s| !s.is_empty())
            })
        };
        let token = get(&["BOT_TOKEN"]).ok_or("BOT_TOKEN")?;
        let id = token
            .split_once(':')
            .filter(|(_, s)| !s.is_empty())
            .and_then(|(id, _)| id.parse().ok())
            .filter(|id| *id > 0)
            .ok_or("BOT_TOKEN")?;
        let api = get(&["API_ID", "APP_ID"])
            .and_then(|s| s.parse().ok())
            .filter(|id| *id > 0)
            .ok_or("API_ID")?;
        let hash = get(&["API_HASH"]).ok_or("API_HASH")?;
        let owner = get(&["OWNER_ID", "OWNER"])
            .and_then(|s| s.split_whitespace().next()?.parse().ok())
            .filter(|id| *id > 0)
            .ok_or("OWNER_ID")?;
        let auth = get(&["AUTH_CHATS", "TEMP_USERS"])
            .unwrap_or_default()
            .split([',', ' ', '\n', '\t'])
            .filter(|v| !v.is_empty())
            .map(|s| s.parse().map_err(|_| "AUTH_CHATS"))
            .collect::<Result<Vec<i64>, _>>()?;
        if auth.len() > 1024 || auth.contains(&0) {
            return Err("AUTH_CHATS");
        }
        let uri = get(&["DATABASE_URL", "MONGO_URL", "MONGODB_URI"])
            .filter(|s| s.starts_with("mongodb+srv://") || s.starts_with("mongodb://"))
            .ok_or("DATABASE_URL/MONGO_URL/MONGODB_URI")?;
        let port = get(&["PORT", "WEB_DASHBOARD_PORT"])
            .unwrap_or("8080".into())
            .parse::<u16>()
            .ok()
            .filter(|p| *p > 0)
            .ok_or("PORT")?;
        let raw = get(&["WEB_ORIGIN", "WEB_DASHBOARD_URL"])
            .or_else(|| get(&["RAILWAY_PUBLIC_DOMAIN"]).map(|d| format!("https://{d}")))
            .ok_or("WEB_ORIGIN/RAILWAY_PUBLIC_DOMAIN")?;
        let u = url::Url::parse(&raw).map_err(|_| "WEB_ORIGIN")?;
        if u.scheme() != "https"
            || !u.username().is_empty()
            || u.password().is_some()
            || u.query().is_some()
            || u.fragment().is_some()
        {
            return Err("WEB_ORIGIN");
        }
        // V2 authenticates any nonempty, trimmed dashboard token. Never
        // synthesize a fallback credential when no token is configured.
        let secret = get(&["WEB_DASHBOARD_TOKEN"])
            .or_else(|| get(&["WEB_SECRET"]).filter(|s| s.len() >= 32));
        let targets = get(&["UPLOAD_TARGETS", "UPLOAD_MODE"])
            .unwrap_or("telegram".into())
            .to_lowercase();
        let (mut telegram, mut turbo) = (false, None);
        for target in targets.split([',', ' ']).filter(|s| !s.is_empty()) {
            match target {
                "telegram" => telegram = true,
                "turbo" | "both" => {
                    telegram |= target == "both";
                    turbo = Some(get(&["TURBO_API_KEY"]).ok_or("TURBO_API_KEY")?)
                }
                _ => return Err("UPLOAD_TARGETS"),
            }
        }
        if !telegram && turbo.is_none() {
            return Err("UPLOAD_TARGETS");
        }
        let (folder, folder_name) = if turbo.is_none() {
            (None, None)
        } else if let Some(id) = get(&["TURBO_FOLDER_ID"]) {
            (Some(id.parse().map_err(|_| "TURBO_FOLDER_ID")?), None)
        } else if let Some(name) = get(&["TURBO_FOLDER_NAME"]) {
            if name.len() > 255 || name.chars().any(char::is_control) {
                return Err("TURBO_FOLDER_NAME");
            }
            match name.parse() {
                Ok(id) => (Some(id), None),
                Err(_) => (None, Some(name)),
            }
        } else {
            (None, None)
        };
        use enc_state::queue::scheduler::Mode;
        let mode = match get(&["QUEUE_MODE", "QUEUE_SCHEDULER"])
            .unwrap_or_default()
            .to_lowercase()
            .as_str()
        {
            "sjf" => Mode::Sjf,
            "smart" | "smart_hybrid" | "smart-hybrid" => Mode::SmartHybrid,
            "fifo" | "" => Mode::Fifo,
            _ => return Err("QUEUE_MODE"),
        };
        Ok(Self {
            api,
            hash,
            token,
            id,
            owner,
            auth,
            uri,
            port,
            origin: u.origin().ascii_serialization(),
            secret,
            telegram,
            turbo,
            mode,
            folder,
            folder_name,
            database: get(&["DBNAME"]).unwrap_or("ENC".into()),
            suffix: get(&["CMD_SUFFIX"]).unwrap_or_default(),
        })
    }
}
async fn bootstrap(remote: Mongo, path: &Path) -> Result<State> {
    let init = if remote.head().await?.is_none() {
        let src = tempfile::tempdir()?;
        let file = src.path().join("import");
        if remote.export_legacy(src.path()).await? > 0 {
            let mut cmd = tokio::process::Command::new("python3");
            cmd.args(["-I", "milestone2/shadow.py", "mongo"])
                .arg(src.path())
                .arg(&file)
                .env_clear()
                .env("PATH", "/usr/local/bin:/usr/bin:/bin")
                .stderr(std::process::Stdio::null());
            ensure!(
                Group::spawn(&mut cmd, Duration::from_secs(30))?
                    .finish(false)
                    .await?
                    .success()
            );
        } else {
            std::fs::write(&file, [])?
        }
        let sha256 = hex(&std::fs::read(&file)?);
        Some((
            src,
            Action::Import {
                file,
                sha256,
                control: Default::default(),
            },
        ))
    } else {
        None
    };
    let mut db = State::open(Wal::open(path).await?, remote).await?;
    if let Some((_src, action)) = init {
        db.apply(0, "initial", &action, Fault::None).await?;
    } else if db.local.current().await?.generation == 0 {
        db.hydrate().await?;
    }
    Ok(db)
}
pub fn health(app: axum::Router) -> axum::Router {
    app.route("/health", axum::routing::get(|| async { "ok" }))
}
pub async fn serve(
    listener: TcpListener,
    web: web::Shared,
    closed: tokio::sync::oneshot::Receiver<()>,
) -> std::io::Result<()> {
    let app = health(web::app(web));
    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let _ = closed.await;
        })
        .await
}
fn rss_kib() -> Option<u64> {
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    status.lines().find_map(|line| {
        line.strip_prefix("VmRSS:")?
            .split_whitespace()
            .next()?
            .parse()
            .ok()
    })
}

pub async fn run(config: Config) -> Result<()> {
    let started = std::time::Instant::now();
    let mut term = signal(SignalKind::terminate())?;
    let mut interrupt = signal(SignalKind::interrupt())?;
    let cfg = Arc::new(config);
    let dir = std::env::temp_dir().join(format!("enc-v3-{}", cfg.id));
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&dir)?;
    let info = dir.symlink_metadata()?;
    ensure!(info.is_dir() && info.mode() & 0o077 == 0 && info.uid() == unsafe { libc::geteuid() });
    let workspace = tempfile::tempdir_in(&dir)?;
    let mongo = Mongo::connect_tls(&cfg.uri, &cfg.database, &format!("v3-{}", cfg.id))
        .await
        .map_err(|_|{eprintln!("Invalid TLS MongoDB configuration or DNS failure. Check DATABASE_URL, DBNAME and TLS options.");anyhow::anyhow!("database configuration")})?;
    eprintln!("hydrating queue");
    let mut db = bootstrap(mongo, &dir.join("state")).await?;
    let session = Arc::new(BotSession::open(&dir.join("session")).await?);
    let (mut client, quit, runner) = Telegram::new(session.clone(), cfg.api);
    let task = tokio::spawn(runner);
    eprintln!("starting Telegram");
    if client.call(Request::Check).await? == 0 {
        client
            .call(Request::Login {
                token: cfg.token.clone(),
                hash: cfg.hash.clone(),
            })
            .await?;
    }
    let name = client.identity(cfg.id).await?;
    let mut stream = client.stream().await?;
    let tg = Arc::new(client);
    let (updates, mut inbox) = mpsc::channel(16);
    let reader = tokio::spawn(async move {
        while let Ok(update) = stream.next().await {
            if updates.send(update).await.is_err() {
                break;
            }
        }
    });
    let effects = enc_v3::bot_effects::Effects::new(&cfg.suffix, &name, cfg.owner)
        .with_readers(cfg.auth.clone());
    let owner = PeerId::user(cfg.owner)
        .context("invalid owner")?
        .to_ambient_ref();
    let (codes, mut otp) = mpsc::channel(4);
    let (writer, mut writes) = mpsc::channel(8);
    let mut dashboard = Web::new(
        Access {
            origin: cfg.origin.clone(),
            keys: cfg
                .secret
                .iter()
                .map(|s| (digest(s), "owner".to_owned()))
                .collect(),
            bot: cfg.token.clone(),
            owner: cfg.owner as u64,
            codes,
        },
        snapshot(&db).await?,
    );
    dashboard.set_workspace(workspace.path());
    dashboard.set_queue_writer(writer);
    dashboard.set_telegram_media(tg.clone());
    let web = Arc::new(Mutex::new(dashboard));
    let mut admin = QueueAdmin::default();
    QueueAdmin::restore_settings(&db, &web)
        .await
        .map_err(|_| anyhow::anyhow!("invalid settings"))?;
    if let Some(key) = db.local.current().await?.control.active {
        mutate(&mut db, &web, Action::Release { key }).await?;
    }
    let listener = TcpListener::bind(("0.0.0.0", cfg.port)).await?;
    let (close, closed) = tokio::sync::oneshot::channel();
    let mut server = tokio::spawn(serve(listener, web.clone(), closed));
    let mut tick = tokio::time::interval(Duration::from_secs(2));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut jobs = super::jobs::Worker::new(tg.clone(), session.clone(), cfg);
    eprintln!("ready startup_ms={}", started.elapsed().as_millis());
    let memory = tokio::time::sleep(Duration::from_secs(60));
    tokio::pin!(memory);
    let mut sampled = false;
    let failed = loop {
        if admin.shutdown.is_some() {
            break admin.shutdown == Some(true);
        }
        tokio::select! {
            biased;
            _=term.recv()=>break false,
            _=interrupt.recv()=>break false,
            _=&mut server=>break true,
            _=&mut memory,if !sampled=>{
                sampled=true;
                if let Some(rss)=rss_kib(){eprintln!("daemon rss_kib={rss} worker_busy={}",jobs.busy())}
            }
            result=jobs.next(),if jobs.busy()=>{
                if jobs.advance(result,&mut db,&web,&mut admin).await.is_err(){break true}
            }
            Some(request)=writes.recv()=>{
                let result=match request.action{
                    web::QueueWrite::Managed(action)=>admin.run(&mut db,&web,action).await,
                    action=>enc_v3::ops::queue_write(&mut db,&web,action).await.map_err(|_|axum::http::StatusCode::SERVICE_UNAVAILABLE)
                };
                let _=request.reply.send(result);
            }
            Some((_,code))=otp.recv()=>{
                let _=tg.call(Request::Text(owner,format!("Dashboard login code: {code}"))).await;
            }
            _=tick.tick(),if !jobs.busy()=>{if jobs.start(&mut db,&web).await.is_err(){break true}},
            update=inbox.recv()=>{
                let Some(update)=update else{break true};
                if effects.update(&mut db,&web,&mut admin,tg.as_ref(),update).await.is_err(){eprintln!("update rejected")}
            }
        }
    };
    reader.abort();
    drop(writes);
    let _ = close.send(());
    jobs.stop().await;
    if !server.is_finished()
        && tokio::time::timeout(Duration::from_secs(3), &mut server)
            .await
            .is_err()
    {
        server.abort();
    }
    enc_v3::process::drain().await;
    quit();
    task.await?;
    session.checkpoint().await?;
    let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
        .fetch_one(&db.local.writer)
        .await?;
    ensure!(!failed && busy == 0);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn railway_aliases_and_safe_errors() {
        let mut env = std::collections::BTreeMap::from([
            ("BOT_TOKEN", "42:test"),
            ("APP_ID", "31"),
            ("API_HASH", "fixture"),
            ("OWNER", "100"),
            ("AUTH_CHATS", "42 -555"),
            ("MONGO_URL", "mongodb+srv://fixture.invalid"),
            ("RAILWAY_PUBLIC_DOMAIN", "test.invalid"),
            ("UPLOAD_MODE", "both"),
            ("TURBO_API_KEY", "fixture"),
        ]);
        let cfg = Config::load(|name| env.get(name).map(|v| v.to_string())).unwrap();
        assert_eq!(cfg.origin, "https://test.invalid");
        assert_eq!(cfg.port, 8080);
        assert_eq!(cfg.auth, [42, -555]);
        assert!(cfg.telegram && cfg.turbo.is_some());
        let parse = |vars: &std::collections::BTreeMap<&str, &str>| {
            Config::load(|name| vars.get(name).map(|v| v.to_string()))
        };
        assert!(cfg.secret.is_none());
        env.insert("WEB_DASHBOARD_TOKEN", " short-fixture ");
        env.insert("TURBO_FOLDER_NAME", "Test folder");
        let legacy = parse(&env).unwrap();
        assert!(legacy.secret.as_deref() == Some("short-fixture"));
        assert!(legacy.folder_name.as_deref() == Some("Test folder"));
        env.insert("TURBO_FOLDER_ID", "17");
        assert_eq!(parse(&env).unwrap().folder, Some(17));
        env.insert("TURBO_FOLDER_ID", "bad");
        assert_eq!(parse(&env).err(), Some("TURBO_FOLDER_ID"));
        env.insert("UPLOAD_MODE", "telegram");
        env.insert("WEB_DASHBOARD_TOKEN", "  ");
        env.insert("WEB_SECRET", "short");
        assert!(parse(&env).unwrap().secret.is_none());
        env.remove("TURBO_FOLDER_ID");
        env.insert("TURBO_FOLDER_NAME", "42");
        env.insert("UPLOAD_MODE", "both");
        assert_eq!(parse(&env).unwrap().folder, Some(42));
        assert!(rss_kib().is_some_and(|n| n > 0));
        for (name, bad, expected) in [
            ("PORT", "0", "PORT"),
            ("WEB_ORIGIN", "https://secret@host", "WEB_ORIGIN"),
            ("API_ID", "secret", "API_ID"),
        ] {
            env.insert(name, bad);
            assert_eq!(
                Config::load(|name| env.get(name).map(|v| v.to_string())).err(),
                Some(expected)
            );
            env.remove(name);
        }
    }
    #[tokio::test]
    #[ignore = "requires loopback replica m2"]
    async fn initial_generation_and_rehydrate() -> Result<()> {
        struct Local;
        impl Transport for Local {
            async fn call(&self, request: Request) -> Result<i32> {
                match request {
                    Request::Download {
                        destination,
                        message: 17,
                        ..
                    } => {
                        let mut command = tokio::process::Command::new("ffmpeg");
                        command
                            .args([
                                "-nostdin",
                                "-v",
                                "error",
                                "-f",
                                "lavfi",
                                "-i",
                                "color=size=160x96:rate=24",
                                "-t",
                                "1",
                                "-threads",
                                "1",
                                "-c:v",
                                "libx264",
                                "-f",
                                "mp4",
                            ])
                            .arg(destination);
                        ensure!(
                            Group::spawn(&mut command, Duration::from_secs(10))?
                                .finish(false)
                                .await?
                                .success()
                        );
                        Ok(17)
                    }
                    Request::Text(_, _) | Request::Edit(_, _, _) => Ok(23),
                    Request::File(peer, path) => {
                        ensure!(
                            peer.id.bot_api_dialog_id() == Some(42) && path.metadata()?.len() > 0
                        );
                        Ok(99)
                    }
                    _ => anyhow::bail!("unexpected transport request"),
                }
            }
        }
        let dir = tempfile::tempdir()?;
        let id = format!("v3-{}", rand::random::<u64>());
        let mut db = bootstrap(Mongo::connect(27862, &id).await?, &dir.path().join("one")).await?;
        let env = std::collections::BTreeMap::from([
            ("BOT_TOKEN", "77:test"),
            ("API_ID", "31"),
            ("API_HASH", "fixture"),
            ("OWNER_ID", "42"),
            ("DATABASE_URL", "mongodb+srv://fixture.invalid"),
            ("WEB_ORIGIN", "https://test.invalid"),
        ]);
        let cfg = Config::load(|key| env.get(key).map(|s| s.to_string())).unwrap();
        let session = Arc::new(BotSession::open(&dir.path().join("session")).await?);
        let mut worker = crate::jobs::Worker::new(Arc::new(Local), session, Arc::new(cfg));
        let mut admin = QueueAdmin::default();
        let web = Arc::new(Mutex::new(Web::new(
            Access {
                owner: 42,
                keys: Default::default(),
                origin: "https://test.invalid".into(),
                bot: String::new(),
                codes: mpsc::channel(1).0,
            },
            snapshot(&db).await?,
        )));
        mutate(
            &mut db,
            &web,
            enc_v3::ops::attachment(42, 17, 42, "video.mp4")?,
        )
        .await?;
        worker.start(&mut db, &web).await?;
        for _ in 0..2 {
            ensure!(worker.busy());
            let result = worker.next().await?;
            worker
                .advance(Ok(result), &mut db, &web, &mut admin)
                .await?;
        }
        ensure!(!worker.busy());
        mutate(&mut db, &web, Action::Pause).await?;
        let db = bootstrap(Mongo::connect(27862, &id).await?, &dir.path().join("two")).await?;
        let ctrl = db.local.current().await?.control;
        ensure!(ctrl.paused && !ctrl.busy() && ctrl.receipts[0]["targets"][0]["message"] == 99);
        ensure!(
            sqlx::query_scalar::<_, i64>("SELECT count(*) FROM jobs")
                .fetch_one(&db.local.readers)
                .await?
                == 0
        );
        Ok(())
    }
}
