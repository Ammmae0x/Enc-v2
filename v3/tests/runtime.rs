use std::{
    io::{BufRead, BufReader, Write},
    process::{Command, Stdio},
};
#[test]
fn missing_configuration_does_not_echo_credentials() {
    let result = Command::new(env!("CARGO_BIN_EXE_daemon"))
        .env_clear()
        .env("BOT_TOKEN", "sensitive")
        .output()
        .unwrap();
    assert!(!result.status.success());
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(error.contains("BOT_TOKEN") && !error.contains("sensitive"));
}
#[tokio::test]
#[ignore = "requires loopback replica m2"]
async fn offline_http_dispatch_and_term() -> anyhow::Result<()> {
    let port = std::net::TcpListener::bind("127.0.0.1:0")?
        .local_addr()?
        .port();
    let mut child = Command::new(env!("CARGO_BIN_EXE_daemon"))
        .env_clear()
        .env("PORT", port.to_string())
        .arg("--offline")
        .arg("1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut input = child.stdin.take().unwrap();
    writeln!(input, "{}", "a".repeat(64))?;
    let mut lines = BufReader::new(child.stdout.take().unwrap()).lines();
    let origin = format!("http://127.0.0.1:{port}");
    assert!(lines.next().unwrap()?.contains(&origin));
    let http = reqwest::Client::builder().no_proxy().build()?;
    for (url, needle) in [("/health", "ok"), ("/app.js", "import")] {
        let response = http
            .get(format!("{origin}{url}"))
            .bearer_auth("a".repeat(64))
            .send()
            .await?;
        assert!(response.status().is_success() && response.text().await?.contains(needle));
    }
    writeln!(input, "telegram /status_m1")?;
    assert!(lines.next().unwrap()?.contains("Queue revision"));
    assert_eq!(unsafe { libc::kill(child.id() as i32, libc::SIGTERM) }, 0);
    assert!(child.wait()?.success());
    Ok(())
}
