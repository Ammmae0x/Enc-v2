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
pub enum Request {
    Login { token: String, hash: String },
    Check,
    Text(PeerRef, String),
    File(PeerRef, PathBuf),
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
    pub fn disconnected(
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
impl Transport for Telegram {
    async fn call(&self, r: Request) -> Result<i32> {
        let c = self.client.clone();
        let gate = if matches!(r, Request::File(..)) {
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
                Request::Text(peer, t) => {
                    ensure!(t.len() <= 4096);
                    c.send_message(peer, t)
                        .await
                        .map_err(|_| anyhow::anyhow!("send failed"))?
                        .id()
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
