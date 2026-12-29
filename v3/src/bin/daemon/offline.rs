//! Disconnected rehearsal. Private stdin is the only mutation source.
use anyhow::{Result, ensure};
use axum::serve::ListenerExt;
use enc_state::{
    queue::mutations::Action,
    storage::{Fault, State, hex, mongo::Mongo, wal::Wal},
};
use enc_v3::{
    ops::{Alerts, control, mutate, snapshot},
    projection::digest,
    session::BotSession,
    telegram::{Dispatch, Telegram},
    web::{Access, Web, app},
};
use serde_json::json;
use std::{
    io::{BufRead, Read},
    sync::{Arc, Mutex},
    time::{Instant, SystemTime, UNIX_EPOCH},
};
use tokio::{
    net::TcpListener,
    signal::unix::{SignalKind, signal},
    sync::{mpsc, oneshot},
};
pub async fn run() -> Result<()> {
    let skip = usize::from(std::env::args().nth(1).as_deref() == Some("--offline"));
    let start = Instant::now();
    let allow_dashboard_writes =
        std::env::args().nth(2 + skip).as_deref() == Some("--dashboard-writes");
    let media_workspace = std::env::args_os()
        .nth(3 + skip)
        .map(std::path::PathBuf::from);
    let mut claimed = None;
    let mut media_task: Option<tokio::task::JoinHandle<Result<enc_v3::lifecycle::Render>>> = None;
    let mut last_render = None;
    let mut last_ok = None;
    let mut destination: Option<(Option<String>, Option<u64>, bool)> = None;
    let mut awaiting_delivery: Option<String> = None;
    let mut delivery_task: Option<tokio::task::JoinHandle<Result<Vec<enc_v3::delivery::Receipt>>>> =
        None;
    let mut cancel = tokio_util::sync::CancellationToken::new();
    let mut interrupt = signal(SignalKind::interrupt())?;
    let mut term = signal(SignalKind::terminate())?;
    let dir = tempfile::tempdir()?;
    let file = dir.path().join("fixture");
    let n: usize = std::env::args()
        .nth(1 + skip)
        .unwrap_or("0".into())
        .parse()?;
    ensure!(n <= 25000);
    let mut data = String::new();
    for i in 0..n {
        data.push_str(&json!({"store":"queue","pos":i,"key":json!(["tuple",[1,i+1]]).to_string(),"value":json!(["list",[format!("fixture-{i}.mkv"),["tuple",[100,null]],["tuple",[]]]]).to_string()}).to_string());
        data.push('\n');
    }
    if allow_dashboard_writes && n >= 2 {
        for i in 0..2 {
            data.push_str(
                &json!({
                    "store":"queue_meta","pos":i,
                    "key":json!(["tuple",[1,i+1]]).to_string(),
                    "value":json!(["dict",[["file_unique_id","fixture-duplicate"]]]).to_string()
                })
                .to_string(),
            );
            data.push('\n');
        }
    }
    std::fs::write(&file, &data)?;
    let remote = Mongo::connect(27862, &format!("shadow-{}", rand::random::<u128>())).await?;
    let mut db = State::open(Wal::open(&dir.path().join("wal")).await?, remote).await?;
    let init = Action::Import {
        file,
        sha256: hex(data.as_bytes()),
        control: Default::default(),
    };
    drop(data);
    db.apply(0, "fixture", &init, Fault::None).await?;
    let session = Arc::new(BotSession::open(&dir.path().join("bot")).await?);
    let (telegram, quit, runner) = Telegram::new(session.clone(), 1);
    let task = tokio::spawn(runner);
    let telegram = Arc::new(telegram);
    let dispatch = Dispatch::new("_m1", "FixtureBot");
    let effects = enc_v3::bot_effects::Effects::new("_m1", "FixtureBot", 101);
    let port = std::env::var("PORT")
        .ok()
        .map(|v| v.parse::<u16>())
        .transpose()?
        .unwrap_or_default();
    let listener = TcpListener::bind(("127.0.0.1", port)).await?;
    let origin = format!("http://{}", listener.local_addr()?);
    let (tx, mut rx) = mpsc::channel::<String>(8);
    std::thread::spawn(move || {
        let mut reader = std::io::stdin().lock();
        loop {
            let mut s = String::new();
            match (&mut reader).take(16385).read_line(&mut s) {
                Ok(1..=16384) => {
                    if tx.blocking_send(s.trim().to_owned()).is_err() {
                        break;
                    }
                }
                _ => break,
            }
        }
    });
    let token = rx.recv().await.unwrap_or_default();
    ensure!(token.len() == 64);
    let (codes, _) = mpsc::channel(1);
    let web = Arc::new(Mutex::new(Web::new(
        Access {
            origin: origin.clone(),
            keys: [(
                digest(token),
                if allow_dashboard_writes {
                    "owner"
                } else {
                    "viewer"
                }
                .to_owned(),
            )]
            .into(),
            bot: String::new(),
            owner: 101,
            codes,
        },
        snapshot(&db).await?,
    )));
    web.lock()
        .unwrap()
        .set_workspace(media_workspace.as_deref().unwrap_or(dir.path()));
    let (close, closed) = oneshot::channel();
    let (writer, mut writes) = mpsc::channel::<enc_v3::web::QueueRequest>(8);
    let app = if allow_dashboard_writes {
        web.lock().unwrap().set_queue_writer(writer);
        app(web.clone()).layer(axum::middleware::from_fn(allow_queue_writes))
    } else {
        app(web.clone()).layer(axum::middleware::from_fn(read_only))
    };
    let app = super::live::health(app);
    let server = tokio::spawn(async move {
        axum::serve(
            listener.tap_io(|stream| {
                let _ = stream.set_nodelay(true);
            }),
            app,
        )
        .with_graceful_shutdown(async {
            let _ = closed.await;
        })
        .await
    });
    println!(
        "{}",
        json!({"origin":origin,"startup_ms":start.elapsed().as_millis()})
    );
    let mut alerts = Alerts::default();
    let mut admin = enc_v3::queue_admin::QueueAdmin::default();
    loop {
        if admin.shutdown.is_some() {
            break;
        }
        let line = tokio::select! {
            biased;
            _=term.recv()=>break,
            _=interrupt.recv()=>break,
            completed=async{media_task.as_mut().unwrap().await},if media_task.is_some()=>{
                media_task=None;
                let result=completed?;
                last_ok=Some(result.is_ok());
                let key=claimed.take();
                if let Some(key)=key{
                    if db.local.current().await?.control.active.as_ref()!=Some(&key){last_ok=Some(false);continue}
                    if result.is_err(){mutate(&mut db,&web,Action::Release{key}).await?;continue}
                    mutate(&mut db,&web,Action::Deliver{key:key.clone()}).await?;
                    awaiting_delivery=Some(key);
                }
                last_render=result.ok().map(Arc::new);
                if destination.is_some()&&awaiting_delivery.is_some() { "deliver-ready".to_owned() }else{continue}
            }
            completed=async{delivery_task.as_mut().unwrap().await},if delivery_task.is_some()=>{
                delivery_task=None;admin.upload=None;
                if completed?.is_ok(){
                    let key=awaiting_delivery.take().unwrap();
                    mutate(&mut db,&web,Action::Complete{key}).await?;
                }
                continue
            }
            Some(request)=writes.recv()=>{
                let result=match request.action {
                    enc_v3::web::QueueWrite::Managed(action)=>admin.run(&mut db,&web,action).await,
                    action=>enc_v3::ops::queue_write(&mut db,&web,action).await
                        .map_err(|_|axum::http::StatusCode::SERVICE_UNAVAILABLE),
                };
                let _=request.reply.send(result);
                continue;
            }
            line=rx.recv()=>match line{None=>break,Some(s)=>s}
        };
        if let Some(data) = line.strip_prefix("callback ") {
            let reply = effects.button(&mut db, &web, &mut admin, 101, data).await;
            println!(
                "{}",
                json!({"reply":reply.ok().flatten(),"panel":admin.take_panel()?})
            );
            continue;
        }
        if let Some(text) = line.strip_prefix("telegram ") {
            let reply = effects.command(&mut db, &web, &mut admin, 101, text).await;
            println!(
                "{}",
                match reply {
                    Ok(Some(reply)) => json!({"reply":reply,"panel":admin.take_panel()?}),
                    Ok(None) => json!({"error":"unimplemented"}),
                    Err(_) => json!({"error":"rejected"}),
                }
            );
            continue;
        }
        if let Some(raw) = line.strip_prefix("configure-delivery ") {
            let value = serde_json::from_str::<serde_json::Value>(raw).unwrap_or_default();
            let key = value["turbo_key"]
                .as_str()
                .filter(|s| !s.is_empty() && s.len() < 512)
                .map(String::from);
            let tg = value["telegram"] == true;
            let valid = (key.is_some() || tg)
                && media_task.is_none()
                && awaiting_delivery.is_none()
                && delivery_task.is_none()
                && (value["folder"].is_null() || value["folder"].is_u64());
            if valid {
                destination = Some((key, value["folder"].as_u64(), tg));
            }
            println!("{}", json!({"configured":valid}));
            continue;
        }
        if let Some(raw) = line.strip_prefix("reconcile-delivery ") {
            use enc_v3::delivery::{Coordinator, Destination, Receipt};
            let value = serde_json::from_str::<serde_json::Value>(raw).unwrap_or_default();
            let result: Result<()> = async {
                ensure!(delivery_task.is_none(), "in flight");
                let Some((secret, folder, tg)) = destination.as_ref() else {
                    anyhow::bail!("unconfigured")
                };
                let Some(key) = awaiting_delivery.as_ref() else {
                    anyhow::bail!("no delivery")
                };
                ensure!(value["job"] == digest(key), "stale delivery");
                let d = match value["target"].as_str() {
                    Some("telegram") if *tg => Destination::Telegram(
                        grammers_session::types::PeerId::user(101)
                            .unwrap()
                            .to_ambient_ref(),
                    ),
                    Some("turbo") if secret.is_some() => {
                        Destination::Turbo(secret.as_deref().unwrap(), *folder)
                    }
                    _ => anyhow::bail!("unknown target"),
                };
                let receipt: Option<Receipt> = if value["confirmed_absent"] == true {
                    None
                } else {
                    Some(serde_json::from_value(value["receipt"].clone())?)
                };
                Coordinator {
                    store: &session,
                    transport: telegram.as_ref(),
                }
                .reconcile(&digest(key), d, receipt)
                .await
            }
            .await;
            println!("{}", json!({"reconciled":result.is_ok()}));
            continue;
        }
        if matches!(line.as_str(), "deliver-ready" | "retry-delivery") {
            if let (Some(render), Some(key), Some((secret, folder, tg))) = (
                last_render.clone(),
                awaiting_delivery.clone(),
                destination.clone(),
            ) && delivery_task.is_none()
            {
                let store = session.clone();
                let transport = telegram.clone();
                cancel = tokio_util::sync::CancellationToken::new();
                admin.upload = Some((digest(&key)[..24].into(), cancel.clone()));
                let stop = cancel.clone();
                delivery_task = Some(tokio::spawn(async move {
                    use enc_v3::delivery::{Coordinator, Destination};
                    let mut targets = vec![];
                    if tg {
                        targets.push(Destination::Telegram(
                            grammers_session::types::PeerId::user(101)
                                .unwrap()
                                .to_ambient_ref(),
                        ))
                    }
                    if let Some(key) = secret.as_deref() {
                        targets.push(Destination::Turbo(key, folder))
                    }
                    let coordinator = Coordinator {
                        store: &store,
                        transport: transport.as_ref(),
                    };
                    render
                        .deliver(&coordinator, &digest(key), &targets, &stop)
                        .await
                }));
            }
            if line == "retry-delivery" {
                println!("{}", json!({"delivering":delivery_task.is_some()}))
            }
            continue;
        }
        if line == "cancel-delivery" {
            cancel.cancel();
            println!("{}", json!({"cancelling":delivery_task.is_some()}));
            continue;
        }
        let h = db.local.current().await?;
        let handler = dispatch.command(&line).unwrap_or("unknown");
        let args = line.split_once(' ').map_or("", |(_, args)| args);
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs_f64();
        let action = match handler {
            "move_queue" => enc_v3::ops::move_by_position(&db, args).await.ok(),
            "addqueue" if args == "fixture" => {
                Some(enc_v3::ops::attachment(1, 25001, 100, "attached.mkv")?)
            }
            _ => control(handler, args, now),
        };
        let result = if let Some(action) = action {
            match mutate(&mut db, &web, action).await {
                Ok(g) => json!({"generation":g}),
                Err(_) => {
                    alerts.record(h.generation, "mutation failed");
                    json!({"error":"rejected"})
                }
            }
        } else if line == "fixture-transient" && allow_dashboard_writes && media_task.is_none() {
            mutate(
                &mut db,
                &web,
                Action::Claim {
                    now,
                    options: Default::default(),
                },
            )
            .await?;
            let key = db.local.current().await?.control.active.unwrap();
            let rev = mutate(&mut db, &web, Action::FailTransient { key }).await?;
            json!({"revision":rev})
        } else if line == "rehydrate" {
            let remote = Mongo::connect(27862, &db.remote.bot).await?;
            let mut recovered =
                State::open(Wal::open(&dir.path().join("recovered")).await?, remote).await?;
            let head = recovered.hydrate().await?;
            ensure!(head == h);
            db = recovered;
            enc_v3::queue_admin::QueueAdmin::restore_settings(&db, &web)
                .await
                .map_err(|_| anyhow::anyhow!("settings restoration failed"))?;
            let q = snapshot(&db).await?;
            web.lock().unwrap().replace(q);
            json!({"restored":head.generation,"paused":head.control.paused})
        } else if matches!(
            line.as_str(),
            "start-local-encode" | "start-queue-encode" | "preview-local"
        ) {
            match &media_workspace {
                Some(directory) if media_task.is_none() && awaiting_delivery.is_none() => {
                    let directory = directory.clone();
                    let mut media = web.lock().unwrap().media();
                    let mut metadata = serde_json::Value::Null;
                    if line == "start-queue-encode" {
                        if mutate(
                            &mut db,
                            &web,
                            Action::Claim {
                                now,
                                options: Default::default(),
                            },
                        )
                        .await
                        .is_err()
                        {
                            println!("{}", json!({"error":"no eligible job"}));
                            continue;
                        }
                        let active = db.local.current().await?;
                        let key = active.control.active.unwrap();
                        let raw:Option<String>=sqlx::query_scalar("SELECT value FROM records WHERE epoch=? AND store='queue_meta' AND key=?").bind(active.epoch).bind(&key).fetch_optional(&db.local.readers).await?;
                        if let Some(raw) = raw {
                            metadata =
                                enc_state::queue::scheduler::plain(&serde_json::from_str(&raw)?);
                        }
                        claimed = Some(key.clone());
                        media = media.for_job(key);
                    }
                    enc_v3::bot_preferences::merge(&db, &mut metadata).await?;
                    last_ok = None;
                    let preview = line == "preview-local";
                    media_task = Some(tokio::spawn(async move {
                        enc_v3::lifecycle::Render::run(&directory, &metadata, Some(&media), preview)
                            .await
                    }));
                    json!({"started":true})
                }
                _ => json!({"error":"no idle configured workspace"}),
            }
        } else if line == "local-encode-status" {
            json!({"done":last_ok.is_some(),"ok":last_ok,"running":media_task.is_some(),"delivering":delivery_task.is_some(),"awaiting_delivery":awaiting_delivery.is_some(),"delivery_id":awaiting_delivery.as_ref().map(digest),"preview_id":web.lock().unwrap().media().identify()})
        } else if line == "backup" {
            db.local.export(&dir.path().join("backup")).await?;
            json!({"backup":true})
        } else if matches!(handler, "listqueue" | "status" | "up") {
            json!({"generation":h.generation,"paused":h.control.paused,"armed":h.control.pause_after_current,"draining":h.control.draining})
        } else {
            json!({"handler":handler,"error":"unimplemented"})
        };
        println!("{result}");
    }
    if let Some(job) = media_task {
        job.abort();
        let _ = job.await;
    }
    cancel.cancel();
    if let Some(job) = delivery_task {
        let _ = job.await;
    }
    drop(writes);
    let _ = close.send(());
    tokio::time::timeout(std::time::Duration::from_secs(5), server).await???;
    drop(telegram);
    quit();
    task.await?;
    session.checkpoint().await?;
    let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
        .fetch_one(&db.local.writer)
        .await?;
    ensure!(busy == 0);
    println!("drained");
    ensure!(admin.shutdown != Some(true), "restart requested by owner");
    Ok(())
}
async fn read_only(
    req: axum::extract::Request,
    next: axum::middleware::Next,
) -> axum::response::Response {
    use axum::{
        http::{Method, StatusCode},
        response::IntoResponse,
    };
    if !matches!(*req.method(), Method::GET | Method::HEAD) || req.uri().path() == "/api/stream" {
        return StatusCode::FORBIDDEN.into_response();
    }
    next.run(req).await
}
async fn allow_queue_writes(
    req: axum::extract::Request,
    next: axum::middleware::Next,
) -> axum::response::Response {
    if req.method() == axum::http::Method::POST
        && (matches!(
            req.uri().path(),
            "/api/queue/drain"
                | "/api/queue/dedup"
                | "/api/ops/clear_logs"
                | "/api/ops/cleanup"
                | "/api/ops/tracemalloc"
                | "/api/settings/nsfw-test"
                | "/api/studio/plan"
                | "/api/ops/clear_errors"
                | "/api/ops/host_health/reset"
                | "/api/encode/pause"
                | "/api/encode/resume"
                | "/api/encode/cancel"
                | "/api/queue/configure"
                | "/api/settings"
                | "/api/settings/profile"
                | "/api/backup/restore"
                | "/api/queue/upload_aux"
                | "/api/queue/probe_url"
        ) || enc_v3::queue_admin::managed_path(req.uri().path(), true))
    {
        return next.run(req).await;
    }
    read_only(req, next).await
}
