use crate::{
    media_control::MediaControl,
    ops::{self, mutate},
    queue_admin::{Command, QueueAdmin},
    telegram::{Dispatch, Request, Transport},
    web::Shared,
};
use anyhow::{Context, Result, ensure};
use enc_state::{
    queue::{mutations::Action, scheduler::plain},
    storage::State,
};
use grammers_client::update::Update;
use grammers_session::types::PeerRef;
use serde_json::{Value, json};
use std::time::{SystemTime, UNIX_EPOCH};

pub struct Effects {
    dispatch: Dispatch,
    pub(crate) transfers: crate::interactions::Transfers,
    owner: i64,
    suffix: String,
    readers: Vec<i64>,
}

fn unix() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}

impl Effects {
    pub fn new(suffix: &str, bot: &str, owner: i64) -> Self {
        Self {
            transfers: Default::default(),
            dispatch: Dispatch::new(suffix, bot),
            owner,
            suffix: suffix.into(),
            readers: vec![],
        }
    }

    // Environment grants vanish on restart if removed from Railway.
    pub fn with_readers(mut self, readers: Vec<i64>) -> Self {
        self.readers = readers;
        self
    }

    pub async fn command(
        &self,
        db: &mut State,
        web: &Shared,
        admin: &mut QueueAdmin,
        sender: i64,
        text: &str,
    ) -> Result<Option<String>> {
        let Some(handler) = self.dispatch.command(text) else {
            return Ok(None);
        };
        admin.panel.clear();
        let args = text
            .split_once(char::is_whitespace)
            .map_or("", |(_, args)| args.trim());
        let head = db.local.current().await?;
        if matches!(handler, "start" | "help_") {
            return Ok(Some("/queue lists pending jobs. /status shows queue state. /pause and /pauseafter control scheduling.".into()));
        }
        if sender != self.owner {
            let raw: Option<String> = sqlx::query_scalar(
                "SELECT value FROM records WHERE epoch=? AND store='users' AND key='null'",
            )
            .bind(&head.epoch)
            .fetch_optional(&db.local.readers)
            .await?;
            let access = raw
                .and_then(|raw| serde_json::from_str(&raw).ok())
                .map(|v| plain(&v))
                .unwrap_or(Value::Null);
            let allowed = self.readers.contains(&sender)
                || access.as_array().is_some_and(|rows| {
                    rows.iter()
                        .any(|id| id.as_i64().or_else(|| id.as_str()?.parse().ok()) == Some(sender))
                });
            if !allowed || !matches!(handler, "listqueue" | "listqueuep" | "status" | "up") {
                return Ok(None);
            }
        }
        if handler == "up" {
            return Ok(Some("Running".into()));
        }
        if handler == "status" {
            return Ok(Some(format!(
                "Queue revision {}. {}.",
                head.generation,
                if head.control.draining {
                    "Draining"
                } else if head.control.paused
                    || head.control.pause_until.is_some_and(|until| until > unix())
                {
                    "Paused"
                } else {
                    "Ready"
                }
            )));
        }
        if matches!(handler, "listqueue" | "listqueuep") {
            let page = args.parse::<u32>().unwrap_or(1).clamp(1, 10000);
            let rows:Vec<String>=sqlx::query_scalar("SELECT value FROM records WHERE epoch=? AND store='queue' ORDER BY pos LIMIT 10 OFFSET ?")
                .bind(&head.epoch).bind(i64::from(page-1)*10).fetch_all(&db.local.readers).await?;
            let list = rows
                .iter()
                .enumerate()
                .map(|(i, raw)| {
                    let value = plain(&serde_json::from_str(raw).unwrap_or(Value::Null));
                    format!(
                        "{}. {}",
                        u64::from(page - 1) * 10 + i as u64,
                        value[0]
                            .as_str()
                            .unwrap_or("media")
                            .chars()
                            .take(240)
                            .collect::<String>()
                    )
                })
                .collect::<Vec<_>>();
            return Ok(Some(if list.is_empty() {
                "No Queued items.".into()
            } else {
                list.join("\n")
            }));
        }
        let now = unix();
        let action = match handler {
            "pause" => match args.to_ascii_lowercase().as_str() {
                "" => {
                    return Ok(Some(
                        if head.control.paused
                            || head.control.pause_until.is_some_and(|end| end > now)
                        {
                            "Bot is currently paused."
                        } else {
                            "Bot is not paused."
                        }
                        .into(),
                    ));
                }
                "drain" => Action::Drain,
                "off" | "disable" => Action::Resume,
                "cancel" if head.control.draining || head.control.maintenance => Action::Resume,
                "cancel" => return Ok(Some("No drain in progress.".into())),
                "0" => Action::Pause,
                seconds => {
                    let Ok(seconds) = seconds.parse::<u32>() else {
                        return Ok(Some("Usage: /pause <seconds|off|drain>".into()));
                    };
                    ensure!((1..=86400).contains(&seconds), "pause duration limit");
                    Action::TimedPause {
                        until: now + f64::from(seconds),
                    }
                }
            },
            "pauseafter" => match args.to_ascii_lowercase().as_str() {
                "status" => {
                    return Ok(Some(
                        if head.control.pause_after_current {
                            "Pause after current is armed."
                        } else {
                            "Pause after current is disarmed."
                        }
                        .into(),
                    ));
                }
                "on" | "enable" | "true" | "1" => Action::Arm,
                "off" | "disable" | "false" | "0" | "cancel" => Action::Disarm,
                "" if head.control.pause_after_current => Action::Disarm,
                "" => Action::Arm,
                _ => return Ok(Some("Usage: /pauseafter [on|off|status]".into())),
            },
            "temp_auth" | "temp_unauth" => {
                let user = args
                    .parse::<i64>()
                    .context("A user or chat ID is required")?;
                ensure!(user != 0 && user != self.owner, "invalid permission target");
                Action::UserAccess {
                    user,
                    permitted: handler == "temp_auth",
                }
            }
            "clearqueue" => {
                let keys = clear_selection(db, &head, args).await?;
                if keys.is_empty() {
                    return Ok(Some("Nothing was cleared.".into()));
                }
                let count = keys.len();
                mutate(db, web, Action::ClearPending { keys, now }).await?;
                return Ok(Some(format!("Cleared {count} queued jobs.")));
            }
            "move_queue" => ops::move_by_position(db, args).await?,
            "qbulk_cmd" if args.eq_ignore_ascii_case("dedup") => {
                let result =
                    ops::queue_write(db, web, crate::web::QueueWrite::Dedup("both".into())).await?;
                return Ok(Some(format!(
                    "Removed {} duplicate jobs.",
                    result["removed"]
                )));
            }
            "failed_cmd" if args.eq_ignore_ascii_case("quarantine") => {
                let rows = crate::queue_admin::quarantine_view(&head);
                let lines = rows["items"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .take(8)
                    .map(|row| {
                        format!(
                            "{} {} ×{}",
                            row["id"].as_str().unwrap_or(""),
                            row["name"]
                                .as_str()
                                .unwrap_or("media")
                                .chars()
                                .take(100)
                                .collect::<String>(),
                            row["count"]
                        )
                    });
                return Ok(Some(format!(
                    "Quarantine\n{}",
                    lines.collect::<Vec<_>>().join("\n")
                )));
            }
            "nuke" | "restart" => {
                ensure!(!head.control.busy(), "wait for active work");
                if handler == "nuke" && !matches!(args, "-y" | "--force") {
                    admin.issue(
                        "nuke",
                        "",
                        head.generation,
                        &[("Stop", "cfmy"), ("Cancel", "cfmn")],
                    );
                    return Ok(Some("Stop after checkpoint?".into()));
                }
                mutate(db, web, Action::Drain).await?;
                admin.shutdown = Some(handler == "restart");
                return Ok(Some("Draining for shutdown.".into()));
            }
            "addqueue" if args.starts_with("--collection ") => {
                let url = &args[13..];
                crate::ingress::parse(url)?;
                admin.issue(
                    "collection",
                    url,
                    head.generation,
                    &[
                        ("All", "ytc_all"),
                        ("First ten", "ytc_10"),
                        ("Cancel", "ytc_no"),
                    ],
                );
                return Ok(Some("Choose collection size.".into()));
            }
            "addqueue" if args.starts_with("https://") || args.starts_with("http://") => {
                let result = admin
                    .run(
                        db,
                        web,
                        Command {
                            path: "/api/queue/enqueue".into(),
                            body: json!({"url":args,"yt":false}),
                            actor: format!("telegram:{sender}"),
                            role: "owner".into(),
                            owner: sender as u64,
                        },
                    )
                    .await
                    .map_err(|status| anyhow::anyhow!("admission failed ({})", status.as_u16()))?;
                return Ok(Some(if result["duplicate"] == true {
                    admin.issue(
                        "duplicate",
                        args,
                        head.generation,
                        &[("Queue anyway", "dupf"), ("Cancel", "cfmn")],
                    );
                    "Duplicate URL skipped.".into()
                } else {
                    "Queued URL.".into()
                }));
            }
            _ => match ops::control(handler, args, now) {
                Some(action) => action,
                None => {
                    return crate::bot_actions::Actions {
                        db,
                        web,
                        admin,
                        owner: self.owner,
                    }
                    .run(handler, args, now)
                    .await;
                }
            },
        };
        let revision = mutate(db, web, action).await?;
        Ok(Some(format!("Saved queue revision {revision}.")))
    }

    pub async fn callback(&self, media: &MediaControl, sender: i64, data: &str) -> Option<String> {
        if sender != self.owner {
            return None;
        }
        let (_, handler) = self.dispatch.callback(data)?;
        let action = match handler {
            "epause_callback" => "pause",
            "eresume_callback" => "resume",
            "noop_callback" => return Some(String::new()),
            _ => return None,
        };
        // A callback without the active invocation ID cannot operate on a
        // successor job when an old button is pressed.
        let (_, id) = data.split_once(':')?;
        if media.change(action, &json!({"id":id})).await.is_ok() {
            Some(
                if action == "pause" {
                    "FFmpeg paused."
                } else {
                    "FFmpeg resumed."
                }
                .into(),
            )
        } else {
            Some("This encode is no longer available.".into())
        }
    }

    /// May be called from the control lane while a file RPC holds the actor.
    pub fn cancel_transfer(&self, sender: i64, data: &str) -> Option<bool> {
        if sender != self.owner || data.len() > 64 {
            return None;
        }
        self.transfers.cancel(data)
    }
    pub async fn button(
        &self,
        db: &mut State,
        web: &Shared,
        admin: &mut QueueAdmin,
        sender: i64,
        data: &str,
    ) -> Result<Option<String>> {
        if sender != self.owner || self.dispatch.callback(data).is_none() {
            return Ok(None);
        }
        if let Some(done) = self.cancel_transfer(sender, data) {
            return Ok(Some(
                if done {
                    "Cancellation requested."
                } else {
                    "Already cancelled."
                }
                .into(),
            ));
        }
        let raw = admin.ui.resolve(data)?;
        let canonical = if let Some(id) = raw.strip_prefix("skip").filter(|id| id.len() == 32) {
            format!("skip:{id}")
        } else {
            raw
        };
        let data = canonical.as_str();
        if let Some(rest) = data.strip_prefix("web_") {
            let (decision, id) = rest.split_once('_').context("missing challenge")?;
            ensure!(matches!(decision, "yes" | "no"));
            let accepted = web.lock().unwrap().login_decision(id, decision == "yes");
            return Ok(Some(
                if accepted {
                    "Decision saved."
                } else {
                    "Expired challenge."
                }
                .into(),
            ));
        }
        if let Some((handler, args)) = crate::bot_actions::button_action(data) {
            let command = match handler {
                "help_" => "help",
                "listqueue" => "queue",
                "status" => "status",
                "settings_cmd" => "settings",
                "health_cmd" => "health",
                "disk_cmd" => "disk",
                "quiet_cmd" => "quiet",
                "failed_cmd" => "failed",
                "wrapped_cmd" => "wrapped",
                "history_cmd" => "history",
                "preset_cmd" => "preset",
                _ => return Ok(None),
            };
            let reply = self
                .command(
                    db,
                    web,
                    admin,
                    sender,
                    &format!("/{command}{} {args}", self.suffix),
                )
                .await?;
            return Ok(reply.map(compact));
        }
        let media = web.lock().unwrap().media();
        let mut a = crate::bot_actions::Actions {
            db,
            web,
            admin,
            owner: sender,
        };
        if let Some(reply) = a.button_effect(data).await? {
            return Ok(Some(compact(reply)));
        }
        if self
            .dispatch
            .callback(data)
            .is_some_and(|(group, _)| group == 99)
        {
            return Ok(Some("Unknown or expired action.".into()));
        }
        Ok(self.callback(&media, sender, data).await)
    }

    pub async fn update<T: Transport>(
        &self,
        db: &mut State,
        web: &Shared,
        admin: &mut QueueAdmin,
        transport: &T,
        update: Update,
    ) -> Result<bool> {
        match update {
            Update::NewMessage(message) if !message.outgoing() => {
                let Some(sender) = message.sender_id().and_then(|id| id.bot_api_dialog_id()) else {
                    return Ok(false);
                };
                if sender == self.owner {
                    let peer = PeerRef {
                        id: message.peer_id(),
                        auth: Default::default(),
                    };
                    if let Some(handler) = self.dispatch.command(message.text()) {
                        let args = message
                            .text()
                            .split_once(char::is_whitespace)
                            .map_or("", |(_, v)| v.trim());
                        let transfer = crate::bot_media::Transfer {
                            transport,
                            peer,
                            registry: &self.transfers,
                            reply: message.reply_to_message_id(),
                        };
                        let mut a = crate::bot_actions::Actions {
                            db,
                            web,
                            admin,
                            owner: sender,
                        };
                        if transfer.handle(&mut a, handler, args).await? {
                            return Ok(true);
                        }
                    } else if message.text().starts_with("https://")
                        || message.text().starts_with("http://")
                    {
                        let line = format!("/add{} {}", self.suffix, message.text().trim());
                        if let Some(reply) = self.command(db, web, admin, sender, &line).await? {
                            transport.call(Request::Text(peer, reply)).await?;
                            return Ok(true);
                        }
                    } else if let Some(media) = message.media() {
                        let chat = peer.id.bot_api_dialog_id().context("unknown peer")?;
                        let settings = crate::queue_admin::logical_value(
                            db,
                            &db.local.current().await?,
                            "overrides",
                        )
                        .await
                        .map_err(|_| anyhow::anyhow!("settings unavailable"))?;
                        if chat != sender && settings["groupenc"] != true {
                            return Ok(false);
                        }
                        match media {
                            grammers_client::media::Media::Photo(_) => {
                                crate::queue_admin::write_store(
                                    db,
                                    web,
                                    "thumb",
                                    &json!({"chat":chat,"message":message.id()}),
                                )
                                .await
                                .map_err(|_| anyhow::anyhow!("save failed"))?;
                            }
                            grammers_client::media::Media::Document(doc) => {
                                let raw = doc.name().unwrap_or("media.mkv");
                                let name = if settings["clean_name"] == true {
                                    crate::bot_preferences::clean_name(raw)
                                } else {
                                    raw.to_owned()
                                };
                                let action = ops::attachment(chat, message.id(), sender, &name)?;
                                mutate(db, web, action).await?;
                            }
                            _ => return Ok(false),
                        }
                        return Ok(true);
                    }
                }
                let principal = match message.peer_id().bot_api_dialog_id() {
                    Some(chat)
                        if chat < 0 && sender != self.owner && self.readers.contains(&chat) =>
                    {
                        chat
                    }
                    _ => sender,
                };
                let Some(reply) = self
                    .command(db, web, admin, principal, message.text())
                    .await?
                else {
                    return Ok(false);
                };
                let peer = PeerRef {
                    id: message.peer_id(),
                    auth: Default::default(),
                };
                let mut reply = reply;
                reply.truncate(reply.floor_char_boundary(4096));
                let panel = admin.take_panel()?;
                transport
                    .call(if panel.is_empty() {
                        Request::Text(peer, reply)
                    } else {
                        Request::Panel(peer, reply, panel)
                    })
                    .await?;
                Ok(true)
            }
            Update::CallbackQuery(query) => {
                let sender = query.sender_id().bot_api_dialog_id().unwrap_or_default();
                let Ok(data) = std::str::from_utf8(query.data()) else {
                    return Ok(false);
                };
                if sender != self.owner {
                    return Ok(false);
                }
                let reply = if let Some(token) = data.strip_prefix("trk_m_") {
                    let crate::interactions::Item::Tracks(tracks) = admin.ui.get(token)? else {
                        anyhow::bail!("wrong picker")
                    };
                    let peer = PeerRef {
                        id: query.peer_id(),
                        auth: Default::default(),
                    };
                    ensure!(peer.id.bot_api_dialog_id() == Some(tracks.src.chat));
                    let transfer = crate::bot_media::Transfer {
                        transport,
                        peer,
                        registry: &self.transfers,
                        reply: Some(tracks.src.message),
                    };
                    transfer.remux(&tracks).await?;
                    admin.ui.remove(token);
                    Some("Remux delivered.".into())
                } else if matches!(
                    data,
                    "pre_x" | "cfg_close" | "dsk_x" | "fail_x" | "qm_close" | "crfd"
                ) {
                    let grammers_tl_types::enums::Update::BotCallbackQuery(ref q) = query.raw
                    else {
                        return Ok(false);
                    };
                    transport
                        .call(Request::Dismiss(
                            PeerRef {
                                id: query.peer_id(),
                                auth: Default::default(),
                            },
                            q.msg_id,
                        ))
                        .await?;
                    Some(String::new())
                } else {
                    admin.panel.clear();
                    let result = self.button(db, web, admin, sender, data).await?;
                    if let Some(text) = &result
                        && !admin.panel.is_empty()
                    {
                        transport
                            .call(Request::Panel(
                                PeerRef {
                                    id: query.peer_id(),
                                    auth: Default::default(),
                                },
                                text.clone(),
                                admin.take_panel()?,
                            ))
                            .await?;
                    }
                    result
                };
                let Some(reply) = reply else {
                    return Ok(false);
                };
                let query_id = match query.raw {
                    grammers_tl_types::enums::Update::BotCallbackQuery(q) => q.query_id,
                    grammers_tl_types::enums::Update::InlineBotCallbackQuery(q) => q.query_id,
                    _ => return Ok(false),
                };
                transport
                    .call(Request::AnswerCallback { query_id, reply })
                    .await?;
                Ok(true)
            }
            _ => Ok(false),
        }
    }
}

async fn clear_selection(
    db: &State,
    head: &enc_state::storage::Manifest,
    args: &str,
) -> Result<Vec<String>> {
    let mut tokens = args.split_whitespace();
    let requested = tokens
        .next()
        .context("Specify a queue number, range or all --yes")?;
    let all = requested.eq_ignore_ascii_case("all");
    let (from, to) = if all {
        ensure!(
            tokens.any(|p| matches!(p, "-y" | "--yes" | "--force")),
            "Confirm with all --yes"
        );
        (0i64, 4999i64)
    } else if let Some((first, last)) = requested.split_once('-') {
        (first.parse()?, last.parse()?)
    } else {
        let index = requested.parse()?;
        (index, index)
    };
    ensure!(
        from >= 0 && to >= from && to - from < 5000,
        "invalid queue range"
    );
    let rows: Vec<String> =
        sqlx::query_scalar("SELECT key FROM jobs WHERE epoch=? ORDER BY pos LIMIT ? OFFSET ?")
            .bind(&head.epoch)
            .bind(to - from + 1)
            .bind(from)
            .fetch_all(&db.local.readers)
            .await?;
    if !all {
        ensure!(
            rows.len() as i64 == to - from + 1,
            "queue number out of range"
        );
    }
    let allow_first = head.control.paused
        || head
            .control
            .pause_until
            .is_some_and(|deadline| deadline > unix());
    Ok(rows
        .into_iter()
        .enumerate()
        .filter(|(i, key)| !head.control.owns(key) && (allow_first || from != 0 || *i != 0))
        .map(|(_, key)| key)
        .collect())
}

fn compact(mut v: String) -> String {
    v.truncate(v.floor_char_boundary(200));
    v
}
#[test]
fn bound_alert() {
    let s = compact("€".repeat(130));
    assert_eq!(s.len(), 198)
}
