//! Disposable loopback replay. No production keys or session access.
use enc_v3::{
    projection::{Queue, digest},
    web::{Access, Web, app},
};
use std::sync::{Arc, Mutex};
use tokio::{net::TcpListener, sync::mpsc};
#[tokio::main(flavor = "current_thread")]
async fn main() -> anyhow::Result<()> {
    let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
    let origin = format!("http://{}", listener.local_addr()?);
    let mut input = String::new();
    std::io::stdin().read_line(&mut input)?;
    let keys: std::collections::BTreeMap<String, String> = serde_json::from_str(&input)?;
    let (codes, mut mailbox) = mpsc::channel(1);
    let access = Access {
        origin: origin.clone(),
        keys: keys.into_iter().map(|(k, v)| (digest(k), v)).collect(),
        bot: "offline-fixture".into(),
        owner: 101,
        codes,
    };
    let server = Arc::new(Mutex::new(Web::new(access, Queue::fixture())));
    let dir = tempfile::tempdir()?;
    server.lock().unwrap().set_workspace(dir.path());
    let approval = server.clone();
    tokio::spawn(async move {
        while let Some((id, _)) = mailbox.recv().await {
            approval.lock().unwrap().approve(&id);
        }
    });
    println!("{origin}");
    axum::serve(listener, app(server))
        .with_graceful_shutdown(async {
            let _ = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                .unwrap()
                .recv()
                .await;
        })
        .await?;
    Ok(())
}
