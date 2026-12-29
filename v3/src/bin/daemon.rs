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
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let start = Instant::now();
    let allow_dashboard_writes = std::env::args().nth(2).as_deref() == Some("--dashboard-writes");
    let media_workspace = std::env::args_os().nth(3).map(std::path::PathBuf::from);
    let mut claimed = None;
    let mut media_task: Option<tokio::task::JoinHandle<anyhow::Result<serde_json::Value>>> = None;
    let mut term = signal(SignalKind::terminate())?;
    let dir = tempfile::tempdir()?;
    let file = dir.path().join("fixture");
    let n: usize = std::env::args().nth(1).unwrap_or("0".into()).parse()?;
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
    let (telegram, quit, runner) = Telegram::disconnected(session.clone(), 1);
    let task = tokio::spawn(runner);
    let dispatch = Dispatch::new("_m1", "FixtureBot");
    let effects = enc_v3::bot_effects::Effects::new("_m1", "FixtureBot", 101);
    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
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
        let line = tokio::select! {
            biased;
            _=term.recv()=>break,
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
            println!("{}", json!({"reply":reply.ok().flatten()}));
            continue;
        }
        if let Some(text) = line.strip_prefix("telegram ") {
            let reply = effects.command(&mut db, &web, &mut admin, 101, text).await;
            println!(
                "{}",
                match reply {
                    Ok(Some(reply)) => json!({"reply":reply}),
                    Ok(None) => json!({"error":"unimplemented"}),
                    Err(_) => json!({"error":"rejected"}),
                }
            );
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
        } else if matches!(line.as_str(), "start-local-encode" | "start-queue-encode") {
            match &media_workspace {
                Some(directory) if media_task.is_none() => {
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
                    media_task = Some(tokio::spawn(async move {
                        let (recipe, opts) = enc_v3::encode::from_metadata(&metadata)?;
                        enc_v3::encode::execute_observed(
                            &directory,
                            recipe,
                            Some(&opts),
                            Some(&media),
                        )
                        .await
                    }));
                    json!({"started":true})
                }
                _ => json!({"error":"no idle configured workspace"}),
            }
        } else if line == "local-encode-status" {
            if media_task.as_ref().is_some_and(|job| job.is_finished()) {
                let result = media_task.take().unwrap().await?;
                if let Some(key) = claimed.take()
                    && h.control.active.as_ref() == Some(&key)
                {
                    mutate(
                        &mut db,
                        &web,
                        if result.is_ok() {
                            Action::Deliver { key }
                        } else {
                            Action::Release { key }
                        },
                    )
                    .await?;
                }
                json!({"done":true,"ok":result.is_ok()})
            } else {
                json!({"running":media_task.is_some(),"preview_id":web.lock().unwrap().media().identify()})
            }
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
