#[path = "daemon/jobs.rs"]
mod jobs;
#[path = "daemon/live.rs"]
mod live;
#[path = "daemon/offline.rs"]
mod offline;

#[tokio::main(flavor = "current_thread")]
async fn main() -> std::process::ExitCode {
    std::panic::set_hook(Box::new(|_| eprintln!("internal daemon failure")));
    let arg = std::env::args().nth(1);
    let result = if arg.as_deref() == Some("--offline")
        || std::env::var("ENC_OFFLINE").as_deref() == Ok("1")
    {
        offline::run().await
    } else if arg.is_some() {
        eprintln!("expected no arguments or --offline");
        return std::process::ExitCode::FAILURE;
    } else {
        let config = match live::Config::load(|key| std::env::var(key).ok()) {
            Ok(value) => value,
            Err(field) => {
                eprintln!("Missing or invalid configuration: {field}");
                return std::process::ExitCode::FAILURE;
            }
        };
        live::run(config).await
    };
    if result.is_err() {
        eprintln!("daemon stopped with an error");
        std::process::ExitCode::FAILURE
    } else {
        std::process::ExitCode::SUCCESS
    }
}
