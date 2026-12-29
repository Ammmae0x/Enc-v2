use crate::{ingress, process::Group};
use anyhow::{Result, anyhow, bail, ensure};
use serde_json::{Value as V, json};
use std::{path::Path, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::Command,
    sync::Semaphore,
};
static ADMISSION: Semaphore = Semaphore::const_new(1);

pub async fn extract(python: &Path, worker: &Path, url: &str) -> Result<V> {
    let _permit = ADMISSION.try_acquire()?;
    ingress::resolve(&ingress::parse(url)?).await?;
    let mut cmd = Command::new(python);
    cmd.arg("-I").arg(worker);
    let mut child = Group::spawn(&mut cmd, Duration::from_secs(75))?;
    let mut input = child.stdin.take().unwrap();
    let mut output = BufReader::new(child.stdout.take().unwrap());
    let exchange = async {
        input
            .write_all(format!("{}\n", json!({"url":url})).as_bytes())
            .await?;
        let mut remaining = 32 * 1024 * 1024;
        for _ in 0..64 {
            let mut line = Vec::new();
            (&mut output)
                .take(262146)
                .read_until(b'\n', &mut line)
                .await?;
            ensure!(
                line.len() <= 262145 && line.ends_with(b"\n"),
                "invalid extractor frame"
            );
            let msg: V = serde_json::from_slice(&line)?;
            if let Some(entries) = msg["entries"].as_array() {
                ensure!((1..=100).contains(&entries.len()), "entry limit");
                for entry in entries {
                    ingress::resolve(&ingress::parse(
                        entry["url"].as_str().ok_or(anyhow!("no URL"))?,
                    )?)
                    .await?;
                }
                return Ok(msg);
            }
            let target = msg["fetch"].as_str().ok_or(anyhow!("extraction failed"))?;
            let head = match msg["method"].as_str() {
                Some("HEAD") => true,
                Some("GET") => false,
                _ => bail!("unsafe method"),
            };
            let r = ingress::request(target, head, None).await?;
            let mime = r
                .headers()
                .get("content-type")
                .and_then(|h| h.to_str().ok())
                .unwrap_or("application/octet-stream")
                .to_owned();
            let url = r.url().as_str().to_owned();
            let bytes = if head {
                vec![]
            } else {
                ingress::bounded(r, remaining.min(4194304), false).await?
            };
            remaining -= bytes.len();
            input
                .write_all(
                    format!("{}\n", json!({"size":bytes.len(),"url":url,"mime":mime})).as_bytes(),
                )
                .await?;
            input.write_all(&bytes).await?;
        }
        bail!("request limit")
    };
    let result = tokio::time::timeout(Duration::from_secs(75), exchange).await;
    drop(input);
    drop(output);
    let success = child.finish(!matches!(result, Ok(Ok(_)))).await?.success();
    ensure!(success, "extraction failed");
    result?
}
