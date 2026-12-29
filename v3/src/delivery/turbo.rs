//! Legacy TurboViPlay only. Never forward API credentials on redirects.
use crate::ingress::{bounded, parse, resolve};
use anyhow::{Context, Result, ensure};
use reqwest::{
    Client, Response,
    multipart::{Form, Part},
};
use serde_json::Value;
use std::{os::unix::fs::OpenOptionsExt, path::Path, time::Duration};
use tokio_util::io::ReaderStream;
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Receipt {
    pub video_id: String,
    pub filecode: String,
    pub slug: Option<String>,
    pub title: String,
    pub folder_id: Option<String>,
}

fn scalar(value: &Value, max: usize) -> Option<String> {
    let s = match value {
        Value::String(s) => s.trim().to_owned(),
        Value::Number(n) => n.to_string(),
        _ => return None,
    };
    ((1..=max).contains(&s.len()) && !s.chars().any(char::is_control)).then_some(s)
}

fn extract_receipt(value: &Value, filename: &str, folder: Option<&str>) -> Option<Receipt> {
    let result = &value["result"];
    let nested = result.get(0).unwrap_or(result);
    for item in [value, nested] {
        let video = ["videoID", "videoid", "video_id"]
            .iter()
            .find_map(|key| item.get(*key).filter(|v| !v.is_null()))
            .unwrap_or(&Value::Null);
        let candidate = scalar(video, 256)
            .or_else(|| {
                ["slug", "id", "videoID", "filecode"]
                    .iter()
                    .find_map(|key| scalar(&video[key], 256))
            })
            .or_else(|| {
                ["filecode", "id"]
                    .iter()
                    .find_map(|key| scalar(&item[key], 256))
            });
        if let Some(id) = candidate {
            return Some(Receipt {
                video_id: id.clone(),
                filecode: id,
                slug: scalar(&item["slug"], 256).or_else(|| scalar(&video["slug"], 256)),
                title: scalar(&video["title"], 512)
                    .or_else(|| scalar(&item["title"], 512))
                    .unwrap_or_else(|| filename.to_owned()),
                folder_id: scalar(&video["folder_id"], 64)
                    .or_else(|| scalar(&item["folder_id"], 64))
                    .or_else(|| folder.map(|id| id.to_string())),
            });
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
    Ok(upload_receipt(key, path, folder).await?.video_id)
}

#[cfg(test)]
tokio::task_local! { static MOCK: url::Url; }
pub async fn upload_receipt(key: &str, path: &Path, folder: Option<u64>) -> Result<Receipt> {
    upload_to(key, path, folder.map(|n| n.to_string()).as_deref()).await
}
pub(super) async fn upload_to(key: &str, path: &Path, folder: Option<&str>) -> Result<Receipt> {
    #[cfg(test)]
    if let Ok(base) = MOCK.try_with(Clone::clone) {
        ensure!(base.host_str() == Some("127.0.0.1"));
        return upload_via(
            key,
            path,
            folder,
            base.join("/server")?,
            |_| async {
                Ok(Client::builder()
                    .no_proxy()
                    .redirect(reqwest::redirect::Policy::none())
                    .build()?)
            },
            |raw| {
                let url = url::Url::parse(raw)?;
                ensure!(url == base.join("/send")?);
                Ok(url)
            },
        )
        .await;
    }
    let endpoint = parse("https://api.turboviplay.com/uploadserver")?;
    upload_via(
        key,
        path,
        folder,
        endpoint,
        |url| async move { pinned(&url).await },
        |server| {
            let url = parse(server)?;
            ensure!(
                url.scheme() == "https"
                    && url
                        .domain()
                        .is_some_and(|domain| domain == "turboviplay.com"
                            || domain.ends_with(".turboviplay.com")),
                "untrusted upload domain"
            );
            Ok(url)
        },
    )
    .await
}

async fn upload_via<F, Fut, Validate>(
    key: &str,
    path: &Path,
    folder: Option<&str>,
    discovery: url::Url,
    connect: F,
    upload_url: Validate,
) -> Result<Receipt>
where
    F: Fn(url::Url) -> Fut,
    Fut: Future<Output = Result<Client>>,
    Validate: Fn(&str) -> Result<url::Url>,
{
    ensure!(!key.is_empty() && key.len() < 512);
    let filename = path.file_name().context("missing name")?.to_string_lossy();
    let f = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = f.metadata()?;
    ensure!(meta.is_file(), "not a regular file");
    let r = connect(discovery.clone())
        .await?
        .get(discovery)
        .query(&[("keyApi", key)])
        .send()
        .await
        .map_err(|_| Retry(2))?;
    let v = body(r).await?;
    let u = upload_url(
        ["result", "server", "upload_server", "url"]
            .iter()
            .find_map(|name| v[*name].as_str())
            .context("missing server")?,
    )?;
    let client = connect(u.clone()).await?;
    let f = tokio::fs::File::from_std(f);
    let file = Part::stream_with_length(
        reqwest::Body::wrap_stream(ReaderStream::with_capacity(f, 65536)),
        meta.len(),
    )
    .file_name(filename.to_string())
    .mime_str("application/octet-stream")?;
    let mut form = Form::new().text("keyapi", key.to_owned());
    if let Some(folder) = folder {
        form = form.text("folder_id", folder.to_string());
    }
    let r = client
        .post(u)
        .multipart(form.part("file", file))
        .send()
        .await
        .map_err(|_| anyhow::anyhow!("receipt uncertain"))?;
    extract_receipt(&body(r).await?, &filename, folder).context("missing receipt")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn receipts() {
        for fixture in [
            json!({"videoID":{"slug":"abc","title":"Encoded"}}),
            json!({"result":[{"id":"abc"}]}),
            json!({"filecode":"abc"}),
        ] {
            let receipt = extract_receipt(&fixture, "media.mp4", Some("7")).unwrap();
            assert_eq!(receipt.video_id, "abc");
            assert_eq!(receipt.filecode, "abc");
            assert_eq!(receipt.folder_id.as_deref(), Some("7"));
        }
        assert!(extract_receipt(&json!({"error":true}), "media.mp4", None).is_none());
    }

    #[tokio::test]
    async fn streams_multipart_and_preserves_provider_receipt() -> Result<()> {
        use axum::{
            Json, Router,
            body::Bytes,
            extract::Query,
            http::StatusCode,
            response::IntoResponse,
            routing::{get, post},
        };
        use std::collections::HashMap;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
        let endpoint = url::Url::parse(&format!("http://{}", listener.local_addr()?))?;
        let upload = endpoint.join("/send")?;
        let fixture_upload = upload.clone();
        let app = Router::new()
            .route(
                "/server",
                get(move |Query(query): Query<HashMap<String, String>>| {
                    let upload = fixture_upload.clone();
                    async move {
                        assert_eq!(
                            query.get("keyApi").map(String::as_str),
                            Some("fixture-credential")
                        );
                        Json(json!({"upload_server":upload.as_str()}))
                    }
                }),
            )
            .route(
                "/send",
                post(|payload: Bytes| async move {
                    let body = String::from_utf8_lossy(&payload);
                    assert!(
                        body.contains("\r\n\r\n12\r\n") || body.contains("\r\n\r\nTest folder\r\n")
                    );
                    for field in [
                        "name=\"keyapi\"",
                        "fixture-credential",
                        "name=\"folder_id\"",
                        "name=\"file\"",
                        "filename=\"media.mp4\"",
                        "fixture bytes",
                    ] {
                        assert!(
                            payload
                                .windows(field.len())
                                .any(|chunk| chunk == field.as_bytes())
                        );
                    }
                    Json(json!({"videoID":{"slug":"fixture","title":"Encoded","folder_id":12}}))
                }),
            )
            .route(
                "/retry",
                get(|| async {
                    (StatusCode::TOO_MANY_REQUESTS, [("retry-after", "3")]).into_response()
                }),
            );
        let server = tokio::spawn(async move { axum::serve(listener, app).await });
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("media.mp4");
        std::fs::write(&path, b"fixture bytes")?;
        let client = |_: url::Url| async {
            Ok(Client::builder()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .build()?)
        };
        let validate = |raw: &str| {
            let url = url::Url::parse(raw)?;
            ensure!(url == upload);
            Ok(url)
        };
        let result = upload_via(
            "fixture-credential",
            &path,
            Some("12"),
            endpoint.join("/server")?,
            client,
            validate,
        )
        .await?;
        use super::super::{Coordinator, Destination, Receipt as Delivered};
        struct TransportFixture;
        impl crate::telegram::Transport for TransportFixture {
            async fn call(&self, req: crate::telegram::Request) -> Result<i32> {
                ensure!(matches!(req, crate::telegram::Request::File(..)));
                Ok(99)
            }
        }
        let store = crate::session::BotSession::open(&dir.path().join("test")).await?;
        let c = Coordinator {
            store: &store,
            transport: &TransportFixture,
        };
        let token = tokio_util::sync::CancellationToken::new();
        let targets = [
            Destination::Telegram(
                grammers_session::types::PeerId::user(42)
                    .unwrap()
                    .to_ambient_ref(),
            ),
            Destination::Turbo("fixture-credential", Some(12)),
        ];
        let mut receipts = MOCK
            .scope(
                endpoint.clone(),
                c.send_receipts("dual", &path, &targets, &token),
            )
            .await?;
        assert_eq!(receipts.pop().unwrap()?, Delivered::Turbo(result.clone()));
        assert_eq!(
            receipts.pop().unwrap()?,
            Delivered::Telegram { message: 99 }
        );
        let count: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM receipts WHERE job='dual' AND receipt IS NOT NULL",
        )
        .fetch_one(&store.db)
        .await?;
        assert_eq!(count, 2);
        assert_eq!(result.title, "Encoded");
        assert_eq!(result.slug.as_deref(), Some("fixture"));
        assert_eq!(result.folder_id.as_deref(), Some("12"));
        let error = upload_via(
            "fixture-credential",
            &path,
            None,
            endpoint.join("/retry")?,
            client,
            validate,
        )
        .await
        .unwrap_err();
        assert_eq!(error.downcast_ref::<Retry>().unwrap().0, 3);
        let named = Destination::TurboNamed("fixture-credential", "Test folder");
        let sent = MOCK
            .scope(
                endpoint.clone(),
                c.send_receipts("named", &path, &[named], &token),
            )
            .await?;
        assert!(sent[0].is_ok());
        assert!(
            c.send_receipts("invalid", &path, &[named, targets[1]], &token)
                .await
                .is_err()
        );
        server.abort();
        // Reopen the receipt store with no server and no usable Telegram RPC.
        struct Never;
        impl crate::telegram::Transport for Never {
            async fn call(&self, _: crate::telegram::Request) -> Result<i32> {
                panic!("replayed a completed transfer")
            }
        }
        store.checkpoint().await?;
        drop(store);
        let reopened = crate::session::BotSession::open(&dir.path().join("test")).await?;
        let replay = Coordinator {
            store: &reopened,
            transport: &Never,
        };
        let mut cached = replay
            .send_receipts("dual", &path, &targets, &token)
            .await?;
        ensure!(cached.pop().unwrap()? == Delivered::Turbo(result.clone()));
        ensure!(cached.pop().unwrap()? == Delivered::Telegram { message: 99 });
        let mut changed = replay
            .send_receipts(
                "dual",
                &path,
                &[Destination::Turbo("fixture-credential", Some(13))],
                &token,
            )
            .await?;
        ensure!(changed.pop().unwrap().is_err());
        Ok(())
    }
}
