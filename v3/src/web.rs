//! Loopback operations harness. Explicit route table and deny-by-default dispatch.
use crate::{
    assets::asset,
    projection::{Queue, digest},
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
use tokio::sync::{Semaphore, broadcast, mpsc};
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
pub struct Web {
    keys: crate::keys::Keys,
    catalog: crate::catalog::Catalog,
    access: Access,
    queue: Queue,
    sessions: BTreeMap<String, (Instant, u64)>,
    pending: Option<(String, String, Instant, bool)>,
    budget: VecDeque<(Instant, u8)>,
    audit: VecDeque<(String, u16)>,
    events: broadcast::Sender<u64>,
    slots: Arc<Semaphore>,
}
pub type Shared = Arc<Mutex<Web>>;
impl Web {
    pub fn new(access: Access, queue: Queue) -> Self {
        Self {
            access,
            keys: Default::default(),
            catalog: Default::default(),
            queue,
            sessions: BTreeMap::new(),
            pending: None,
            budget: VecDeque::new(),
            audit: VecDeque::new(),
            events: broadcast::channel(8).0,
            slots: Arc::new(Semaphore::new(8)),
        }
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
 "/api/ops"=>Ok(Json(json!({"queue_size":self.queue.rows.len(),"audit":self.audit,"sessions":self.sessions.len(),"subscribers":self.events.receiver_count()})).into_response()),
 "/api/history/export"=>Ok(([("content-type","text/csv; charset=utf-8"),("content-disposition","attachment; filename=history.csv")],"id,name,size_bytes,media_seconds\r\n").into_response()),
 "/api/queue"=>{
 let gzip=one(h,"accept-encoding").is_some_and(|v|v.split(',').any(|s|s.trim().eq_ignore_ascii_case("gzip")));
 let (body,compressed)=self.queue.representation(&role,q,gzip).ok_or(S::BAD_REQUEST)?;
 let mut response=([("content-type","application/json"),("vary","Accept-Encoding")],body).into_response();
 if compressed{response.headers_mut().insert("content-encoding","gzip".parse().unwrap());}
 Ok(response)
 },
 "/api/overview"=>Ok(Json(json!({"queue_size":self.queue.rows.len(),"paused":self.queue.paused,"revision":self.queue.revision})).into_response()),
 "/api/stream"=>{
 let permit=self.slots.clone().try_acquire_owned().map_err(|_|S::TOO_MANY_REQUESTS)?;
 let stream=BroadcastStream::new(self.events.subscribe()).map(move|r|{let _=&permit;Ok::<_,std::convert::Infallible>(Event::default().event("refresh").data(r.map(|v|v.to_string()).unwrap_or_default()))});
 Ok(Sse::new(stream).keep_alive(KeepAlive::default()).into_response())
 }
 "/api/queue/pause"|"/api/queue/resume"|"/api/queue/pause_after_current"=>{
 if p.ends_with("current"){self.queue.armed=data["enabled"].as_bool().ok_or(S::BAD_REQUEST)?}else{self.queue.paused=p.ends_with("pause");}
 self.queue.invalidate();let _=self.events.send(self.queue.revision);Ok(Json(json!({"ok":true,"revision":self.queue.revision})).into_response())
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
    let mut web = shared.lock().unwrap();
    let mut response = web
        .handle(&method, &uri, &headers, &body)
        .unwrap_or_else(|s| (s, Json(json!({"error":s.canonical_reason()}))).into_response());
    if method == Method::POST {
        if web.audit.len() == 1024 {
            web.audit.pop_front();
        }
        let tag = digest(pattern(uri.path()));
        web.audit.push_back((tag, response.status().as_u16()));
    }
    let mini = !web.access.bot.is_empty();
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
pub fn app(web: Shared) -> Router {
    Router::new()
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
