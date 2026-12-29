use crate::{
    ingress,
    ops::mutate,
    projection::{Row, digest},
    web::Shared,
};
use axum::http::StatusCode as S;
use enc_state::{
    queue::{
        admission::Entry,
        dedup,
        mutations::{Action, pinned},
        scheduler::{Mode, plain},
    },
    storage::{Manifest, State},
};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    sync::{Arc, LazyLock},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

type Reply = Result<Value, S>;

struct Review {
    actor: String,
    role: String,
    action: Action,
    count: usize,
    finished: Instant,
    revision: i64,
}

#[derive(Default)]
pub struct QueueAdmin {
    pub(crate) ui: crate::interactions::Sessions,
    pub(crate) pending: Option<crate::bot_buttons::Pending>,
    pub(crate) panel: Vec<(String, String)>,
    pub shutdown: Option<bool>,
    pub upload: Option<(String, tokio_util::sync::CancellationToken)>,
    pub(crate) batch: Option<crate::bot_buttons::Batch>,
    reviews: BTreeMap<String, Review>,
}

#[derive(Clone)]
pub struct Command {
    pub path: String,
    pub body: Value,
    pub actor: String,
    pub role: String,
    pub owner: u64,
}

pub fn managed_path(path: &str, write: bool) -> bool {
    if write {
        matches!(
            path,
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
                | "/api/queue/bulk"
                | "/api/queue/enqueue"
                | "/api/queue/enqueue_bulk"
                | "/api/quarantine/replay"
                | "/api/quarantine/replay_all"
                | "/api/quarantine/clear"
                | "/api/quarantine/clear_all"
                | "/api/ops/memory/reclaim"
                | "/api/adaptive/decide"
                | "/api/workflows/dry_run"
                | "/api/workflows/save"
                | "/api/workflows/delete"
                | "/api/webhooks/save"
                | "/api/webhooks/delete"
                | "/api/webhooks/test"
                | "/api/alerts/test"
                | "/api/rss/check"
                | "/api/timelines/replay"
        )
    } else {
        matches!(
            path,
            "/api/quarantine" | "/api/adaptive" | "/api/workflows" | "/api/webhooks"
        )
    }
}

fn unavailable(_: impl std::fmt::Display) -> S {
    S::SERVICE_UNAVAILABLE
}

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}

pub(crate) fn encode(v: &Value) -> Value {
    match v {
        Value::Object(map) => json!([
            "dict",
            map.iter()
                .map(|(key, value)| json!([key, encode(value)]))
                .collect::<Vec<_>>()
        ]),
        Value::Array(items) => json!(["list", items.iter().map(encode).collect::<Vec<_>>()]),
        _ => v.clone(),
    }
}

pub(crate) fn display_id(raw: &str) -> Option<String> {
    let key: Value = serde_json::from_str(raw).ok()?;
    let key = plain(&key);
    let second = match &key[1] {
        Value::Number(n) => n.to_string(),
        Value::String(s) if s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') => {
            format!("'{s}'")
        }
        _ => return None,
    };
    Some(digest(format!("({}, {second})", key[0]))[..24].to_owned())
}

fn held_revision(head: &Manifest) -> String {
    digest(serde_json::to_vec(&head.control.quarantine).expect("manifest serializable"))[..16]
        .to_owned()
}

pub fn quarantine_view(head: &Manifest) -> Value {
    let items: Vec<_> = head.control.quarantine.iter().filter(|(_,f)|f.held).map(|(key,f)| {
        let reason=if f.record["category"]=="CORRUPT_MEDIA" { "Corrupt media" } else { "Other" };
        json!({"id":display_id(key).unwrap_or_else(||digest(key)[..24].to_owned()),
            "count":f.count,"name":f.record["name"],"error_group":reason,"reason":reason,
            "error_message":f.record["reason"].as_str().unwrap_or_default().chars().take(300).collect::<String>(),
            "err_type":f.record["err_type"],
            "timestamp":f.record.get("timestamp").unwrap_or(&f.record["failed_at"])})
    }).collect();
    json!({"revision":held_revision(head),"items":items})
}

impl QueueAdmin {
    pub(crate) fn retract(&mut self, token: &str, actor: &str) -> bool {
        if !self
            .reviews
            .get(token)
            .is_some_and(|r| r.actor == actor && r.role == "owner")
        {
            return false;
        }
        self.reviews.remove(token).is_some()
    }
    pub async fn restore_settings(db: &State, web: &Shared) -> Result<(), S> {
        let head = db.local.current().await.map_err(unavailable)?;
        let overrides = logical_value(db, &head, "overrides").await?;
        let mut staged = crate::catalog::Catalog::default();
        if let Some(map) = overrides.as_object() {
            for (key, v) in map {
                if crate::catalog::DEFAULTS["values"].get(key).is_some() {
                    staged.settings.insert(key.clone(), v.clone());
                }
            }
        }
        web.lock().unwrap().catalog.settings = staged.settings;
        Ok(())
    }

    pub async fn run(&mut self, db: &mut State, web: &Shared, command: Command) -> Reply {
        let head = db.local.current().await.map_err(unavailable)?;
        match command.path.as_str() {
            "/api/settings" | "/api/settings/profile" => {
                let mut overrides = logical_value(db, &head, "overrides").await?;
                if overrides.is_null() {
                    overrides = json!({})
                }
                let map = overrides.as_object_mut().ok_or(S::CONFLICT)?;
                let mut staged = crate::catalog::Catalog::default();
                for (k, v) in map.iter() {
                    if crate::catalog::DEFAULTS["values"].get(k).is_some() {
                        staged.settings.insert(k.clone(), v.clone());
                    }
                }
                let changes = if command.path.ends_with("profile") {
                    &crate::catalog::DEFAULTS["profile_details"]
                        [command.body["profile"].as_str().ok_or(S::BAD_REQUEST)?]
                } else {
                    &command.body
                };
                let response = staged.update(changes)?;
                map.extend(staged.settings.clone());
                write_store(db, web, "overrides", &overrides).await?;
                web.lock().unwrap().catalog.settings = staged.settings;
                Ok(response)
            }
            "/api/encode/cancel" => {
                let key = head.control.active.ok_or(S::CONFLICT)?;
                let media = web.lock().unwrap().media();
                media.cancel_owned(&key, &command.body).await?;
                let requeue = command.body["requeue"] == true;
                let action = if requeue {
                    Action::Release { key }
                } else {
                    Action::Complete { key }
                };
                let revision = mutate(db, web, action).await.map_err(unavailable)?;
                Ok(json!({"ok":true,"action":"cancel","requeue":requeue,"revision":revision}))
            }
            "/api/queue/bulk" => self.bulk(db, web, head, command).await,
            "/api/queue/enqueue" | "/api/queue/enqueue_bulk" => {
                self.enqueue(db, web, head, command).await
            }
            "/api/quarantine" => Ok(quarantine_view(&head)),
            "/api/quarantine/replay"
            | "/api/quarantine/replay_all"
            | "/api/quarantine/clear"
            | "/api/quarantine/clear_all" => self.quarantine(db, web, head, command).await,
            "/api/queue/pause"
            | "/api/queue/resume"
            | "/api/queue/pause_after_current"
            | "/api/queue/remove"
            | "/api/queue/move"
            | "/api/queue/promote"
            | "/api/queue/clear_idle"
            | "/api/queue/bulk_remove"
            | "/api/queue/sort" => queue_edit(db, web, &head, &command).await,
            "/api/queue/upload_aux" if command.body["file"]["extension"] == "torrent" => {
                let f = &command.body["file"];
                let uri = f["uri"]
                    .as_str()
                    .filter(|s| {
                        s.strip_prefix("magnet:?xt=urn:btih:").is_some_and(|h| {
                            h.len() == 40 && h.bytes().all(|b| b.is_ascii_hexdigit())
                        })
                    })
                    .ok_or(S::BAD_REQUEST)?;
                let owner = command.owner;
                let key = json!([
                    "tuple",
                    [owner, format!("web_{:024x}", rand::random::<u128>() >> 32)]
                ])
                .to_string();
                let id = display_id(&key).ok_or(S::BAD_REQUEST)?;
                let row = Entry {
                    key,
                    entry: json!([
                        "list",
                        [
                            f["name"],
                            ["tuple", [owner, null]],
                            [
                                "tuple",
                                [
                                    null,
                                    null,
                                    ["tuple", ["aria2", "None"]],
                                    null,
                                    ["tuple", [true, uri]]
                                ]
                            ]
                        ]
                    ])
                    .to_string(),
                    metadata: Some(
                        encode(&json!({"source":"web","source_chat_id":owner,"priority":1}))
                            .to_string(),
                    ),
                    batch: None,
                };
                let revision = mutate(db, web, Action::Enqueue(row))
                    .await
                    .map_err(unavailable)?;
                Ok(json!({"ok":true,"id":id,"revision":revision}))
            }
            "/api/queue/upload_aux" | "/api/queue/configure" | "/api/queue/preset" => {
                let configure = !command.path.ends_with("upload_aux");
                let body = command.body;
                let mode = body["mode"].as_str().unwrap_or("softsub");
                if !matches!(mode, "softsub" | "hardsub") {
                    return Err(S::BAD_REQUEST);
                }
                if body.get("revision").is_some()
                    && body["revision"]
                        .as_i64()
                        .or_else(|| body["revision"].as_str()?.parse::<i64>().ok())
                        != Some(head.generation)
                {
                    return Err(S::CONFLICT);
                }
                let id = body["job_id"]
                    .as_str()
                    .or_else(|| body["id"].as_str())
                    .ok_or(S::BAD_REQUEST)?;
                let options = if configure {
                    if body.get("revision").is_none() {
                        return Err(S::CONFLICT);
                    }
                    let mut opts = body
                        .get("options")
                        .unwrap_or(&body)
                        .as_object()
                        .cloned()
                        .ok_or(S::BAD_REQUEST)?;
                    for field in ["id", "revision", "job_id"] {
                        opts.remove(field);
                    }
                    if opts.is_empty()
                        || opts.keys().any(|k| {
                            !matches!(
                                k.as_str(),
                                "studio"
                                    | "trim_from"
                                    | "trim_to"
                                    | "crop"
                                    | "audio_map"
                                    | "sub_map"
                                    | "preset"
                                    | "subtitle_mode"
                                    | "ladder"
                                    | "rename"
                                    | "target_size"
                                    | "spoiler"
                                    | "auto_sub_mode"
                                    | "auto_sub_profile"
                            )
                        })
                    {
                        return Err(S::BAD_REQUEST);
                    }
                    let mut opts = Value::Object(opts);
                    crate::intake_options::normalize(&mut opts)?;
                    if opts["rename"] == "" {
                        opts["rename"] = Value::Null
                    } else if !opts["rename"].is_null() {
                        local_name(&opts, "")?;
                    }
                    if opts["preset"] == "" {
                        opts["preset"] = Value::Null
                    } else if !opts["preset"].is_null()
                        && !opts["preset"]
                            .as_str()
                            .is_some_and(|s| web.lock().unwrap().has_preset(s))
                    {
                        return Err(S::BAD_REQUEST);
                    }

                    if !opts["studio"].is_null() && !opts["studio"].is_object() {
                        return Err(S::BAD_REQUEST);
                    }
                    crate::encode::from_metadata(&opts).map_err(|_| S::BAD_REQUEST)?;
                    opts
                } else {
                    json!({"subtitle_mode":mode,"subtitle_asset":body["file"]})
                };
                let keys: Vec<String> = sqlx::query_scalar(
                    "SELECT key FROM jobs WHERE epoch=? ORDER BY pos LIMIT 25001",
                )
                .bind(&head.epoch)
                .fetch_all(&db.local.readers)
                .await
                .map_err(unavailable)?;
                let key = keys
                    .into_iter()
                    .find(|key| display_id(key).as_deref() == Some(id))
                    .ok_or(S::CONFLICT)?;
                let mut conn = db.local.readers.acquire().await.map_err(unavailable)?;
                if pinned(&mut conn, &head)
                    .await
                    .map_err(unavailable)?
                    .contains(&key)
                {
                    return Err(S::CONFLICT);
                }
                drop(conn);
                let revision = mutate(
                    db,
                    web,
                    Action::StudioOptions {
                        key,
                        now: now(),
                        options,
                    },
                )
                .await
                .map_err(unavailable)?;
                Ok(json!({"ok":true,"revision":revision}))
            }
            "/api/media/locator" => {
                let history = logical_value(db, &head, "history").await?;
                let id = command.body["id"].as_str().ok_or(S::NOT_FOUND)?;
                let row = history["records"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .rev()
                    .find(|row| {
                        if row["history_id"] == id {
                            return true;
                        }
                        let field = |key: &str| match &row[key] {
                            Value::String(v) => v.to_owned(),
                            Value::Null => "None".to_owned(),
                            v => v.to_string(),
                        };
                        let token = digest(format!(
                            "{}:{}:{}",
                            field("output_chat"),
                            field("output_msg"),
                            field("timestamp")
                        ));
                        &token[..24] == id
                    })
                    .ok_or(S::NOT_FOUND)?;
                let (chat, msg) = if command.body["original"] == true {
                    ("source_chat", "source_msg")
                } else {
                    ("output_chat", "output_msg")
                };
                let integer = |key: &str| {
                    row[key]
                        .as_i64()
                        .or_else(|| row[key].as_str()?.trim().parse().ok())
                };
                let chat = integer(chat).filter(|id| *id != 0).ok_or(S::NOT_FOUND)?;
                let message = integer(msg)
                    .filter(|id| (1..=i64::from(i32::MAX)).contains(id))
                    .ok_or(S::NOT_FOUND)?;
                Ok(json!({"chat":chat,"message":message}))
            }
            "/api/backup/download" => crate::backup::export(db, &head).await,
            "/api/backup/restore" => crate::backup::restore(db, web, &head, command.body).await,
            "/api/wrapped" | "/api/wrapped.png" => {
                let history = logical_value(db, &head, "history").await?;
                let calibration = logical_value(db, &head, "adaptive_calibration").await?;
                let (enabled, mode) = {
                    let web = web.lock().unwrap();
                    (web.wrapped_enabled(), web.adaptive_mode())
                };
                let summary = crate::adaptive::snapshot(&mode, &calibration);
                Ok(crate::reports::wrapped(
                    command.body["period"].as_str().unwrap_or("weekly"),
                    now(),
                    &history,
                    enabled,
                    &summary["accuracy_pct"],
                    command.body["hide"] == true,
                ))
            }
            "/api/timelines/replay" => {
                if !command.body["crf"].is_null()
                    && command.body["crf"].as_str() != Some("")
                    && !command.body["crf"]
                        .as_f64()
                        .or_else(|| command.body["crf"].as_str()?.parse().ok())
                        .is_some_and(|n| (0.0..=51.).contains(&n))
                {
                    return Err(S::BAD_REQUEST);
                }
                let timeline = logical_value(db, &head, "job_timelines").await?;
                crate::reports::replay_spec(&command.body, &timeline).ok_or(S::NOT_FOUND)
            }
            "/api/adaptive" => {
                let calibration = logical_value(db, &head, "adaptive_calibration").await?;
                let mode = web.lock().unwrap().adaptive_mode();
                Ok(crate::adaptive::snapshot(&mode, &calibration))
            }
            "/api/adaptive/decide" => {
                let history = logical_value(db, &head, "history").await?;
                let calibration = logical_value(db, &head, "adaptive_calibration").await?;
                crate::adaptive::decide(&command.body, &history, &calibration)
                    .map_err(|_| S::BAD_REQUEST)
            }
            "/api/workflows" => {
                let value = logical_value(db, &head, "workflows").await?;
                let rows = value.as_array().map(Vec::as_slice).unwrap_or(&[]);
                Ok(json!({"items":rows,"workflows":rows,"total":rows.len()}))
            }
            "/api/workflows/save" | "/api/workflows/delete" => {
                self.workflow(db, web, &head, command).await
            }
            "/api/webhooks"
            | "/api/webhooks/save"
            | "/api/webhooks/delete"
            | "/api/webhooks/test" => self.webhook(db, web, &head, command).await,
            "/api/alerts/test" => self.alert(db, &head, &command.body).await,
            "/api/rss/check" => {
                let feeds = logical_value(db, &head, "rss").await?;
                if feeds.as_object().is_none_or(serde_json::Map::is_empty) {
                    Ok(
                        json!({"ok":true,"started":false,"running":false,"message":"No RSS feeds configured"}),
                    )
                } else {
                    // The disconnected rehearsal has no RSS chat destination.
                    Err(S::BAD_REQUEST)
                }
            }
            "/api/workflows/dry_run" => {
                let stored = logical_value(db, &head, "workflows").await?;
                let rules = stored.as_array().map(Vec::as_slice).unwrap_or(&[]);
                let mut items = Vec::new();
                if command.body["items"].is_null() {
                    match command.body["source"].as_str().unwrap_or("queue") {
                        "history" => {
                            items = logical_value(db, &head, "history").await?["records"]
                                .as_array()
                                .cloned()
                                .unwrap_or_default()
                        }
                        "queue" => items = snapshot_items(db, &head).await?,
                        _ => return Err(S::BAD_REQUEST),
                    }
                }
                crate::workflow::dry_run(&command.body, rules, &items).map_err(|_| S::BAD_REQUEST)
            }
            "/api/ops/memory/reclaim" => self.reclaim(db, web).await,
            _ => Err(S::NOT_FOUND),
        }
    }

    async fn workflow(
        &self,
        db: &mut State,
        web: &Shared,
        head: &Manifest,
        command: Command,
    ) -> Reply {
        let data = command.body;
        let mut rules = logical_value(db, head, "workflows")
            .await?
            .as_array()
            .cloned()
            .unwrap_or_default();
        let id = data["id"].as_str().ok_or(S::BAD_REQUEST)?;
        let current = rules.iter().position(|rule| rule["id"] == id);
        let response = if command.path.ends_with("/delete") {
            let Some(i) = current else {
                return Ok(json!({"ok":true,"deleted":false}));
            };
            rules.remove(i);
            json!({"ok":true,"deleted":true})
        } else {
            crate::workflow::validate(&data).map_err(|_| S::BAD_REQUEST)?;
            if let Some(i) = current {
                rules[i] = data.clone()
            } else {
                if rules.len() >= 64 {
                    return Err(S::BAD_REQUEST);
                }
                rules.push(data.clone())
            }
            json!({"ok":true,"workflow":data})
        };
        write_store(db, web, "workflows", &Value::Array(rules)).await?;
        Ok(response)
    }

    async fn webhook(
        &self,
        db: &mut State,
        web: &Shared,
        head: &Manifest,
        command: Command,
    ) -> Reply {
        use crate::notifications::{EVENTS, FORMATS, deliver, name, payload};
        let stored = logical_value(db, head, "webhooks").await?;
        let mut hooks = stored.as_object().cloned().unwrap_or_default();
        if command.path == "/api/webhooks" {
            let items:Vec<_>=hooks.iter().map(|(name,hook)|json!({
                "name":name,"format":hook["format"],"enabled":hook["enabled"],"events":hook["events"],
                "url":hook["url"].as_str().and_then(|url|ingress::parse(url).ok()).and_then(|url|url.host_str().map(str::to_owned)),
                "secret":if hook["secret"].as_str().is_some_and(|s|!s.is_empty()) {"••••••••"}else{""}
            })).collect();
            return Ok(
                json!({"items":items,"total":items.len(),"formats":FORMATS,"events":EVENTS}),
            );
        }
        let data = &command.body;
        let key = name(&data["name"]).ok_or(S::BAD_REQUEST)?;
        let old = hooks.get(key).cloned();
        match command.path.as_str() {
            "/api/webhooks/test" => {
                let old = old.ok_or(S::NOT_FOUND)?;
                let target = old["url"].as_str().ok_or(S::BAD_REQUEST)?.to_owned();
                let url = ingress::parse(&target).map_err(|_| S::BAD_REQUEST)?;
                if url.scheme() != "https" {
                    return Err(S::BAD_REQUEST);
                }
                let (body, signature) = payload(
                    old["format"].as_str().unwrap_or("json"),
                    old["secret"].as_str().unwrap_or_default(),
                    &json!({"event":"test","timestamp":now()}),
                )
                .map_err(|_| S::BAD_REQUEST)?;
                static DISPATCH: LazyLock<Arc<tokio::sync::Semaphore>> =
                    LazyLock::new(|| Arc::new(tokio::sync::Semaphore::new(8)));
                let permit = DISPATCH
                    .clone()
                    .try_acquire_owned()
                    .map_err(|_| S::SERVICE_UNAVAILABLE)?;
                tokio::spawn(async move {
                    let _permit = permit;
                    let _ = deliver(&target, body, "application/json", signature.as_deref()).await;
                });
                return Ok(json!({"ok":true,"queued":true}));
            }
            "/api/webhooks/delete" => {
                hooks.remove(key).ok_or(S::NOT_FOUND)?;
            }
            "/api/webhooks/save" => {
                if old.is_none() && hooks.len() >= 24 {
                    return Err(S::BAD_REQUEST);
                }
                let old = old.unwrap_or(Value::Null);
                let target = data["url"]
                    .as_str()
                    .or_else(|| old["url"].as_str())
                    .ok_or(S::BAD_REQUEST)?;
                let url = ingress::parse(target).map_err(|_| S::BAD_REQUEST)?;
                if url.scheme() != "https" {
                    return Err(S::BAD_REQUEST);
                }
                ingress::resolve(&url).await.map_err(|_| S::BAD_REQUEST)?;
                let format = data
                    .get("format")
                    .or_else(|| old.get("format"))
                    .map(|format| format.as_str().ok_or(S::BAD_REQUEST))
                    .transpose()?
                    .unwrap_or("json");
                if !FORMATS.contains(&format) {
                    return Err(S::BAD_REQUEST);
                }
                let events = data
                    .get("events")
                    .or_else(|| old.get("events"))
                    .cloned()
                    .unwrap_or_else(|| json!(EVENTS));
                let events = events
                    .as_array()
                    .filter(|events| {
                        !events.is_empty()
                            && events.len() <= EVENTS.len()
                            && events
                                .iter()
                                .all(|event| event.as_str().is_some_and(|s| EVENTS.contains(&s)))
                    })
                    .ok_or(S::BAD_REQUEST)?;
                let enabled = data
                    .get("enabled")
                    .or_else(|| old.get("enabled"))
                    .map(|v| v.as_bool().ok_or(S::BAD_REQUEST))
                    .transpose()?
                    .unwrap_or(true);
                let secret = data
                    .get("secret")
                    .map(|secret| {
                        secret
                            .as_str()
                            .filter(|s| s.len() <= 512)
                            .ok_or(S::BAD_REQUEST)
                    })
                    .transpose()?;
                let secret = match secret {
                    Some(value) if value != "••••••••" => value,
                    _ if old["url"] == target => old["secret"].as_str().unwrap_or_default(),
                    _ => "",
                };
                hooks.insert(key.to_owned(),json!({"name":key,"url":url.as_str(),"format":format,"events":events,"enabled":enabled,"secret":secret}));
            }
            _ => return Err(S::NOT_FOUND),
        }
        write_store(db, web, "webhooks", &Value::Object(hooks)).await?;
        Ok(json!({"ok":true}))
    }

    async fn alert(&self, db: &State, head: &Manifest, data: &Value) -> Reply {
        let key = crate::notifications::name(&data["name"]).ok_or(S::BAD_REQUEST)?;
        let rules = logical_value(db, head, "alerts_hub").await?;
        let rule = rules.get(key).ok_or(S::NOT_FOUND)?;
        let channel = rule["channel"].as_str().ok_or(S::BAD_REQUEST)?;
        if channel == "telegram" {
            // No authenticated destination is configured on this rehearsal.
            return Ok(json!({"ok":true,"delivered":false}));
        }
        let target = rule["target"].as_str().ok_or(S::BAD_REQUEST)?;
        let text = "Test alert from Enc-v2 Alerts Hub";
        let message = format!("[Enc-v2 · INFO · test] {text}");
        let (body, sig, kind) = match channel {
            "discord" => (
                serde_json::to_vec(&json!({"content":message,"allowed_mentions":{"parse":[]}}))
                    .map_err(unavailable)?,
                None,
                "application/json",
            ),
            "ntfy" => (message.into_bytes(), None, "text/plain; charset=utf-8"),
            "webhook" => {
                let (body, sig) = crate::notifications::payload(
                    "json",
                    rule["secret"].as_str().unwrap_or_default(),
                    &json!({"event":"test","severity":"info","message":text,"timestamp":now()}),
                )
                .map_err(unavailable)?;
                (body, sig, "application/json")
            }
            _ => return Err(S::BAD_REQUEST),
        };
        let delivered = crate::notifications::deliver(target, body, kind, sig.as_deref())
            .await
            .unwrap_or(false);
        Ok(json!({"ok":true,"delivered":delivered}))
    }

    async fn bulk(
        &mut self,
        db: &mut State,
        web: &Shared,
        head: Manifest,
        command: Command,
    ) -> Reply {
        let data = &command.body;
        let time = Instant::now();
        self.reviews.retain(|_, r| r.finished > time);
        if let Some(token) = data.get("review") {
            let token = token.as_str().ok_or(S::CONFLICT)?;
            let review = self
                .reviews
                .get(token)
                .filter(|r| r.actor == command.actor && r.role == command.role)
                .ok_or(S::CONFLICT)?;
            if review.revision != head.generation {
                self.reviews.remove(token);
                return Err(S::CONFLICT);
            }
            let review = self.reviews.remove(token).expect("review exists");
            let revision = mutate(db, web, review.action).await.map_err(unavailable)?;
            return Ok(json!({"ok":true,"affected":review.count,"revision":revision}));
        }
        let op = data["action"]
            .as_str()
            .filter(|s| {
                matches!(
                    *s,
                    "top" | "pri" | "pause" | "resume" | "dedup" | "retry_transient"
                )
            })
            .ok_or(S::BAD_REQUEST)?;
        if op == "retry_transient" {
            if !matches!(command.role.as_str(), "admin" | "owner") {
                return Err(S::FORBIDDEN);
            }
            if !data["ids"].is_null() {
                return Err(S::BAD_REQUEST);
            }
            if data["revision"].as_i64() != Some(head.generation) {
                return Err(S::CONFLICT);
            }
            let filters = filters(data.get("filters"))?;
            let mut keys = vec![];
            for (key, record) in &head.control.transient {
                let value = |field: &str| {
                    serde_json::from_str(record[field].as_str().unwrap_or("null"))
                        .map(|v| plain(&v))
                        .map_err(unavailable)
                };
                let entry = value("job_entry")?;
                let meta = value("queue_meta")?;
                if !Row::from_job(0, "", &entry, &meta, "failed", false).matches(&filters) {
                    continue;
                }
                if let Some(raw) = entry[2][4][1].as_str().filter(|s| !s.is_empty()) {
                    let url = ingress::parse(raw).map_err(|_| S::BAD_REQUEST)?;
                    ingress::resolve(&url).await.map_err(|_| S::BAD_REQUEST)?;
                }
                keys.push(key.clone());
            }
            if keys.is_empty() {
                return Ok(json!({"review":null,"count":0,"revision":head.generation}));
            }
            let count = keys.len();
            return self.review(
                command,
                head.generation,
                count,
                Action::RetryTransient { keys },
            );
        }
        let priority = match (op, data["priority"].as_str()) {
            ("pri", Some("high")) => json!(2),
            ("pri", Some("normal")) => json!(1),
            ("pri", Some("low")) => json!(0),
            ("pri", _) => return Err(S::BAD_REQUEST),
            _ => Value::Null,
        };
        let filters = filters(data.get("filters"))?;
        let ids = data
            .get("ids")
            .map(|ids| {
                ids.as_array()
                    .filter(|items| items.len() <= 5000)
                    .ok_or(S::BAD_REQUEST)?
                    .iter()
                    .map(|id| id.as_str().ok_or(S::BAD_REQUEST))
                    .collect::<Result<BTreeSet<_>, _>>()
            })
            .transpose()?;
        if data["revision"].as_i64() != Some(head.generation) {
            return Err(S::CONFLICT);
        }
        let mut conn = db.local.readers.acquire().await.map_err(unavailable)?;
        let pins = pinned(&mut conn, &head).await.map_err(unavailable)?;
        let duplicates = if op == "dedup" {
            Some(
                dedup::duplicates(&mut conn, &head, "queue_only")
                    .await
                    .map_err(unavailable)?
                    .into_iter()
                    .collect::<BTreeSet<_>>(),
            )
        } else {
            None
        };
        let mut rows=sqlx::query_as::<_,(String,String,Option<String>)>(
            "SELECT q.key,q.value,m.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.store='queue_meta' AND m.key=q.key WHERE q.epoch=? AND q.store='queue' ORDER BY q.pos"
        ).bind(&head.epoch).fetch(&mut *conn);
        use futures_util::TryStreamExt;
        let mut keys = Vec::new();
        while let Some((key, value, metadata)) = rows.try_next().await.map_err(unavailable)? {
            let meta = plain(
                &serde_json::from_str(metadata.as_deref().unwrap_or("null"))
                    .map_err(unavailable)?,
            );
            let paused = enc_state::queue::scheduler::truth(&meta["host_paused"]);
            if head.control.owns(&key)
                || (pins.contains(&key) && !(paused && op == "resume"))
                || (op == "pause" && paused)
                || (op == "resume" && !paused)
                || ids
                    .as_ref()
                    .is_some_and(|ids| display_id(&key).is_none_or(|id| !ids.contains(id.as_str())))
                || duplicates.as_ref().is_some_and(|ids| !ids.contains(&key))
            {
                continue;
            }
            let entry = plain(&serde_json::from_str(&value).map_err(unavailable)?);
            let row = Row::from_job(
                0,
                "",
                &entry,
                &meta,
                if paused { "paused" } else { "queued" },
                false,
            );
            if row.matches(&filters) {
                keys.push(key);
                if keys.len() > 5000 {
                    return Err(S::BAD_REQUEST);
                }
            }
        }
        if keys.is_empty() {
            return Ok(json!({"review":null,"count":0,"revision":head.generation}));
        }
        let count = keys.len();
        let action = Action::Bulk {
            keys,
            kind: if op == "dedup" {
                "del".into()
            } else {
                op.into()
            },
            now: now(),
            mode: Mode::Fifo,
            value: priority,
        };
        self.review(command, head.generation, count, action)
    }
    fn review(&mut self, command: Command, revision: i64, count: usize, action: Action) -> Reply {
        let time = Instant::now();
        if self.reviews.len() == 8
            && let Some(oldest) = self
                .reviews
                .iter()
                .min_by_key(|(_, r)| r.finished)
                .map(|(key, _)| key.clone())
        {
            self.reviews.remove(&oldest);
        }
        let token = format!("{:032x}", rand::random::<u128>());
        self.reviews.insert(
            token.clone(),
            Review {
                actor: command.actor,
                role: command.role,
                action,
                count,
                revision,
                finished: time + Duration::from_secs(600),
            },
        );
        Ok(json!({"review":token,"count":count,"revision":revision}))
    }

    async fn quarantine(
        &self,
        db: &mut State,
        web: &Shared,
        head: Manifest,
        command: Command,
    ) -> Reply {
        let all = command.path.ends_with("_all");
        let clear = command.path.contains("/clear");
        let data = &command.body;
        if data["revision"].as_str() != Some(held_revision(&head).as_str()) {
            return Err(S::CONFLICT);
        }
        if (all || clear) && data["confirm"] != true {
            return Err(S::BAD_REQUEST);
        }
        let held: Vec<_> = head
            .control
            .quarantine
            .iter()
            .filter(|(key, f)| {
                f.held
                    && (all
                        || data["id"].as_str()
                            == Some(
                                display_id(key)
                                    .unwrap_or_else(|| digest(key)[..24].to_owned())
                                    .as_str(),
                            ))
            })
            .collect();
        if held.is_empty() {
            return Err(S::CONFLICT);
        }
        let mut jobs = Vec::new();
        let mut keys = Vec::new();
        for (key, failure) in held {
            if head.control.owns(key) {
                return Err(S::CONFLICT);
            }
            if clear {
                keys.push(key.clone());
                continue;
            }
            let Some(entry) = failure.record.get("job_entry").and_then(Value::as_array) else {
                continue;
            };
            if entry.len() < 3
                || !entry[0].is_string()
                || !entry[1].is_array()
                || !entry[2].is_array()
            {
                continue;
            }
            // V2 requires renewed file selection on batch replay.
            if entry[2]
                .get(2)
                .is_some_and(|mode| mode[0] == "batch" || mode[0] == "qbit" || mode[0] == "aria2")
            {
                continue;
            }
            let raw_url = entry
                .get(2)
                .and_then(|v| v.get(4))
                .and_then(|v| v.get(1))
                .and_then(Value::as_str);
            if let Some(raw_url) = raw_url.filter(|s| !s.is_empty()) {
                let url = ingress::parse(raw_url).map_err(|_| S::BAD_REQUEST)?;
                ingress::resolve(&url).await.map_err(|_| S::BAD_REQUEST)?;
            }
            let mut metadata = failure.record["queue_meta"]
                .as_object()
                .cloned()
                .unwrap_or_default();
            for field in [
                "retry",
                "skip",
                "retry_crf",
                "target_size",
                "target_size_bytes",
                "aux_subtitle_path",
                "subtitle_path",
            ] {
                metadata.remove(field);
            }
            jobs.push((
                key.clone(),
                Entry {
                    key: key.clone(),
                    entry: encode(&Value::Array(entry.clone())).to_string(),
                    metadata: Some(encode(&Value::Object(metadata)).to_string()),
                    batch: None,
                },
            ));
        }
        let count = if clear { keys.len() } else { jobs.len() };
        if count == 0 {
            return Err(S::CONFLICT);
        }
        let action = if clear {
            Action::QuarantineClear { keys }
        } else {
            Action::QuarantineReplay { jobs }
        };
        mutate(db, web, action).await.map_err(unavailable)?;
        let message = if clear {
            format!("Cleared {count} quarantined jobs.")
        } else {
            format!("Requeued {count} quarantined jobs.")
        };
        Ok(if all {
            json!({"ok":true,"message":message})
        } else {
            json!({"message":message})
        })
    }

    async fn enqueue(
        &self,
        db: &mut State,
        web: &Shared,
        head: Manifest,
        command: Command,
    ) -> Reply {
        let data = &command.body;
        let bulk = command.path.ends_with("_bulk");
        let urls = if bulk {
            data["urls"]
                .as_array()
                .filter(|items| (1..=100).contains(&items.len()))
                .ok_or(S::BAD_REQUEST)?
                .clone()
        } else {
            vec![data["url"].clone()]
        };
        let mut extra = json!({});
        for field in ["ladder", "target_size"] {
            if let Some(v) = data.get(field) {
                extra[field] = v.clone();
            }
        }
        crate::intake_options::normalize(&mut extra)?;
        let collection = data["collection"] == true || data["expand_collections"] == true;
        let urls = if collection {
            if bulk || data["yt"] == false {
                return Err(S::BAD_REQUEST);
            }
            let result = crate::extract::extract(
                std::path::Path::new("python3"),
                std::path::Path::new("milestone4/worker.py"),
                data["url"].as_str().ok_or(S::BAD_REQUEST)?,
            )
            .await
            .map_err(|_| S::BAD_GATEWAY)?;
            result["entries"]
                .as_array()
                .filter(|a| (1..=100).contains(&a.len()))
                .ok_or(S::BAD_GATEWAY)?
                .iter()
                .take(if data["first_ten"] == true { 10 } else { 100 })
                .map(|v| v["url"].clone())
                .collect()
        } else {
            urls
        };
        let mut mode = "direct";
        for field in ["yt", "allow_duplicate"] {
            if data.get(field).is_some_and(|v| !v.is_boolean()) {
                return Err(S::BAD_REQUEST);
            }
        }
        let allow_duplicate = data["allow_duplicate"] == true;
        let preset = data["preset"].as_str().filter(|name| !name.is_empty());
        if !data["preset"].is_null() && !data["preset"].is_string() {
            return Err(S::BAD_REQUEST);
        }
        if let Some(preset) = preset
            && !web.lock().unwrap().has_preset(preset)
        {
            return Err(S::BAD_REQUEST);
        }
        let mut seen = BTreeSet::new();
        if !allow_duplicate {
            let rows:Vec<String>=sqlx::query_scalar("SELECT value FROM records WHERE epoch=? AND store='queue' ORDER BY pos LIMIT 25001")
                .bind(&head.epoch).fetch_all(&db.local.readers).await.map_err(unavailable)?;
            if rows.len() > 25000 {
                return Err(S::SERVICE_UNAVAILABLE);
            }
            for row in rows {
                let entry = plain(&serde_json::from_str(&row).map_err(unavailable)?);
                if let Some(key) = entry[2][4][1].as_str().and_then(dedup::url_key) {
                    seen.insert(key);
                }
            }
        }
        let mut entries = Vec::new();
        let mut ids = Vec::new();
        let mut names = Vec::new();
        let mut skipped = 0;
        for raw in urls {
            let url =
                ingress::parse(raw.as_str().ok_or(S::BAD_REQUEST)?).map_err(|_| S::BAD_REQUEST)?;
            ingress::resolve(&url).await.map_err(|_| S::BAD_REQUEST)?;
            if !allow_duplicate && dedup::url_key(url.as_str()).is_some_and(|key| !seen.insert(key))
            {
                skipped += 1;
                continue;
            }
            let name = local_name(data, url.path())?;
            let yt = !collection
                && data["yt"]
                    .as_bool()
                    .unwrap_or_else(|| url.domain().and_then(ingress::policy).is_some());
            let mut meta = extra.clone();
            if yt {
                mode = "ytdlp";
                meta["yt_height"] = crate::intake_options::quality(&data["quality"])?;
                meta["yt_url"] = json!(url.as_str());
            }
            meta["source"] = json!("web");
            meta["priority"] = json!(1);
            meta["source_chat_id"] = json!(command.owner);
            meta["source_url"] = json!(url.as_str());
            meta["force_dup"] = json!(allow_duplicate);
            if let Some(preset) = preset {
                meta["preset"] = json!(preset);
            }
            if let Some(id) = dedup::url_key(url.as_str()) {
                meta["file_unique_id"] = json!(id);
            }
            let engine = if yt { "yt-dlp" } else { "aria2" };
            let key = json!([
                "tuple",
                [
                    command.owner,
                    format!("web_{:032x}", rand::random::<u128>())
                ]
            ])
            .to_string();
            ids.push(display_id(&key).ok_or(S::INTERNAL_SERVER_ERROR)?);
            names.push(name.clone());
            entries.push(Entry {
                key,
                entry: json!([
                    "list",
                    [
                        name,
                        ["tuple", [command.owner, null]],
                        [
                            "tuple",
                            [
                                null,
                                null,
                                ["tuple", [engine, "None"]],
                                null,
                                ["tuple", [true, url.as_str()]]
                            ]
                        ]
                    ]
                ])
                .to_string(),
                metadata: Some(encode(&meta).to_string()),
                batch: None,
            });
        }
        if !bulk && !collection && skipped != 0 {
            return Ok(
                json!({"ok":true,"duplicate":true,"enqueued":0,"duplicates_skipped":1,
                "detected_mode":mode,"revision":head.generation,"name":null,
                "message":"Duplicate URL skipped (already in queue or history)."}),
            );
        }
        let revision = if entries.is_empty() {
            head.generation
        } else {
            mutate(db, web, Action::EnqueueMany { entries })
                .await
                .map_err(unavailable)?
        };
        Ok(
            json!({"ok":true,"detected_mode":mode,"collection":collection,"enqueued":ids.len(),
            "id":ids.first(),"ids":ids,"duplicates_skipped":skipped,"name":names.first(),"revision":revision,"preset":preset}),
        )
    }

    async fn reclaim(&self, db: &mut State, web: &Shared) -> Reply {
        let undo: i64 = sqlx::query_scalar("SELECT count(*) FROM undo")
            .fetch_one(&db.local.readers)
            .await
            .map_err(unavailable)?;
        if undo != 0 {
            mutate(
                db,
                web,
                Action::ClearUndo {
                    now: now(),
                    pressure: 80.,
                },
            )
            .await
            .map_err(unavailable)?;
        }
        let mut web = web.lock().unwrap();
        Ok(web.reclaim(undo != 0))
    }
}

pub(crate) async fn write_store(
    db: &mut State,
    web: &Shared,
    store: &str,
    value: &Value,
) -> Result<(), S> {
    mutate(
        db,
        web,
        Action::ReplaceStore {
            store: store.to_owned(),
            encoded: encode(value),
        },
    )
    .await
    .map(|_| ())
    .map_err(unavailable)
}

pub(crate) async fn logical_value(db: &State, head: &Manifest, store: &str) -> Result<Value, S> {
    let raw: Option<String> = sqlx::query_scalar(
        "SELECT value FROM records WHERE epoch=? AND store=? ORDER BY pos LIMIT 1",
    )
    .bind(&head.epoch)
    .bind(store)
    .fetch_optional(&db.local.readers)
    .await
    .map_err(unavailable)?;
    raw.map(|raw| {
        serde_json::from_str(&raw)
            .map(|v| plain(&v))
            .map_err(unavailable)
    })
    .unwrap_or(Ok(Value::Null))
}

async fn queue_edit(db: &mut State, web: &Shared, head: &Manifest, command: &Command) -> Reply {
    let d = &command.body;
    let op = command.path.rsplit('/').next().unwrap_or_default();
    let mut removed = 0;
    let action = match op {
        "pause" => Action::Pause,
        "resume" => Action::Resume,
        "pause_after_current" => {
            if d["enabled"].as_bool().ok_or(S::BAD_REQUEST)? {
                Action::Arm
            } else {
                Action::Disarm
            }
        }
        _ if d["revision"].as_i64() != Some(head.generation) => return Err(S::CONFLICT),
        "sort" => {
            let mode = d["by"]
                .as_str()
                .or_else(|| d["mode"].as_str())
                .unwrap_or("natural");
            let order = d["order"].as_str().unwrap_or("asc");
            if !matches!(order, "asc" | "desc")
                || !matches!(
                    mode,
                    "natural" | "name" | "series" | "dur" | "duration" | "size" | "pri"
                )
            {
                return Err(S::BAD_REQUEST);
            }
            Action::Sort {
                mode: mode.into(),
                descending: order == "desc",
                now: now(),
            }
        }
        _ => {
            let mut c = db.local.readers.acquire().await.map_err(unavailable)?;
            let protected = pinned(&mut c, head).await.map_err(unavailable)?;
            let rows: Vec<String> =
                sqlx::query_scalar("SELECT key FROM jobs WHERE epoch=? ORDER BY pos LIMIT 25001")
                    .bind(&head.epoch)
                    .fetch_all(&mut *c)
                    .await
                    .map_err(unavailable)?;
            drop(c);
            let ids = match op {
                "clear_idle" if d["confirm"] == true => None,
                "clear_idle" => return Err(S::BAD_REQUEST),
                "bulk_remove" => Some(
                    d["ids"]
                        .as_array()
                        .filter(|a| (1..=5000).contains(&a.len()))
                        .ok_or(S::BAD_REQUEST)?
                        .iter()
                        .map(|v| v.as_str().ok_or(S::BAD_REQUEST))
                        .collect::<Result<BTreeSet<_>, _>>()?,
                ),
                _ => Some(BTreeSet::from([d["id"].as_str().ok_or(S::BAD_REQUEST)?])),
            };
            let mut keys = vec![];
            let mut position = 0;
            for (i, k) in rows.iter().enumerate() {
                if protected.contains(k) || head.control.owns(k) {
                    continue;
                }
                if ids
                    .as_ref()
                    .is_none_or(|set| display_id(k).is_some_and(|id| set.contains(id.as_str())))
                {
                    keys.push(k.clone());
                    position = i;
                }
            }
            if ids.is_some_and(|set| set.len() != keys.len()) || keys.len() > 5000 {
                return Err(S::CONFLICT);
            }
            if keys.is_empty() {
                return Ok(json!({"ok":true,"removed":0,"revision":head.generation}));
            }
            match op {
                "move" => {
                    let to = match d["direction"].as_str() {
                        Some("up") => position.checked_sub(1),
                        Some("down") => Some(position + 1),
                        _ => return Err(S::BAD_REQUEST),
                    }
                    .filter(|&i| i < rows.len() && !protected.contains(&rows[i]))
                    .ok_or(S::CONFLICT)?;
                    Action::Move {
                        key: keys.remove(0),
                        to,
                    }
                }
                "promote" => Action::Bulk {
                    keys,
                    kind: "top".into(),
                    now: now(),
                    mode: Mode::Fifo,
                    value: Value::Null,
                },
                _ => {
                    removed = keys.len();
                    Action::ClearPending { keys, now: now() }
                }
            }
        }
    };
    let revision = mutate(db, web, action).await.map_err(unavailable)?;
    Ok(json!({"ok":true,"revision":revision,"removed":removed}))
}

async fn snapshot_items(db: &State, head: &Manifest) -> Result<Vec<Value>, S> {
    let mut rows=sqlx::query_as::<_,(String,String,Option<String>)>("SELECT q.key,q.value,m.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.store='queue_meta' AND m.key=q.key WHERE q.epoch=? AND q.store='queue' ORDER BY q.pos LIMIT 25001")
        .bind(&head.epoch).fetch(&db.local.readers);
    use futures_util::TryStreamExt;
    let mut items = Vec::new();
    let mut bytes = 0;
    while let Some((key, entry, meta)) = rows.try_next().await.map_err(unavailable)? {
        bytes += key.len() + entry.len() + meta.as_ref().map_or(0, String::len);
        if items.len() >= 25000 || bytes > 16 << 20 {
            return Err(S::PAYLOAD_TOO_LARGE);
        }
        let entry = plain(&serde_json::from_str(&entry).map_err(unavailable)?);
        let meta =
            plain(&serde_json::from_str(meta.as_deref().unwrap_or("null")).map_err(unavailable)?);
        let mut item = meta.as_object().cloned().unwrap_or_default();
        item.insert("id".into(), json!(display_id(&key).unwrap_or_default()));
        item.insert("name".into(), entry[0].clone());
        items.push(Value::Object(item));
    }
    Ok(items)
}

fn local_name(data: &Value, path: &str) -> Result<String, S> {
    if data.get("rename").is_some() && !data["rename"].is_null() && !data["rename"].is_string() {
        return Err(S::BAD_REQUEST);
    }
    let name = data["rename"]
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            path.rsplit('/')
                .next()
                .filter(|s| !s.is_empty())
                .unwrap_or("media.mkv")
        });
    if name.len() > 255
        || name.starts_with('.')
        || name.contains(['/', '\\'])
        || name.chars().any(char::is_control)
    {
        return Err(S::BAD_REQUEST);
    }
    Ok(name.to_owned())
}

fn filters(value: Option<&Value>) -> Result<BTreeMap<String, String>, S> {
    let Some(value) = value else {
        return Ok(BTreeMap::new());
    };
    value
        .as_object()
        .ok_or(S::BAD_REQUEST)?
        .iter()
        .map(|(key, value)| {
            if !matches!(
                key.as_str(),
                "host" | "status" | "preset" | "priority" | "q"
            ) {
                return Err(S::BAD_REQUEST);
            }
            let value = match value {
                Value::String(s) => s.clone(),
                Value::Number(n) if n.is_i64() || n.is_u64() => n.to_string(),
                _ => return Err(S::BAD_REQUEST),
            };
            if value.len() > 256 {
                return Err(S::BAD_REQUEST);
            }
            Ok((key.clone(), value))
        })
        .collect()
}

#[test]
fn parses_review_filters_and_web_identity() {
    assert_eq!(
        filters(Some(&json!({"priority":2}))).unwrap()["priority"],
        "2"
    );
    assert_eq!(filters(Some(&json!({"active":true}))), Err(S::BAD_REQUEST));
    assert_eq!(
        display_id(r#"["tuple",[101,"web_2"]]"#).unwrap(),
        digest("(101, 'web_2')")[..24]
    );
    assert!(local_name(&json!({"rename":"../outside"}), "/example.mkv").is_err());
}
