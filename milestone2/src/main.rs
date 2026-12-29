//! Local-only NDJSON driver. No HTTP or Telegram entry point.
use anyhow::{Result, ensure};
use enc_state::{
    queue::{
        mutations::Action,
        scheduler::{Options, choose},
    },
    storage::{
        Fault, State,
        mongo::Mongo,
        wal::{self, Wal},
    },
};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    io::{self, BufRead, Read},
    path::PathBuf,
    time::Instant,
};

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Command {
    Apply {
        base: i64,
        id: String,
        action: Box<Action>,
        #[serde(default)]
        fault: Fault,
    },
    Head,
    Filter {
        expr: String,
        #[serde(default)]
        include_active: bool,
    },
    Hydrate,
    Export {
        path: PathBuf,
    },
    Pick {
        now: f64,
        #[serde(default)]
        options: Options,
    },
}
async fn dispatch(state: &mut State, cmd: Command) -> Result<Value> {
    let h = match cmd {
        Command::Filter {
            expr,
            include_active,
        } => {
            let mut tx = state.local.readers.begin().await?;
            let h = wal::head(&mut tx).await?;
            ensure!(h.generation > 0, "no snapshot");
            let keys = enc_state::queue::query::select(&mut tx, &h, &expr, include_active).await?;
            return Ok(json!({"generation":h.generation,"keys":keys}));
        }
        Command::Head => state.local.current().await?,
        Command::Hydrate => state.hydrate().await?,
        Command::Export { path } => {
            state.local.export(&path).await?;
            state.local.current().await?
        }
        Command::Apply {
            base,
            id,
            action,
            fault,
        } => state.apply(base, &id, &action, fault).await?,
        Command::Pick { now, options } => {
            let mut tx = state.local.readers.begin().await?;
            let h = wal::head(&mut tx).await?;
            ensure!(h.generation > 0, "no snapshot");
            let pick = choose(&mut tx, &h.epoch, &h.control, &options, now).await?;
            return Ok(json!({"generation":h.generation,"pick":pick.map(|p|p.key)}));
        }
    };
    Ok(
        json!({"generation":h.generation,"operation_id":h.operation_id,"control":h.control,"epoch":h.epoch}),
    )
}
async fn run() -> Result<()> {
    let mut args = std::env::args().skip(1);
    let root = PathBuf::from(
        args.next()
            .ok_or_else(|| anyhow::anyhow!("state directory"))?,
    );
    ensure!(root.is_dir(), "missing sandbox");
    let bot = args.next().ok_or_else(|| anyhow::anyhow!("namespace"))?;
    let port = args.next().unwrap_or_else(|| "27862".into()).parse()?;
    let local = Wal::open(&root.join("state-v3.db")).await?;
    let mut state = State::open(local, Mongo::connect(port, &bot).await?).await?;
    let mut input = io::stdin().lock();
    loop {
        let mut buf = Vec::new();
        if input
            .by_ref()
            .take(1024 * 1024 + 1)
            .read_until(b'\n', &mut buf)?
            == 0
        {
            break;
        }
        ensure!(buf.len() <= 1024 * 1024, "request too large");
        let start = Instant::now();
        let result = match serde_json::from_slice(&buf) {
            Ok(cmd) => dispatch(&mut state, cmd).await,
            Err(_) => Err(anyhow::anyhow!("bad request")),
        };
        let ms = start.elapsed().as_secs_f64() * 1000.;
        let mut out = match result {
            Ok(v) => v,
            Err(e) => {
                // Do not emit source paths, query contents, URIs or database documents.
                let why = if e.is::<sqlx::Error>() {
                    "sqlite"
                } else if e.is::<mongodb::error::Error>() {
                    "mongo"
                } else if e.is::<serde_json::Error>() {
                    "invalid record"
                } else if let Some(s) = e.downcast_ref::<&'static str>() {
                    s
                } else {
                    "rejected"
                };
                json!({"error":why})
            }
        };
        out["ms"] = json!(ms);
        println!("{out}");
    }
    Ok(())
}
#[tokio::main(flavor = "current_thread")]
async fn main() -> std::process::ExitCode {
    if run().await.is_ok() {
        std::process::ExitCode::SUCCESS
    } else {
        eprintln!("enc-state: sandbox failed");
        std::process::ExitCode::FAILURE
    }
}
