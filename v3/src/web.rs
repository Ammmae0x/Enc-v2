//! Loopback operations harness. Explicit route table and deny-by-default dispatch.
use crate::{
    assets::asset,
    projection::{Queue, digest},
    telegram::HistoryRequest,
};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, OriginalUri, State},
    http::{HeaderMap, Method, StatusCode as S},
    response::{
        IntoResponse, Response,
        sse::{Event, KeepAlive, Sse},
    },
};
use hmac::{Hmac, Mac};
use serde_json::{Value as V, json};
use sha2::Sha256;
use std::{
    collections::{BTreeMap, VecDeque},
    sync::{Arc, LazyLock, Mutex},
    time::{Instant, SystemTime, UNIX_EPOCH},
};
use tokio::sync::{Semaphore, broadcast, mpsc, oneshot};
use tokio_stream::{StreamExt, wrappers::BroadcastStream};
use url::Url;
type Route = (String, String, String, Vec<String>);
static ROUTES: LazyLock<Vec<Route>> =
    LazyLock::new(|| serde_json::from_str(include_str!("../../milestone3/routes.json")).unwrap());
fn pattern(p: &str) -> &str {
    if p.starts_with("/js/") {
        return "/js/{module_path:.*}";
    }
    if let Some((base, id)) = p.rsplit_once('/')
        && !id.is_empty()
        && id
            .bytes()
            .all(|v| v.is_ascii_alphanumeric() || v == b'-' || v == b'_')
    {
        match base {
            "/api/media/thumb" | "/api/media/stream" => {
                return "/api/media/{kind:stream|thumb}/{history_id}";
            }
            "/api/history/storyboard" => return "/api/history/storyboard/{history_id}",
            _ => (),
        }
    }
    p
}
fn public(p: &str) -> bool {
    matches!(
        p,
        "/healthz"
            | "/login"
            | "/login/request_code"
            | "/login/otp"
            | "/login/poll"
            | "/api/auth/telegram"
            | "/login.css"
            | "/login.js"
            | "/manifest.webmanifest"
            | "/icon.svg"
            | "/icon-192.png"
            | "/icon-512.png"
            | "/sw.js"
    )
}
fn one<'a>(h: &'a HeaderMap, k: &str) -> Option<&'a str> {
    let mut values = h.get_all(k).iter();
    let first = values.next()?.to_str().ok()?;
    if values.next().is_some() {
        None
    } else {
        Some(first)
    }
}
fn csrf(h: &HeaderMap, origin: &str) -> bool {
    one(h, "x-enc-dashboard") == Some("1")
        && (h.contains_key("origin") || h.contains_key("referer"))
        && ["origin", "referer"].iter().all(|k| {
            !h.contains_key(*k)
                || one(h, k).is_some_and(|s| {
                    !s.bytes().any(|b| b <= 32 || b == 92)
                        && Url::parse(s).is_ok_and(|u| {
                            u.username().is_empty()
                                && u.password().is_none()
                                && u.origin().ascii_serialization() == origin
                                && (*k != "origin" || s.eq_ignore_ascii_case(origin))
                        })
                })
        })
}
fn mac(key: &[u8], data: &[u8]) -> Vec<u8> {
    let mut m = Hmac::<Sha256>::new_from_slice(key).unwrap();
    m.update(data);
    m.finalize().into_bytes().to_vec()
}
pub fn telegram(raw: &str, token: &str, owner: u64, now: u64) -> Option<()> {
    if raw.len() > 8192 || token.is_empty() || owner == 0 {
        return None;
    }
    let mut fields = BTreeMap::new();
    for (k, v) in url::form_urlencoded::parse(raw.as_bytes()) {
        if fields.insert(k, v).is_some() {
            return None;
        }
    }
    let hash = fields.remove("hash")?;
    if hash.len() != 64 || !hash.bytes().all(|c| c.is_ascii_hexdigit()) {
        return None;
    }
    let sig = (0..64)
        .step_by(2)
        .map(|i| u8::from_str_radix(&hash[i..i + 2], 16))
        .collect::<Result<Vec<_>, _>>()
        .ok()?;
    let mut m = Hmac::<Sha256>::new_from_slice(&mac(b"WebAppData", token.as_bytes())).ok()?;
    m.update(
        fields
            .iter()
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join("\n")
            .as_bytes(),
    );
    m.verify_slice(&sig).ok()?;
    let at = fields.get("auth_date")?.parse::<u64>().ok()?;
    let user: V = serde_json::from_str(fields.get("user")?).ok()?;
    (now.saturating_sub(at) <= 300
        && at.saturating_sub(now) <= 60
        && user["id"].as_u64() == Some(owner))
    .then_some(())
}
pub struct Access {
    pub origin: String,
    pub keys: BTreeMap<String, String>,
    pub bot: String,
    pub owner: u64,
    pub codes: mpsc::Sender<(String, String)>,
}
#[derive(Clone)]
pub enum QueueWrite {
    Drain,
    Dedup(String),
    Managed(crate::queue_admin::Command),
}
pub struct QueueRequest {
    pub action: QueueWrite,
    pub reply: oneshot::Sender<Result<V, S>>,
}

#[derive(Clone)]
struct HistoryRead {
    pending: crate::queue_admin::Command,
    transport: Option<Arc<crate::telegram::Telegram>>,
    thumbnail: bool,
    head: bool,
    range: Option<String>,
    download: bool,
    compatible: bool,
}

#[derive(Clone)]
struct BackupRequest {
    command: crate::queue_admin::Command,
    content_type: String,
    payload: Bytes,
}

#[derive(Clone)]
struct MediaRequest {
    media: crate::media_control::MediaControl,
    path: String,
    query: BTreeMap<String, String>,
    body: V,
}

pub struct Web {
    pub forward_peer: Option<grammers_session::types::PeerRef>,
    trace: crate::diagnostics::Trace,
    pub(crate) workspace: Option<std::path::PathBuf>,
    queue_writer: Option<mpsc::Sender<QueueRequest>>,
    media: crate::media_control::MediaControl,
    telegram_media: Option<Arc<crate::telegram::Telegram>>,
    keys: crate::keys::Keys,
    pub(crate) catalog: crate::catalog::Catalog,
    access: Access,
    queue: Queue,
    sessions: BTreeMap<String, (Instant, u64)>,
    pending: Option<(String, String, Instant, bool)>,
    budget: VecDeque<(Instant, u8)>,
    audit: VecDeque<(String, u16)>,
    logs: VecDeque<V>,
    errors: VecDeque<V>,
    log_sequence: u64,
    events: broadcast::Sender<u64>,
    slots: Arc<Semaphore>,
}
pub type Shared = Arc<Mutex<Web>>;
impl Web {
    pub fn new(access: Access, queue: Queue) -> Self {
        Self {
            access,
            trace: Default::default(),
            workspace: None,
            forward_peer: None,
            queue_writer: None,
            media: Default::default(),
            telegram_media: None,
            keys: Default::default(),
            catalog: Default::default(),
            queue,
            sessions: BTreeMap::new(),
            pending: None,
            budget: VecDeque::new(),
            audit: VecDeque::new(),
            logs: VecDeque::new(),
            errors: VecDeque::new(),
            log_sequence: 0,
            events: broadcast::channel(8).0,
            slots: Arc::new(Semaphore::new(8)),
        }
    }
    pub fn set_workspace(&mut self, path: &std::path::Path) {
        self.workspace = Some(path.to_owned());
    }
    pub fn media(&self) -> crate::media_control::MediaControl {
        self.media.clone()
    }
    pub fn set_telegram_media(&mut self, transport: Arc<crate::telegram::Telegram>) {
        self.telegram_media = Some(transport);
    }
    pub fn set_queue_writer(&mut self, writer: mpsc::Sender<QueueRequest>) {
        self.queue_writer = Some(writer);
    }
    pub(crate) fn wrapped_enabled(&self) -> bool {
        self.catalog.wrapped_enabled()
    }
    pub(crate) fn adaptive_mode(&self) -> String {
        self.catalog.adaptive_mode()
    }
    pub(crate) fn has_preset(&self, name: &str) -> bool {
        let (queue, catalog) = (&self.queue, &self.catalog);
        queue.presets.iter().any(|p| p.eq_ignore_ascii_case(name)) || catalog.has_preset(name)
    }
    pub(crate) fn reclaim(&mut self, undo: bool) -> V {
        let rss = || {
            std::fs::read_to_string("/proc/self/status")
                .ok()
                .and_then(|s| {
                    s.lines()
                        .find_map(|line| line.strip_prefix("VmRSS:"))
                        .and_then(|line| line.split_whitespace().next()?.parse::<u64>().ok())
                })
                .unwrap_or(0)
                .saturating_mul(1024)
        };
        let before = rss();
        self.queue.prune();
        #[cfg(target_env = "gnu")]
        // SAFETY: malloc_trim is thread-safe and takes a byte padding count.
        let trimmed = unsafe { libc::malloc_trim(0) != 0 };
        #[cfg(not(target_env = "gnu"))]
        let trimmed = false;
        let after = rss();
        json!({"ok":true,"reason":"dashboard_ops","collected":0,"malloc_trimmed":trimmed,
            "undo_cleared":undo,"rss_before_bytes":before,"rss_after_bytes":after,"freed_bytes":before.saturating_sub(after)})
    }
    fn record_request(&mut self, route: &str, status: S) {
        // Capture an allowlisted route identity and status. User payloads,
        // URLs, credentials and arbitrary error strings never enter the log.
        if self.audit.len() == 1024 {
            self.audit.pop_front();
        }
        let tag = digest(route);
        self.audit.push_back((tag.clone(), status.as_u16()));
        self.log_sequence = self.log_sequence.saturating_add(1);
        let level = if status.is_server_error() {
            "ERROR"
        } else if status.is_client_error() {
            "WARN"
        } else {
            "INFO"
        };
        let timestamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs_f64();
        let entry = json!({"seq":self.log_sequence,"timestamp":timestamp,"level":level,
            "source":"dashboard","message":format!("Dashboard operation returned {}",status.as_u16()),"operation":tag});
        if status.is_server_error() {
            if self.errors.len() == 100 {
                self.errors.pop_front();
            }
            self.errors.push_back(entry.clone());
        }
        if self.logs.len() == 250 {
            self.logs.pop_front();
        }
        self.logs.push_back(entry);
    }
    pub(crate) fn login_decision(&mut self, key: &str, allow: bool) -> bool {
        if !self
            .pending
            .as_ref()
            .is_some_and(|(id, _, time, _)| id == key && time.elapsed().as_secs() < 300)
        {
            return false;
        }
        if allow {
            self.approve(key)
        } else {
            self.pending = None
        }
        true
    }
    pub(crate) fn log_summary(&self) -> String {
        format!(
            "{} requests, {} recent errors",
            self.log_sequence,
            self.errors.len()
        )
    }
    pub(crate) fn origin(&self) -> String {
        self.access.origin.clone()
    }
    pub fn approve(&mut self, id: &str) {
        if let Some((key, _, time, flag)) = &mut self.pending
            && key == id
            && time.elapsed().as_secs() < 300
        {
            *flag = true
        }
    }
    pub fn refresh_control(&mut self, h: &enc_state::storage::Manifest) {
        self.queue.draining = h.control.draining;
        self.queue.paused = h.control.paused;
        self.queue.armed = h.control.pause_after_current;
        self.queue.invalidate();
        self.queue.revision = h.generation as u64;
        let _ = self.events.send(self.queue.revision);
    }
    pub fn replace(&mut self, queue: Queue) {
        self.queue = queue;
        let _ = self.events.send(self.queue.revision);
    }
    fn spend(&mut self, bucket: u8, limit: usize) -> bool {
        while self
            .budget
            .front()
            .is_some_and(|r| r.0.elapsed().as_secs() >= 60)
        {
            self.budget.pop_front();
        }
        if self.budget.iter().filter(|x| x.1 == bucket).count() >= limit {
            return false;
        }
        self.budget.push_back((Instant::now(), bucket));
        true
    }
    fn issue(&mut self, remember: bool, mini: bool) -> Response {
        let ttl = if remember { 604800 } else { 3600 };
        if self.sessions.len() >= 32 {
            return S::TOO_MANY_REQUESTS.into_response();
        }
        let token = format!(
            "{:032x}{:032x}",
            rand::random::<u128>(),
            rand::random::<u128>()
        );
        self.sessions.insert(digest(&token), (Instant::now(), ttl));
        let flags = match (self.access.origin.starts_with("https:"), mini) {
            (true, true) => "Secure; SameSite=None",
            (true, false) => "Secure; SameSite=Strict",
            _ => "SameSite=Strict",
        };
        (
            [(
                "set-cookie",
                format!("enc_session={token}; Path=/; HttpOnly; Max-Age={ttl}; {flags}"),
            )],
            Json(json!({"ok":true})),
        )
            .into_response()
    }
    fn handle(
        &mut self,
        method: &Method,
        uri: &axum::http::Uri,
        h: &HeaderMap,
        body: &[u8],
    ) -> Result<Response, S> {
        let p = uri.path();
        let write = method == Method::POST;
        if (!matches!(*method, Method::GET | Method::HEAD) && !csrf(h, &self.access.origin))
            || one(h, "origin") == Some("null")
        {
            return Err(S::FORBIDDEN);
        }
        let route = pattern(p);
        let (_, _, _, roles) = ROUTES
            .iter()
            .find(|r| r.0 == method.as_str() && r.1 == route)
            .ok_or_else(|| {
                if ROUTES.iter().any(|r| r.1 == route) {
                    S::METHOD_NOT_ALLOWED
                } else {
                    S::NOT_FOUND
                }
            })?;
        self.sessions
            .retain(|_, (t, ttl)| t.elapsed().as_secs() < *ttl);
        let sid = one(h, "cookie")
            .and_then(|s| {
                s.split(';')
                    .find_map(|v| v.trim().strip_prefix("enc_session="))
            })
            .map(digest)
            .unwrap_or_default();
        let role = if public(p) {
            "public"
        } else if h.contains_key("authorization") {
            let key = one(h, "authorization")
                .and_then(|s| s.strip_prefix("Bearer "))
                .map(digest)
                .ok_or(S::UNAUTHORIZED)?;
            let Some(role) = self
                .access
                .keys
                .get(&key)
                .map(String::as_str)
                .or_else(|| self.keys.role(&key))
            else {
                return Err(if self.spend(0, 20) {
                    S::UNAUTHORIZED
                } else {
                    S::TOO_MANY_REQUESTS
                });
            };
            if role != "owner" && !roles.iter().any(|r| r == role) {
                return Err(S::FORBIDDEN);
            }
            role
        } else if self.sessions.contains_key(&sid) {
            "owner"
        } else {
            if p == "/" && one(h, "accept").is_some_and(|a| a.contains("text/html")) {
                return Ok((S::FOUND, [("location", "/login")]).into_response());
            }
            return Err(S::UNAUTHORIZED);
        }
        .to_owned();
        if write
            && !self.spend(
                if public(p) { 1 } else { 2 },
                if public(p) { 10 } else { 120 },
            )
        {
            return Err(S::TOO_MANY_REQUESTS);
        }
        if p == "/healthz" {
            return Ok(Json(json!({"status":"ok"})).into_response());
        }
        if !write && !p.starts_with("/api/") && p != "/login/poll" {
            let file = match p {
                "/" => "/index.html",
                "/login" => "/login.html",
                _ => p,
            };
            let mime = match file.rsplit('.').next() {
                Some("js") => "application/javascript",
                Some("css") => "text/css",
                Some("svg") => "image/svg+xml",
                Some("png") => "image/png",
                Some("webmanifest") => "application/manifest+json",
                _ => "text/html; charset=utf-8",
            };
            return Ok(([("content-type", mime)], asset(file).ok_or(S::NOT_FOUND)?).into_response());
        }
        if matches!(
            p,
            "/api/backup/download" | "/api/backup/restore" | "/api/queue/upload_aux"
        ) {
            let command = crate::queue_admin::Command {
                path: p.into(),
                body: V::Null,
                actor: sid.clone(),
                role,
                owner: self.access.owner,
            };
            let mut deferred = Response::new(axum::body::Body::empty());
            if p.ends_with("restore") || p.ends_with("upload_aux") {
                if h.contains_key("content-encoding") {
                    return Err(S::UNSUPPORTED_MEDIA_TYPE);
                }
                let content_type = one(h, "content-type").ok_or(S::UNSUPPORTED_MEDIA_TYPE)?;
                if !content_type.starts_with("multipart/form-data;") {
                    return Err(S::UNSUPPORTED_MEDIA_TYPE);
                }
                if self.queue_writer.is_none() {
                    return Err(S::SERVICE_UNAVAILABLE);
                }
                deferred.extensions_mut().insert(BackupRequest {
                    command,
                    content_type: content_type.into(),
                    payload: Bytes::copy_from_slice(body),
                });
            } else {
                if self.queue_writer.is_none() {
                    return Err(S::SERVICE_UNAVAILABLE);
                }
                deferred
                    .extensions_mut()
                    .insert(QueueWrite::Managed(command));
            }
            return Ok(deferred);
        }
        let q: BTreeMap<String, String> =
            url::form_urlencoded::parse(uri.query().unwrap_or("").as_bytes())
                .into_owned()
                .collect();
        let data: V = if body.is_empty() {
            json!({})
        } else if one(h, "content-type") == Some("application/x-www-form-urlencoded") {
            V::Object(
                url::form_urlencoded::parse(body)
                    .map(|(k, v)| (k.into_owned(), V::String(v.into_owned())))
                    .collect(),
            )
        } else {
            serde_json::from_slice(body).map_err(|_| S::BAD_REQUEST)?
        };
        let remember = data["remember"] == true;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs();
        if self.queue_writer.is_some()
            && (p == "/api/encode/cancel"
                || p == "/api/queue/configure"
                || write && matches!(p, "/api/settings" | "/api/settings/profile"))
        {
            let mut deferred = Response::new(axum::body::Body::empty());
            deferred
                .extensions_mut()
                .insert(QueueWrite::Managed(crate::queue_admin::Command {
                    path: p.into(),
                    body: data,
                    actor: sid,
                    role,
                    owner: self.access.owner,
                }));
            return Ok(deferred);
        }
        if matches!(
            p,
            "/api/encode/preview"
                | "/api/encode/compare"
                | "/api/encode/pause"
                | "/api/encode/resume"
                | "/api/encode/cancel"
                | "/api/queue/probe_url"
        ) {
            let mut deferred = Response::new(axum::body::Body::empty());
            deferred.extensions_mut().insert(MediaRequest {
                media: self.media(),
                path: p.to_owned(),
                query: q,
                body: data,
            });
            return Ok(deferred);
        }
        if let Some((kind, id)) = p
            .strip_prefix("/api/media/")
            .and_then(|p| p.split_once('/'))
        {
            if !matches!(kind, "stream" | "thumb") {
                return Err(S::NOT_FOUND);
            }
            if self.queue_writer.is_none() {
                return Err(S::NOT_FOUND);
            }
            let command = crate::queue_admin::Command {
                path: "/api/media/locator".into(),
                body: json!({"id":id,"original":kind=="stream"&&q.get("source").is_some_and(|s|s=="original")}),
                actor: sid.clone(),
                role,
                owner: self.access.owner,
            };
            let mut deferred = Response::new(axum::body::Body::empty());
            deferred.extensions_mut().insert(HistoryRead {
                pending: command,
                transport: self.telegram_media.clone(),
                thumbnail: kind == "thumb",
                head: *method == Method::HEAD,
                range: one(h, "range")
                    .filter(|range| range.len() <= 128)
                    .map(str::to_owned),
                download: q.get("download").is_some_and(|s| s == "1"),
                compatible: q.get("compatible").is_some_and(|s| s == "1"),
            });
            return Ok(deferred);
        }
        if let Some(id) = p.strip_prefix("/api/history/storyboard/") {
            if !crate::reports::storyboard_id(id) {
                return Err(S::BAD_REQUEST);
            }
            if !self.catalog.storyboard_enabled() {
                return Err(S::NOT_FOUND);
            }
            let mut deferred = Response::new(axum::body::Body::empty());
            deferred.extensions_mut().insert(MediaRequest {
                media: self.media(),
                path: "storyboard".into(),
                query: q,
                body: json!(id),
            });
            return Ok(deferred);
        }
        if matches!(p, "/api/wrapped" | "/api/wrapped.png") {
            let period = q.get("period").map(String::as_str).unwrap_or("weekly");
            let hide = q.get("hide_filename").is_some_and(|v| v == "1");
            if self.queue_writer.is_some() {
                let action = QueueWrite::Managed(crate::queue_admin::Command {
                    path: p.into(),
                    body: json!({"period":period,"hide":hide}),
                    actor: sid.clone(),
                    role,
                    owner: self.access.owner,
                });
                let mut deferred = Response::new(axum::body::Body::empty());
                deferred.extensions_mut().insert(action);
                return Ok(deferred);
            }
            let stats = crate::reports::wrapped(
                period,
                now as f64,
                &V::Null,
                self.wrapped_enabled(),
                &V::Null,
                hide,
            );
            return report_response(p, stats);
        }
        if crate::queue_admin::managed_path(p, write) {
            if self.queue_writer.is_some() {
                let actor = one(h, "authorization")
                    .and_then(|value| value.strip_prefix("Bearer "))
                    .map(digest)
                    .unwrap_or_else(|| sid.clone());
                let action = QueueWrite::Managed(crate::queue_admin::Command {
                    path: p.into(),
                    body: data,
                    actor,
                    role,
                    owner: self.access.owner,
                });
                let mut deferred = Response::new(axum::body::Body::empty());
                deferred.extensions_mut().insert(action);
                return Ok(deferred);
            }
            if !matches!(
                p,
                "/api/queue/pause"
                    | "/api/queue/resume"
                    | "/api/queue/pause_after_current"
                    | "/api/queue/preset"
                    | "/api/queue/remove"
                    | "/api/queue/move"
                    | "/api/queue/promote"
                    | "/api/queue/clear_idle"
                    | "/api/queue/bulk_remove"
                    | "/api/queue/sort"
                    | "/api/quarantine"
                    | "/api/ops/memory/reclaim"
                    | "/api/adaptive"
                    | "/api/adaptive/decide"
                    | "/api/workflows/dry_run"
            ) {
                return Err(S::SERVICE_UNAVAILABLE);
            }
        }
        match p{
 "/login/request_code"=>{
 if self.pending.as_ref().is_some_and(|r|r.2.elapsed().as_secs()<30){return Err(S::TOO_MANY_REQUESTS)}
 let id=format!("{:032x}",rand::random::<u128>());let code=format!("{:06}",rand::random_range(0..1000000));
 self.access.codes.try_send((id.clone(),code.clone())).map_err(|_|S::SERVICE_UNAVAILABLE)?;
 self.pending=Some((id.clone(),digest(code),Instant::now(),false));
 Ok(Json(json!({"ok":true,"challenge_id":id})).into_response())
 }
 "/login/poll"=>{
 let id=data["challenge_id"].as_str().or_else(||q.get("challenge_id").map(String::as_str));
 let pending=self.pending.as_ref().filter(|r|Some(r.0.as_str())==id&&r.2.elapsed().as_secs()<300).ok_or(S::GONE)?;
 if !pending.3{return Ok((S::ACCEPTED,Json(json!({"ok":false}))).into_response())}
 self.pending=None;Ok(self.issue(remember,false))
 }
 "/login"|"/login/otp"=>{
 let valid=data["code"].as_str().is_some_and(|s|self.pending.as_ref().is_some_and(|r|r.1==digest(s)&&r.2.elapsed().as_secs()<300));
 if valid{self.pending=None}else if !data["token"].as_str().is_some_and(|s|self.access.keys.get(&digest(s)).is_some_and(|r|r=="owner")){return Err(S::UNAUTHORIZED)}
 Ok(self.issue(remember,false))
 }
 "/api/auth/telegram"=>{telegram(data["init_data"].as_str().unwrap_or_default(),&self.access.bot,self.access.owner,now).ok_or(S::UNAUTHORIZED)?;Ok(self.issue(remember,true))}
 "/logout"=>{self.sessions.remove(&sid);Ok(([("set-cookie","enc_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")],Json(json!({"ok":true}))).into_response())}
 "/api/auth/sessions"=>Ok(Json(json!({"sessions":self.sessions.keys().map(|k|json!({"id":&k[..16],"is_current":*k==sid})).collect::<Vec<_>>()})).into_response()),
 "/api/auth/revoke"=>{if data["all"]==true{self.sessions.clear()}else{let prefix=data["session_id"].as_str().filter(|v|v.len()==16).ok_or(S::BAD_REQUEST)?;self.sessions.retain(|k,_|!k.starts_with(prefix));}Ok(Json(json!({"ok":true})).into_response())}
 "/api/keys"|"/api/keys/create"|"/api/keys/revoke"=>Ok(Json(self.keys.run(p,&data)?).into_response()),
 "/api/queue/inspect"=>{let id=q.get("id").ok_or(S::BAD_REQUEST)?;let row=self.queue.rows.iter().find(|r|&r.id==id).ok_or(S::NOT_FOUND)?;Ok(Json(json!({"revision":self.queue.revision,"item":row})).into_response())}
 "/api/ops"=>Ok(Json(json!({"queue_size":self.queue.rows.len(),"draining":self.queue.draining,"audit":self.audit,
 "sessions":self.sessions.len(),"subscribers":self.events.receiver_count(),
 "errors":self.errors.iter().rev().take(50).collect::<Vec<_>>(),"error_count":self.errors.len(),
 "logs":self.logs,"log_count":self.logs.len(),"log_seq":self.log_sequence,
 "host_health":crate::host_health::snapshot()})).into_response()),
 "/api/ops/host_health"=>Ok(Json(crate::host_health::snapshot()).into_response()),
 "/api/ops/clear_logs"=>{self.logs.clear();Ok(Json(json!({"ok":true})).into_response())}
 "/api/ops/clear_errors"=>{self.errors.clear();Ok(Json(json!({"ok":true})).into_response())}
 "/api/history/export"=>Ok(([("content-type","text/csv; charset=utf-8"),("content-disposition","attachment; filename=history.csv")],"id,name,size_bytes,media_seconds\r\n").into_response()),
 "/api/queue"=>{
 let gzip=one(h,"accept-encoding").is_some_and(|v|v.split(',').any(|s|s.trim().eq_ignore_ascii_case("gzip")));
 let (body,compressed)=self.queue.representation(&role,q,gzip).ok_or(S::BAD_REQUEST)?;
 let mut response=([("content-type","application/json"),("vary","Accept-Encoding")],body).into_response();
 if compressed{response.headers_mut().insert("content-encoding","gzip".parse().unwrap());}
 Ok(response)
 },
 "/api/overview"=>Ok(Json(json!({"queue_size":self.queue.rows.len(),"draining":self.queue.draining,"paused":self.queue.paused,"revision":self.queue.revision})).into_response()),
 "/api/stream"=>{
 let permit=self.slots.clone().try_acquire_owned().map_err(|_|S::TOO_MANY_REQUESTS)?;
 let stream=BroadcastStream::new(self.events.subscribe()).map(move|r|{let _=&permit;Ok::<_,std::convert::Infallible>(Event::default().event("refresh").data(r.map(|v|v.to_string()).unwrap_or_default()))});
 Ok(Sse::new(stream).keep_alive(KeepAlive::default()).into_response())
 }
 "/api/queue/pause"|"/api/queue/resume"|"/api/queue/pause_after_current"=>{
 if p.ends_with("current"){self.queue.armed=data["enabled"].as_bool().ok_or(S::BAD_REQUEST)?}else{self.queue.paused=p.ends_with("pause");if !self.queue.paused{self.queue.draining=false;}}
 self.queue.invalidate();let _=self.events.send(self.queue.revision);Ok(Json(json!({"ok":true,"revision":self.queue.revision})).into_response())
 }
 "/api/ops/tracemalloc"=>Ok(Json(self.trace.run(&data)?).into_response()),
 "/api/ops/cleanup"|"/api/settings/nsfw-test"=>{
 let job=if p.ends_with("cleanup"){
 crate::diagnostics::Job::Cleanup(self.workspace.clone().ok_or(S::SERVICE_UNAVAILABLE)?)
 }else{
 if data.as_object().map(|v|v.len())!=Some(1){return Err(S::BAD_REQUEST)}
 let mode=data["mode"].as_str().filter(|v|matches!(*v,"balanced"|"thorough")).ok_or(S::BAD_REQUEST)?;
 crate::diagnostics::Job::Probe(mode.into())
 };
 let mut r=Response::new(axum::body::Body::empty());r.extensions_mut().insert(job);Ok(r)
 }
 "/api/ops/memory/reclaim"=>Ok(Json(self.reclaim(false)).into_response()),
 "/api/ops/host_health/reset"=>{
 let reset=data["host"].as_str().filter(|s|s.len()<=253).and_then(crate::ingress::reset_host).ok_or(S::BAD_REQUEST)?;
 Ok(Json(json!({"ok":true,"reset":reset})).into_response())
 }
 "/api/queue/drain"|"/api/queue/dedup" if self.queue_writer.is_none()=>{
 let result=if p.ends_with("drain"){
 self.queue.draining=true;self.queue.invalidate();json!({"ok":true})
 }else{
 let mut seen=std::collections::BTreeSet::new();
 let before=self.queue.rows.len();
 let queue=!matches!(self.catalog.dedup_scope(),"history"|"history_only");
 if queue{
 for row in self.queue.rows.iter().filter(|r|r.active){seen.extend(row.duplicate_keys.iter().cloned())}
 self.queue.rows.retain(|r|{
 if !r.active&&!r.force_duplicate&&r.duplicate_keys.iter().any(|k|seen.contains(k)){return false}
 seen.extend(r.duplicate_keys.iter().cloned());true
 });
 }
 let removed=before-self.queue.rows.len();
 if removed>0{for(i,row)in self.queue.rows.iter_mut().enumerate(){row.position=i+1}self.queue.invalidate();}
 json!({"ok":true,"removed":removed,"revision":self.queue.revision})
 };
 let _=self.events.send(self.queue.revision);Ok(Json(result).into_response())
 }
 "/api/queue/drain"|"/api/queue/dedup"=>{
 let action=if p.ends_with("drain"){QueueWrite::Drain}else{QueueWrite::Dedup(self.catalog.dedup_scope().to_owned())};
 let mut response=Response::new(axum::body::Body::empty());
 response.extensions_mut().insert(action);
 Ok(response)
 }
 _=>{let revision=self.queue.revision;let result=self.catalog.run(p,write,&data,&mut self.queue)?;if revision!=self.queue.revision{let _=self.events.send(self.queue.revision);}Ok(Json(result).into_response())}
 }
    }
}
async fn dispatch(
    State(shared): State<Shared>,
    method: Method,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let (result, writer, mini) = {
        let mut web = shared.lock().unwrap();
        (
            web.handle(&method, &uri, &headers, &body),
            web.queue_writer.clone(),
            !web.access.bot.is_empty(),
        )
    };
    let mut response = match result {
        Ok(mut response)
            if response
                .extensions()
                .get::<crate::diagnostics::Job>()
                .is_some() =>
        {
            use crate::diagnostics::{Job, cleanup, probe};
            match response.extensions_mut().remove::<Job>().unwrap() {
                Job::Cleanup(root) => {
                    static LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
                    match LOCK.try_lock() {
                        Ok(guard) => match tokio::task::spawn_blocking(move || {
                            let _guard = guard;
                            cleanup(&root)
                        })
                        .await
                        {
                            Ok(Ok(report)) => Json(report).into_response(),
                            _ => S::SERVICE_UNAVAILABLE.into_response(),
                        },
                        Err(_) => S::CONFLICT.into_response(),
                    }
                }
                Job::Probe(mode) => Json(
                    probe(&mode, || {
                        let web = shared.lock().unwrap();
                        !web.queue.draining
                            && (web.queue.paused || web.queue.rows.is_empty())
                            && web.media.identify().is_null()
                            && !web.queue.rows.iter().any(|r| r.active)
                    })
                    .await,
                )
                .into_response(),
            }
        }
        Ok(mut response) if response.extensions().get::<HistoryRead>().is_some() => {
            let request = response
                .extensions_mut()
                .remove::<HistoryRead>()
                .expect("history read");
            history_read(writer, request).await
        }
        Ok(mut response) => match response.extensions_mut().remove::<QueueWrite>() {
            Some(action) => durable_write(writer, action, uri.path()).await,
            None => match response.extensions_mut().remove::<MediaRequest>() {
                Some(request) => media_request(request).await,
                None => match response.extensions_mut().remove::<BackupRequest>() {
                    Some(request) => {
                        match multipart_fields(uri.path(), &request.content_type, request.payload)
                            .await
                        {
                            Ok(fields) => {
                                durable_write(
                                    writer,
                                    QueueWrite::Managed(crate::queue_admin::Command {
                                        body: fields,
                                        ..request.command
                                    }),
                                    uri.path(),
                                )
                                .await
                            }
                            Err(status) => status.into_response(),
                        }
                    }
                    None => response,
                },
            },
        },
        Err(status) => (status, Json(json!({"error":status.canonical_reason()}))).into_response(),
    };
    if method == Method::POST {
        let mut web = shared.lock().unwrap();
        if !matches!(uri.path(), "/api/ops/clear_logs" | "/api/ops/clear_errors")
            || !response.status().is_success()
        {
            web.record_request(pattern(uri.path()), response.status());
        } else {
            if web.audit.len() == 1024 {
                web.audit.pop_front();
            }
            web.audit
                .push_back((digest(pattern(uri.path())), response.status().as_u16()));
        }
    }
    for (k, v) in [
        ("cache-control", "no-store"),
        ("x-content-type-options", "nosniff"),
        ("referrer-policy", "no-referrer"),
        ("x-frame-options", if mini { "SAMEORIGIN" } else { "DENY" }),
        (
            "content-security-policy",
            if mini {
                "default-src 'self'; script-src 'self'; object-src 'none'; style-src 'self'; img-src 'self' data: blob:; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org; base-uri 'none'; form-action 'self'"
            } else {
                "default-src 'self'; script-src 'self'; object-src 'none'; style-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            },
        ),
    ] {
        response.headers_mut().insert(k, v.parse().unwrap());
    }
    response
}
async fn multipart_fields(path: &str, content_type: &str, payload: Bytes) -> Result<V, S> {
    if path == "/api/queue/upload_aux" {
        crate::subtitle_upload::multipart(content_type, payload).await
    } else {
        crate::backup::multipart(content_type, payload).await
    }
}

async fn media_request(request: MediaRequest) -> Response {
    let result = match request.path.as_str() {
        "storyboard" => crate::reports::storyboard(request.body.as_str().unwrap_or_default())
            .await
            .map(|jpeg| ([("content-type", "image/jpeg")], jpeg).into_response())
            .map_err(|_| S::SERVICE_UNAVAILABLE),
        "/api/queue/probe_url" => crate::inspect_media::probe_request(&request.body)
            .await
            .map(|data| Json(data).into_response())
            .map_err(|_| S::BAD_REQUEST),
        "/api/encode/preview" => request.media.preview(&request.query).await,
        "/api/encode/compare" => request
            .media
            .compare(&request.query)
            .await
            .map(|body| Json(body).into_response()),
        path => request
            .media
            .change(path.rsplit('/').next().unwrap_or(""), &request.body)
            .await
            .map(|body| Json(body).into_response()),
    };
    result.unwrap_or_else(|status| status.into_response())
}

fn report_response(path: &str, value: V) -> Result<Response, S> {
    if path == "/api/backup/download" {
        let bytes = crate::backup::gzip(&value)?;
        let mut response = (
            [
                ("content-type", "application/gzip"),
                (
                    "content-disposition",
                    "attachment; filename=enc-v3-queue.json.gz",
                ),
            ],
            bytes,
        )
            .into_response();
        if let Some(warnings) = value["export_warnings"]
            .as_array()
            .filter(|items| !items.is_empty())
        {
            response.headers_mut().insert(
                "x-backup-warnings",
                warnings.len().to_string().parse().expect("header"),
            );
        }
        Ok(response)
    } else if path == "/api/wrapped.png" {
        let bytes = crate::reports::png(&value).map_err(|_| S::SERVICE_UNAVAILABLE)?;
        Ok(([("content-type", "image/png")], bytes).into_response())
    } else {
        Ok(Json(value).into_response())
    }
}

async fn history_read(
    writer: Option<mpsc::Sender<QueueRequest>>,
    request: HistoryRead,
) -> Response {
    let locator = match submit(writer, QueueWrite::Managed(request.pending)).await {
        Ok(locator) => locator,
        Err(status) => return status.into_response(),
    };
    let peer = locator["chat"]
        .as_i64()
        .and_then(grammers_session::types::PeerId::from_bot_api_dialog_id)
        .map(|id| id.to_ambient_ref());
    let message = locator["message"]
        .as_i64()
        .and_then(|id| i32::try_from(id).ok());
    let (Some(peer), Some(message)) = (peer, message) else {
        return S::NOT_FOUND.into_response();
    };
    let Some(transport) = request.transport else {
        return S::SERVICE_UNAVAILABLE.into_response();
    };
    transport
        .history_response(
            peer,
            HistoryRequest {
                message,
                thumbnail: request.thumbnail,
                head: request.head,
                range: request.range,
                download: request.download,
                compatible: request.compatible,
            },
        )
        .await
}

async fn submit(writer: Option<mpsc::Sender<QueueRequest>>, action: QueueWrite) -> Result<V, S> {
    let writer = writer.ok_or(S::SERVICE_UNAVAILABLE)?;
    let (reply, result) = oneshot::channel();
    writer
        .try_send(QueueRequest { action, reply })
        .map_err(|_| S::SERVICE_UNAVAILABLE)?;
    result.await.map_err(|_| S::SERVICE_UNAVAILABLE)?
}

async fn durable_write(
    writer: Option<mpsc::Sender<QueueRequest>>,
    action: QueueWrite,
    path: &str,
) -> Response {
    submit(writer, action)
        .await
        .and_then(|body| report_response(path, body))
        .unwrap_or_else(|status| status.into_response())
}

pub fn app(web: Shared) -> Router {
    Router::new()
        .route(
            "/api/backup/restore",
            axum::routing::post(dispatch).layer(DefaultBodyLimit::max(8 << 20)),
        )
        .route(
            "/api/queue/upload_aux",
            axum::routing::post(dispatch)
                .layer(DefaultBodyLimit::max(crate::subtitle_upload::LIMIT + 32768)),
        )
        .fallback(dispatch)
        .layer(DefaultBodyLimit::max(1024 * 1024))
        .with_state(web)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn web() -> (Web, mpsc::Receiver<(String, String)>) {
        let (tx, rx) = mpsc::channel(1);
        (
            Web::new(
                Access {
                    origin: "https://fixture.invalid".into(),
                    keys: BTreeMap::from([(digest("test"), "owner".into())]),
                    bot: String::new(),
                    owner: 1,
                    codes: tx,
                },
                Queue::default(),
            ),
            rx,
        )
    }
    #[tokio::test]
    async fn standalone_control_preserves_active_and_forced_duplicates() {
        let (mut w, _) = web();
        let mut headers = HeaderMap::new();
        for (k, v) in [
            ("authorization", "Bearer test"),
            ("origin", "https://fixture.invalid"),
            ("x-enc-dashboard", "1"),
        ] {
            headers.insert(k, v.parse().unwrap());
        }
        for i in 0..3 {
            w.queue.rows.push(crate::projection::Row::from_job(
                i + 1,
                &i.to_string(),
                &json!(["item"]),
                &json!({"file_unique_id":"same","force_dup":i==2}),
                "queued",
                i == 0,
            ));
        }
        for route in ["/api/queue/dedup", "/api/queue/drain"] {
            let r = w
                .handle(&Method::POST, &route.parse().unwrap(), &headers, b"{}")
                .unwrap();
            assert_eq!(r.status(), S::OK);
        }
        assert_eq!(w.queue.rows.len(), 2);
        assert!(w.queue.rows[0].active && w.queue.rows[1].force_duplicate && w.queue.draining);
    }
    #[test]
    fn origin_and_one_time_code() {
        let (mut web, mut mailbox) = web();
        let mut h = HeaderMap::new();
        h.insert("origin", "https://fixture.invalid".parse().unwrap());
        let req = "/login/request_code".parse().unwrap();
        assert_eq!(
            web.handle(&Method::POST, &req, &h, b"{}").unwrap_err(),
            S::FORBIDDEN
        );
        h.insert("x-enc-dashboard", "1".parse().unwrap());
        let _ = web.handle(&Method::POST, &req, &h, b"{}").unwrap();
        let (_, code) = mailbox.try_recv().unwrap();
        let body = serde_json::to_vec(&json!({"code":code})).unwrap();
        let login = "/login".parse().unwrap();
        let response = web.handle(&Method::POST, &login, &h, &body).unwrap();
        assert!(
            response.headers()["set-cookie"]
                .to_str()
                .unwrap()
                .contains("HttpOnly")
        );
        assert_eq!(
            web.handle(&Method::POST, &login, &h, &body).unwrap_err(),
            S::UNAUTHORIZED
        );
        h.append("origin", "https://fixture.invalid".parse().unwrap());
        assert!(!csrf(&h, &web.access.origin));
    }
    #[tokio::test]
    async fn circuit_reset_checks_role_csrf_and_input() {
        let (mut web, _) = web();
        web.access.keys.insert(digest("viewer"), "viewer".into());
        let mut headers = HeaderMap::new();
        headers.insert("origin", "https://fixture.invalid".parse().unwrap());
        headers.insert("authorization", "Bearer test".parse().unwrap());
        let route = "/api/ops/host_health/reset".parse().unwrap();
        let body = br#"{"host":"unseen-circuit.example.org"}"#;
        assert_eq!(
            web.handle(&Method::POST, &route, &headers, body)
                .unwrap_err(),
            S::FORBIDDEN
        );
        headers.insert("x-enc-dashboard", "1".parse().unwrap());
        headers.insert("authorization", "Bearer viewer".parse().unwrap());
        assert_eq!(
            web.handle(&Method::POST, &route, &headers, body)
                .unwrap_err(),
            S::FORBIDDEN
        );
        headers.insert("authorization", "Bearer test".parse().unwrap());
        assert_eq!(
            web.handle(&Method::POST, &route, &headers, br#"{"host":5}"#)
                .unwrap_err(),
            S::BAD_REQUEST
        );
        let response = web.handle(&Method::POST, &route, &headers, body).unwrap();
        let actual = axum::body::to_bytes(response.into_body(), 128)
            .await
            .unwrap();
        assert_eq!(
            serde_json::from_slice::<V>(&actual).unwrap(),
            json!({"ok":true,"reset":false})
        );
    }

    #[tokio::test]
    async fn operations_clear_logs_without_erasing_dashboard_audit() {
        let (mut web, _) = web();
        web.record_request("/api/encode/preview", S::BAD_GATEWAY);
        web.record_request("/api/queue/drain", S::OK);
        let web = Arc::new(Mutex::new(web));
        let mut headers = HeaderMap::new();
        headers.insert("origin", "https://fixture.invalid".parse().unwrap());
        headers.insert("authorization", "Bearer test".parse().unwrap());
        headers.insert("x-enc-dashboard", "1".parse().unwrap());
        for route in ["/api/ops/clear_errors", "/api/ops/clear_logs"] {
            let response = dispatch(
                State(web.clone()),
                Method::POST,
                OriginalUri(route.parse().unwrap()),
                headers.clone(),
                Bytes::from_static(b"{}"),
            )
            .await;
            assert_eq!(response.status(), S::OK);
        }
        let guard = web.lock().unwrap();
        assert!(guard.logs.is_empty() && guard.errors.is_empty());
        assert_eq!(guard.audit.len(), 4);
        assert_eq!(guard.log_sequence, 2);
    }

    #[tokio::test]
    async fn studio_http_has_typed_arguments_and_rejects_graph_injection() {
        let (web, _) = web();
        let web = Arc::new(Mutex::new(web));
        let mut headers = HeaderMap::new();
        headers.insert("origin", "https://fixture.invalid".parse().unwrap());
        headers.insert("authorization", "Bearer test".parse().unwrap());
        headers.insert("x-enc-dashboard", "1".parse().unwrap());
        let path = || OriginalUri("/api/studio/plan".parse().unwrap());
        let response = dispatch(
            State(web.clone()),
            Method::POST,
            path(),
            headers.clone(),
            Bytes::from_static(br#"{"denoise_preset":"light","scale_filter":"1920:1080"}"#),
        )
        .await;
        assert_eq!(response.status(), S::OK);
        let body = axum::body::to_bytes(response.into_body(), 4096)
            .await
            .unwrap();
        let doc: V = serde_json::from_slice(&body).unwrap();
        assert_eq!(
            doc["ffmpeg_args"],
            json!(["-vf", "hqdn3d=1.2:1.2:4:4,scale=1920:1080"])
        );
        let response = dispatch(
            State(web),
            Method::POST,
            path(),
            headers,
            Bytes::from_static(br#"{"scale_filter":"1280:720;movie=local"}"#),
        )
        .await;
        assert_eq!(response.status(), S::BAD_REQUEST);
    }

    #[tokio::test]
    async fn stream_capacity() {
        let (mut web, _) = web();
        let mut h = HeaderMap::new();
        h.insert("authorization", "Bearer test".parse().unwrap());
        let path = "/api/stream".parse().unwrap();
        let streams: Vec<_> = (0..8)
            .map(|_| web.handle(&Method::GET, &path, &h, b"").unwrap())
            .collect();
        assert_eq!(
            web.handle(&Method::GET, &path, &h, b"").unwrap_err(),
            S::TOO_MANY_REQUESTS
        );
        drop(streams);
        assert_eq!(web.events.receiver_count(), 0);
    }
}
