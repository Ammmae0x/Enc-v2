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
    owner: i64,
    suffix: String,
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
            dispatch: Dispatch::new(suffix, bot),
            owner,
            suffix: suffix.into(),
        }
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
            if !access.as_array().is_some_and(|rows| {
                rows.iter()
                    .any(|id| id.as_i64().or_else(|| id.as_str()?.parse().ok()) == Some(sender))
            }) || !matches!(handler, "listqueue" | "listqueuep" | "status" | "up")
            {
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
            return Ok(reply.map(|v| v.chars().take(190).collect()));
        }
        let media = web.lock().unwrap().media();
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
                let Some(reply) = self.command(db, web, admin, sender, message.text()).await?
                else {
                    return Ok(false);
                };
                transport
                    .call(Request::Text(
                        PeerRef {
                            id: message.peer_id(),
                            auth: Default::default(),
                        },
                        reply,
                    ))
                    .await?;
                Ok(true)
            }
            Update::CallbackQuery(query) => {
                let sender = query.sender_id().bot_api_dialog_id().unwrap_or_default();
                let Ok(data) = std::str::from_utf8(query.data()) else {
                    return Ok(false);
                };
                let Some(reply) = self.button(db, web, admin, sender, data).await? else {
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
