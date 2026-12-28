//! Legacy TurboViPlay only. Never forward API credentials on redirects.
use crate::ingress::{bounded, parse, resolve};
use anyhow::{Context, Result, ensure};
use reqwest::{
    Client, Response,
    multipart::{Form, Part},
};
use serde_json::Value;
use std::{path::Path, time::Duration};
use tokio_util::io::ReaderStream;
fn id(v: &Value) -> Option<String> {
    let result = &v["result"];
    let nested = result.get(0).unwrap_or(result);
    for item in [v, nested] {
        for key in ["videoID", "videoid", "video_id", "filecode", "id"] {
            let val = &item[key];
            for v in [
                val,
                &val["slug"],
                &val["id"],
                &val["videoID"],
                &val["filecode"],
            ] {
                let s = match v {
                    Value::String(s) => s.trim().to_owned(),
                    Value::Number(n) => n.to_string(),
                    _ => continue,
                };
                if (1..=256).contains(&s.len()) && !s.chars().any(char::is_control) {
                    return Some(s);
                }
            }
        }
    }
    None
}
pub(crate) async fn pinned(url: &url::Url) -> Result<Client> {
    ensure!(url.scheme() == "https");
    let host = url.host_str().context("host")?;
    let addrs = resolve(url).await?;
    Ok(Client::builder()
        .no_proxy()
        .https_only(true)
        .redirect(reqwest::redirect::Policy::none())
        .resolve_to_addrs(host, &addrs)
        .connect_timeout(Duration::from_secs(10))
        .read_timeout(Duration::from_secs(90))
        .timeout(Duration::from_secs(3600))
        .build()?)
}
#[derive(Debug)]
pub struct Retry(pub u64);
impl std::fmt::Display for Retry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("temporary rejection")
    }
}
impl std::error::Error for Retry {}
async fn body(r: Response) -> Result<Value> {
    if r.status().is_server_error() || matches!(r.status().as_u16(), 408 | 429) {
        return Err(Retry(
            r.headers()
                .get("retry-after")
                .and_then(|s| s.to_str().ok()?.parse::<u64>().ok())
                .unwrap_or(2)
                .clamp(1, 30),
        )
        .into());
    }
    ensure!(r.status().is_success(), "delivery rejected");
    Ok(serde_json::from_slice(&bounded(r, 65536, false).await?)?)
}
pub async fn upload(key: &str, path: &Path, folder: Option<u64>) -> Result<String> {
    ensure!(!key.is_empty() && key.len() < 512 && path.symlink_metadata()?.is_file());
    let endpoint = parse("https://api.turboviplay.com/uploadserver")?;
    let r = pinned(&endpoint)
        .await?
        .get(endpoint)
        .query(&[("keyApi", key)])
        .send()
        .await
        .map_err(|_| Retry(2))?;
    let v = body(r).await?;
    let url = parse(
        ["result", "server", "upload_server", "url"]
            .iter()
            .find_map(|&k| v[k].as_str())
            .context("missing server")?,
    )?;
    ensure!(
        url.domain()
            .is_some_and(|d| d == "turboviplay.com" || d.ends_with(".turboviplay.com")),
        "untrusted upload domain"
    );
    let client = pinned(&url).await?;
    let f = tokio::fs::File::open(path).await?;
    let n = f.metadata().await?.len();
    let file = Part::stream_with_length(
        reqwest::Body::wrap_stream(ReaderStream::with_capacity(f, 65536)),
        n,
    )
    .file_name(
        path.file_name()
            .context("missing name")?
            .to_string_lossy()
            .into_owned(),
    )
    .mime_str("application/octet-stream")?;
    let mut form = Form::new().text("keyapi", key.to_owned());
    if let Some(folder) = folder {
        form = form.text("folder_id", folder.to_string())
    }
    let r = client
        .post(url)
        .multipart(form.part("file", file))
        .send()
        .await
        .map_err(|_| anyhow::anyhow!("receipt uncertain"))?;
    id(&body(r).await?).context("missing receipt")
}
#[test]
fn receipts() {
    use serde_json::json;
    for fixture in [
        json!({"videoID":{"slug":"abc"}}),
        json!({"result":[{"id":"abc"}]}),
        json!({"filecode":"abc"}),
    ] {
        assert_eq!(id(&fixture).as_deref(), Some("abc"))
    }
    assert!(id(&json!({"error":true})).is_none());
}
