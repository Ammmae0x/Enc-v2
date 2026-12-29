//! Admission precedes task creation. The spawned operation owns its slot until
//! completion even when the requester disconnects.
use crate::session::BotSession;
use anyhow::{Result, ensure};
use grammers_client::{Client, message::InputMessage};
use grammers_mtsender::SenderPool;
use grammers_session::types::PeerRef;
use regex::Regex;
use serde::Deserialize;
use std::{collections::BTreeMap, path::PathBuf, sync::Arc};
use tokio::sync::Semaphore;
#[derive(Clone)]
pub struct Gate(Arc<Semaphore>);
impl Gate {
    pub fn new(cap: usize) -> Self {
        Self(Arc::new(Semaphore::new(cap)))
    }
    pub async fn submit<T: Send + 'static>(
        &self,
        f: impl Future<Output = Result<T>> + Send + 'static,
    ) -> Result<T> {
        let permit = self.0.clone().try_acquire_owned()?;
        tokio::spawn(async move {
            let _held = permit;
            f.await
        })
        .await?
    }
}
pub struct VideoAlbum {
    pub peer: PeerRef,
    pub video: PathBuf,
    pub cover: PathBuf,
    pub thumbnail: PathBuf,
    pub companion: PathBuf,
    pub caption: String,
    pub width: i32,
    pub height: i32,
    pub duration: std::time::Duration,
}
pub struct HistoryRequest {
    pub message: i32,
    pub thumbnail: bool,
    pub head: bool,
    pub range: Option<String>,
    pub download: bool,
    pub compatible: bool,
}

pub enum Request {
    Login {
        token: String,
        hash: String,
    },
    Check,
    Text(PeerRef, String),
    Edit(PeerRef, i32, String),
    Dismiss(PeerRef, i32),
    Panel(PeerRef, String, Vec<(String, String)>),
    Forward {
        from: PeerRef,
        to: PeerRef,
        message: i32,
    },
    AnswerCallback {
        query_id: i64,
        reply: String,
    },
    File(PeerRef, PathBuf),
    Album(VideoAlbum),
    Download {
        peer: PeerRef,
        message: i32,
        stop: tokio_util::sync::CancellationToken,
        destination: PathBuf,
        limit: usize,
    },
}
pub trait Transport {
    fn call(&self, r: Request) -> impl Future<Output = Result<i32>> + Send;
}
pub struct Telegram {
    client: Client,
    updates: Option<tokio::sync::mpsc::Receiver<grammers_session::updates::UpdatesLike>>,
    control: Gate,
    files: Gate,
}
impl Telegram {
    pub async fn identity(&self, bot: i64) -> Result<String> {
        let client = self.client.clone();
        self.control
            .submit(async move {
                let me = client
                    .get_me()
                    .await
                    .map_err(|_| anyhow::anyhow!("bot identity unavailable"))?;
                ensure!(me.is_bot() && me.id().bot_api_dialog_id() == Some(bot));
                Ok(me.username().unwrap_or_default().to_owned())
            })
            .await
    }
    pub async fn stream(&mut self) -> Result<grammers_client::client::UpdateStream> {
        let rx = self
            .updates
            .take()
            .ok_or_else(|| anyhow::anyhow!("already streaming"))?;
        let client = self.client.clone();
        self.control
            .submit(async move {
                client
                    .stream_updates(
                        rx,
                        grammers_mtsender::UpdatesConfiguration { catch_up: true },
                    )
                    .await
                    .map_err(|_| anyhow::anyhow!("update stream failed"))
            })
            .await
    }
    pub fn new(
        session: Arc<BotSession>,
        api: i32,
    ) -> (Self, impl FnOnce(), impl Future<Output = ()>) {
        let SenderPool {
            runner,
            handle,
            updates,
        } = SenderPool::new(session, api);
        let client = Client::new(handle.clone());
        (
            Self {
                client,
                updates: Some(updates),
                control: Gate::new(8),
                files: Gate::new(2),
            },
            move || {
                handle.quit();
            },
            async move {
                runner.run().await;
            },
        )
    }
}
impl Telegram {
    pub async fn history_response(
        &self,
        peer: PeerRef,
        request: HistoryRequest,
    ) -> axum::response::Response {
        let HistoryRequest {
            message,
            thumbnail,
            head,
            range,
            download,
            compatible,
        } = request;
        use axum::{
            body::Body,
            http::{StatusCode as S, header},
            response::IntoResponse,
        };
        let Ok(permit) = self.files.0.clone().try_acquire_owned() else {
            return S::SERVICE_UNAVAILABLE.into_response();
        };
        let client = self.client.clone();
        let Ok(Ok(document)) = tokio::time::timeout(
            std::time::Duration::from_secs(10),
            crate::telegram_media::source_document(&client, peer, message),
        )
        .await
        else {
            return S::NOT_FOUND.into_response();
        };
        if thumbnail {
            let result = tokio::time::timeout(std::time::Duration::from_secs(8), async {
                for thumb in document.thumbs().into_iter().rev().take(8) {
                    if thumb.size() > 262144 {
                        continue;
                    }
                    let mut stream = client.iter_download(&thumb);
                    let mut image = Vec::new();
                    while let Ok(Some(data)) = stream.next().await {
                        if image.len() + data.len() > 262144 {
                            image.clear();
                            break;
                        }
                        image.extend_from_slice(&data);
                    }
                    if image.starts_with(&[0xff, 0xd8, 0xff]) {
                        return Some(("image/jpeg", image));
                    }
                    if image.starts_with(b"\x89PNG\r\n\x1a\n") {
                        return Some(("image/png", image));
                    }
                }
                None
            })
            .await;
            return match result {
                Ok(Some((mime, bytes))) => ([(header::CONTENT_TYPE, mime)], bytes).into_response(),
                _ => S::NOT_FOUND.into_response(),
            };
        }
        let Some(size) = document.size() else {
            return S::NOT_FOUND.into_response();
        };
        let filename = document
            .name()
            .unwrap_or("video")
            .rsplit(['/', char::from(92)])
            .next()
            .unwrap_or("video");
        let mime = match document.mime_type().unwrap_or_default() {
            "video/mp4" => "video/mp4",
            "video/x-matroska" => "video/x-matroska",
            "video/webm" => "video/webm",
            "video/quicktime" => "video/quicktime",
            _ => match std::path::Path::new(filename)
                .extension()
                .and_then(|s| s.to_str())
            {
                Some("mp4" | "m4v") => "video/mp4",
                Some("mkv") => "video/x-matroska",
                Some("webm") => "video/webm",
                Some("mov") => "video/quicktime",
                _ => "application/octet-stream",
            },
        };
        if compatible && !download && !matches!(mime, "video/mp4" | "video/webm") {
            return S::NOT_FOUND.into_response();
        }
        let Ok((start, end, partial)) = crate::telegram_media::range(range.as_deref(), size) else {
            return (
                S::RANGE_NOT_SATISFIABLE,
                [(header::CONTENT_RANGE, format!("bytes */{size}"))],
            )
                .into_response();
        };
        let name: String = url::form_urlencoded::byte_serialize(filename.as_bytes())
            .collect::<String>()
            .replace('+', "%20");
        let disposition = if download { "attachment" } else { "inline" };
        let mut response = axum::http::Response::builder()
            .status(if partial { S::PARTIAL_CONTENT } else { S::OK })
            .header(header::CONTENT_TYPE, mime)
            .header(header::ACCEPT_RANGES, "bytes")
            .header(header::CONTENT_LENGTH, end - start)
            .header(
                header::CONTENT_DISPOSITION,
                format!("{disposition}; filename*=UTF-8''{name}"),
            );
        if partial {
            response = response.header(
                header::CONTENT_RANGE,
                format!("bytes {start}-{}/{size}", end - 1),
            );
        }
        if head || start == end {
            return response.body(Body::empty()).expect("static headers");
        }
        let (reader, mut writer) = tokio::io::duplex(131072);
        tokio::spawn(async move {
            let _permit = permit;
            let _ = tokio::time::timeout(
                std::time::Duration::from_secs(3600),
                crate::telegram_media::download_range(
                    &client,
                    peer,
                    message,
                    document,
                    start,
                    end,
                    &mut writer,
                ),
            )
            .await;
        });
        response
            .body(Body::from_stream(tokio_util::io::ReaderStream::new(reader)))
            .expect("static headers")
    }
}

impl Transport for Telegram {
    async fn call(&self, r: Request) -> Result<i32> {
        let c = self.client.clone();
        let gate = if matches!(
            r,
            Request::File(..) | Request::Album(_) | Request::Download { .. }
        ) {
            &self.files
        } else {
            &self.control
        };
        gate.submit(async move {
            let err = |_| anyhow::anyhow!("telegram rpc failed");
            Ok(match r {
                Request::Login { token, hash } => {
                    ensure!(token.len() < 256 && hash.len() < 128);
                    ensure!(c.bot_sign_in(&token, &hash).await.map_err(err)?.is_bot());
                    1
                }
                Request::Check => c
                    .is_authorized()
                    .await
                    .map_err(|_| anyhow::anyhow!("session unavailable"))?
                    as i32,
                Request::AnswerCallback { query_id, reply } => {
                    ensure!(reply.len() <= 200);
                    c.invoke(
                        &grammers_tl_types::functions::messages::SetBotCallbackAnswer {
                            alert: false,
                            query_id,
                            message: (!reply.is_empty()).then_some(reply),
                            url: None,
                            cache_time: 0,
                        },
                    )
                    .await
                    .map_err(|_| anyhow::anyhow!("callback answer failed"))?
                        as i32
                }
                Request::Panel(peer, text, buttons) => {
                    use grammers_client::message::{Button, InputMessage, ReplyMarkup};
                    ensure!(
                        text.len() <= 4096
                            && (1..=16).contains(&buttons.len())
                            && buttons
                                .iter()
                                .all(|(s, d)| s.len() <= 64 && (1..=64).contains(&d.len()))
                    );
                    let buttons = buttons
                        .into_iter()
                        .map(|(s, d)| Button::data(s, d))
                        .collect::<Vec<_>>();
                    c.send_message(
                        peer,
                        InputMessage::new()
                            .text(text)
                            .reply_markup(ReplyMarkup::from_buttons_col(&buttons)),
                    )
                    .await
                    .map_err(|_| anyhow::anyhow!("panel failed"))?
                    .id()
                }
                Request::Dismiss(peer, id) => {
                    ensure!(id > 0);
                    let messages = c
                        .get_messages_by_id(peer, &[id])
                        .await
                        .map_err(|_| anyhow::anyhow!("message unavailable"))?;
                    ensure!(
                        messages
                            .first()
                            .and_then(Option::as_ref)
                            .is_some_and(|m| m.outgoing() && m.peer_id() == peer.id)
                    );
                    c.delete_messages(peer, &[id])
                        .await
                        .map_err(|_| anyhow::anyhow!("dismiss failed"))? as i32
                }
                Request::Forward { from, to, message } => {
                    ensure!(message > 0);
                    c.forward_messages(to, &[message], from)
                        .await
                        .map_err(|_| anyhow::anyhow!("forward failed"))?
                        .into_iter()
                        .next()
                        .flatten()
                        .ok_or_else(|| anyhow::anyhow!("message missing"))?
                        .id()
                }
                Request::Edit(peer,id,text)=>{
                    ensure!(text.len()<=4096);
                    c.edit_message(peer,id,text).await.map_err(|_|anyhow::anyhow!("edit failed"))?;
                    id
                }
                Request::Text(peer, t) => {
                    ensure!(t.len() <= 4096);
                    c.send_message(peer, t)
                        .await
                        .map_err(|_| anyhow::anyhow!("send failed"))?
                        .id()
                }
                Request::Album(album) => {
                    ensure!(
                        album.caption.len() <= 1024
                            && (1..=8192).contains(&album.width)
                            && (1..=8192).contains(&album.height)
                    );
                    for path in [
                        &album.video,
                        &album.cover,
                        &album.thumbnail,
                        &album.companion,
                    ] {
                        ensure!(path.symlink_metadata()?.is_file());
                    }
                    let cover = c
                        .upload_file(&album.cover)
                        .await
                        .map_err(|_| anyhow::anyhow!("cover file upload failed"))?;
                    let cover = crate::telegram_media::upload_cover(&c, album.peer, cover).await?;
                    let file = c
                        .upload_file(&album.video)
                        .await
                        .map_err(|_| anyhow::anyhow!("video file upload failed"))?;
                    let thumb = c
                        .upload_file(&album.thumbnail)
                        .await
                        .map_err(|_| anyhow::anyhow!("thumbnail file upload failed"))?;
                    let photo = c
                        .upload_file(&album.companion)
                        .await
                        .map_err(|_| anyhow::anyhow!("companion file upload failed"))?;
                    let video = grammers_client::media::InputVideo::new(file)
                        .mime_type("video/mp4")
                        .size(album.width, album.height)
                        .duration(album.duration)
                        .supports_streaming(true)
                        .thumb(Some(thumb));
                    crate::telegram_media::send_video_album(
                        &c,
                        album.peer,
                        video,
                        cover,
                        photo,
                        &album.caption,
                    )
                    .await?
                    .0
                }
                Request::Download {
                    peer,
                    message,
                    destination,
                    stop,
                    limit,
                } => {
                    let messages = c
                        .get_messages_by_id(peer, &[message])
                        .await
                        .map_err(|_| anyhow::anyhow!("source unavailable"))?;
                    let original = messages
                        .into_iter()
                        .next()
                        .flatten()
                        .ok_or_else(|| anyhow::anyhow!("missing source message"))?;
                    ensure!(original.id() == message && original.peer_id() == peer.id);
                    let Some(grammers_client::media::Media::Document(document)) = original.media()
                    else {
                        anyhow::bail!("missing document")
                    };
                    let parent = destination
                        .parent()
                        .ok_or_else(|| anyhow::anyhow!("missing workspace"))?;
                    let staging = tempfile::NamedTempFile::new_in(parent)?;
                    let mut output = tokio::fs::File::from_std(staging.reopen()?);
                    tokio::select!{biased; _=stop.cancelled()=>anyhow::bail!("download cancelled"),r=crate::telegram_media::download(
                        &c,
                        peer,
                        message,
                        document,
                        limit,
                        &mut output,
                    )=>r?,};
                    output.sync_all().await?;
                    drop(output);
                    staging
                        .persist_noclobber(destination)
                        .map_err(|e| e.error)?;
                    message
                }
                Request::File(peer, path) => {
                    ensure!(path.symlink_metadata()?.is_file());
                    let f = c
                        .upload_file(path)
                        .await
                        .map_err(|_| anyhow::anyhow!("upload failed"))?;
                    c.send_message(peer, InputMessage::new().document(f))
                        .await
                        .map_err(|_| anyhow::anyhow!("delivery failed"))?
                        .id()
                }
            })
        })
        .await
    }
}
#[derive(Deserialize)]
struct Contracts {
    commands: BTreeMap<String, (String, Vec<String>)>,
    callbacks: Vec<(i32, String, String, String)>,
    listeners: BTreeMap<String, Vec<i32>>,
}
pub struct Dispatch {
    commands: BTreeMap<String, String>,
    callbacks: Vec<(i32, Option<Regex>, String)>,
    listeners: BTreeMap<String, Vec<i32>>,
    bot: String,
}
fn contracts() -> Contracts {
    serde_json::from_str(include_str!("../../milestone1/contracts.json")).unwrap()
}
impl Dispatch {
    pub fn new(suffix: &str, bot: &str) -> Self {
        let c = contracts();
        let mut commands = BTreeMap::new();
        for (_, (handler, variants)) in c.commands {
            for v in variants {
                if let Some(key) = v.strip_suffix("_m1") {
                    commands.insert(format!("{key}{suffix}"), handler.clone());
                }
            }
        }
        let callbacks = c
            .callbacks
            .into_iter()
            .map(|(g, p, h, _)| (g, (p != "*").then(|| Regex::new(&p).unwrap()), h))
            .collect();
        Self {
            commands,
            callbacks,
            listeners: c.listeners,
            bot: bot.to_owned(),
        }
    }
    pub fn classify<'a>(
        &'a self,
        update: &grammers_client::update::Update,
        owner: i64,
    ) -> Option<&'a str> {
        use grammers_client::{media::Media, update::Update};
        let id = grammers_session::types::PeerId::user(owner)?;
        match update {
            Update::NewMessage(m) if !m.outgoing() && m.sender_id() == Some(id) => {
                self.command(m.text()).or_else(|| match m.media()? {
                    Media::Photo(_) => Some("photo"),
                    Media::Document(d)
                        if d.mime_type().is_some_and(|s| s.starts_with("video/")) =>
                    {
                        Some("video")
                    }
                    Media::Document(_) => Some("document"),
                    _ => None,
                })
            }
            Update::CallbackQuery(c) if c.sender_id() == id => self
                .callback(std::str::from_utf8(c.data()).ok()?)
                .map(|(_, h)| h),
            _ => None,
        }
    }
    pub fn command(&self, text: &str) -> Option<&str> {
        if text.len() > 16384 {
            return None;
        }
        let t = text.split_whitespace().next()?;
        let key = match t.split_once('@') {
            Some((k, b)) if b.eq_ignore_ascii_case(&self.bot) => k,
            Some(_) => return None,
            None => t,
        };
        self.commands
            .get(&key.to_ascii_lowercase())
            .map(String::as_str)
    }
    pub fn callback(&self, d: &str) -> Option<(i32, &str)> {
        if d.len() > 64 {
            return None;
        }
        self.callbacks
            .iter()
            .find(|(_, p, _)| p.as_ref().is_none_or(|r| r.is_match(d)))
            .map(|(g, _, h)| (*g, h.as_str()))
    }
    pub fn media(&self, key: &str) -> Option<&[i32]> {
        self.listeners.get(key).map(Vec::as_slice)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn differential() {
        let d = Dispatch::new("_m1", "FixtureBot");
        let c = contracts();
        let mut n = 0;
        for (name, (handler, variants)) in c.commands {
            for text in variants {
                assert_eq!(d.command(&text), Some(handler.as_str()), "{text}");
                n += 1;
            }
            for tail in ["_m1extra", "_m1@OtherBot", ""] {
                assert!(d.command(&format!("/{name}{tail}")).is_none())
            }
        }
        assert_eq!(n, 246);
        for (g, _, h, data) in c.callbacks {
            assert_eq!(d.callback(&data), Some((g, h.as_str())))
        }
        for (k, v) in c.listeners {
            assert_eq!(d.media(&k), Some(v.as_slice()))
        }
    }
    #[tokio::test]
    async fn cancelled_caller() {
        let g = Gate::new(1);
        let h = g.clone();
        let (tx, rx) = tokio::sync::oneshot::channel();
        let job = tokio::spawn(async move {
            h.submit(async move {
                rx.await?;
                Ok(())
            })
            .await
        });
        while g.0.available_permits() > 0 {
            tokio::task::yield_now().await
        }
        job.abort();
        let _ = job.await;
        assert!(g.submit(async { Ok(()) }).await.is_err());
        tx.send(()).unwrap();
        tokio::task::yield_now().await;
        assert!(g.submit(async { Ok(()) }).await.is_ok());
    }
}
