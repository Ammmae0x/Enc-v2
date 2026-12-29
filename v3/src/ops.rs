use crate::{
    delivery::turbo::pinned,
    ingress,
    projection::{Queue, Row},
    web::{QueueWrite, Shared},
};
use anyhow::{Result, ensure};
use enc_state::{
    queue::{mutations::Action, scheduler::plain},
    storage::{Fault, State, wal},
};
use futures_util::TryStreamExt;
use serde_json::json;
use std::collections::{BTreeSet, VecDeque};

pub async fn snapshot(db: &State) -> Result<Queue> {
    let mut tx = db.local.readers.begin().await?;
    let h = wal::head(&mut tx).await?;
    let mut q = Queue::default();
    q.presets = crate::railway::PRESETS
        .into_iter()
        .chain(["hevc720_10bit", "svtav1", "hevc720_fast", "hevc720_railway"])
        .map(String::from)
        .collect();
    q.revision = h.generation as u64;
    q.paused = h.control.paused;
    q.draining = h.control.draining;
    q.armed = h.control.pause_after_current;
    let mut rows=sqlx::query_as::<_,(String,String,Option<String>)>("SELECT q.key,q.value,m.value FROM records q LEFT JOIN records m ON q.epoch=m.epoch AND m.store='queue_meta' AND q.key=m.key WHERE q.epoch=? AND q.store='queue' ORDER BY q.pos LIMIT 25001").bind(&h.epoch).fetch(&mut *tx);
    let mut bytes = 0;
    while let Some((k, v, m)) = rows.try_next().await? {
        bytes += k.len() + v.len() + m.as_ref().map_or(0, String::len);
        ensure!(
            bytes <= 16 << 20 && q.rows.len() < 25000,
            "projection limit"
        );
        let key = plain(&serde_json::from_str(&k)?);
        let entry = plain(&serde_json::from_str(&v)?);
        let meta = plain(&serde_json::from_str(m.as_deref().unwrap_or("null"))?);
        let active = h.control.active.as_ref() == Some(&k);
        let mut row = Row::from_job(
            q.rows.len() + 1,
            &format!("({}, {})", key[0], key[1]),
            &entry,
            &meta,
            if active {
                "reserved"
            } else if enc_state::queue::scheduler::truth(&meta["host_paused"]) {
                "paused"
            } else {
                "queued"
            },
            active,
        );
        if let Some(id) = crate::queue_admin::display_id(&k) {
            row.id = id;
        }
        q.rows.push(row);
    }
    Ok(q)
}
pub async fn mutate(db: &mut State, web: &Shared, action: Action) -> Result<i64> {
    let h = db.local.current().await?;
    let next = db
        .apply(
            h.generation,
            &format!("op-{}", rand::random::<u64>()),
            &action,
            Fault::None,
        )
        .await?;
    if matches!(
        action,
        Action::Pause | Action::Resume | Action::Arm | Action::Disarm | Action::Drain
    ) {
        web.lock().unwrap().refresh_control(&next);
    } else {
        let q = snapshot(db).await?;
        web.lock().unwrap().replace(q);
    }
    Ok(next.generation)
}
pub async fn queue_write(
    db: &mut State,
    web: &Shared,
    action: QueueWrite,
) -> Result<serde_json::Value> {
    match action {
        QueueWrite::Managed(_) => anyhow::bail!("managed request requires queue admin"),
        QueueWrite::Drain => {
            mutate(db, web, Action::Drain).await?;
            Ok(json!({"ok":true}))
        }
        QueueWrite::Dedup(scope) => {
            let head = db.local.current().await?;
            let mut connection = db.local.readers.acquire().await?;
            let removed = enc_state::queue::dedup::duplicates(&mut connection, &head, &scope)
                .await?
                .len();
            drop(connection);
            let revision = if removed == 0 {
                head.generation
            } else {
                let now = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)?
                    .as_secs_f64();
                mutate(db, web, Action::Dedup { scope, now }).await?
            };
            Ok(json!({"ok":true,"removed":removed,"revision":revision}))
        }
    }
}
#[derive(Default)]
pub struct Alerts(VecDeque<(i64, String)>);
impl Alerts {
    pub fn record(&mut self, generation: i64, reason: &'static str) -> bool {
        let item = (generation, reason.to_owned());
        if self.0.contains(&item) {
            return false;
        }
        if self.0.len() == 256 {
            self.0.pop_front();
        }
        self.0.push_back(item);
        true
    }
    pub async fn webhook(&self, url: &str) -> Result<()> {
        let u = ingress::parse(url)?;
        let Some((generation, reason)) = self.0.back() else {
            return Ok(());
        };
        let body = json!({"generation":generation,"reason":reason});
        let r = pinned(&u)
            .await?
            .post(u)
            .header("Content-Type", "application/json")
            .body(body.to_string())
            .send()
            .await
            .map_err(|_| anyhow::anyhow!("webhook unavailable"))?;
        ensure!(r.status().is_success());
        Ok(())
    }
}
pub fn feed_links(xml: &str) -> Result<Vec<String>> {
    ensure!(xml.len() <= 1048576 && !xml.contains("<!DOCTYPE") && !xml.contains("<!ENTITY"));
    let re = regex::Regex::new(r"(?is)<link>\s*([^<]+?)\s*</link>")?;
    let mut seen = BTreeSet::new();
    let mut links = vec![];
    for cap in re.captures_iter(xml) {
        let url = ingress::parse(&cap[1].replace("&amp;", "&"))?;
        if seen.insert(url.clone()) {
            ensure!(links.len() < 128);
            links.push(url.into());
        }
    }
    Ok(links)
}
pub async fn poll(url: &str) -> Result<Vec<String>> {
    let body = ingress::bounded(ingress::request(url, false, None).await?, 1048576, false).await?;
    feed_links(std::str::from_utf8(&body)?)
}
pub fn control(cmd: &str, args: &str, now: f64) -> Option<Action> {
    Some(match cmd {
        "pause" if args == "off" => Action::Resume,
        "pause" => Action::Pause,
        "pauseafter" if args == "off" => Action::Disarm,
        "pauseafter" => Action::Arm,
        "sort_queue" if matches!(args, "fifo" | "sjf" | "smart") => Action::Sort {
            mode: args.to_owned(),
            descending: false,
            now,
        },
        "qundo_cmd" => Action::Undo { now, pressure: 0.0 },
        _ => return None,
    })
}
#[test]
fn deny_feed() {
    assert!(feed_links("<link>http://169.254.169.254/x</link>").is_err());
    assert!(feed_links("<!DOCTYPE foo>").is_err());
    assert_eq!(
        feed_links("<item><link>https://example.org/x</link></item>")
            .unwrap()
            .len(),
        1
    );
    let mut a = Alerts::default();
    assert!(a.record(1, "pressure"));
    assert!(!a.record(1, "pressure"))
}

pub async fn move_by_position(db: &State, args: &str) -> Result<Action> {
    let mut words = args.split_whitespace();
    let from = words.next().unwrap_or("").parse::<i64>()?;
    let to = words.next().unwrap_or("").parse::<usize>()?;
    ensure!(from >= 1 && to >= 1 && words.next().is_none());
    let h = db.local.current().await?;
    let key =
        sqlx::query_scalar("SELECT key FROM jobs WHERE epoch=? ORDER BY pos LIMIT 1 OFFSET ?")
            .bind(&h.epoch)
            .bind(from - 1)
            .fetch_one(&db.local.readers)
            .await?;
    Ok(Action::Move { key, to: to - 1 })
}
pub fn attachment(chat: i64, message: i32, user: i64, name: &str) -> Result<Action> {
    ensure!(
        message > 0
            && user > 0
            && chat != 0
            && (1..=255).contains(&name.len())
            && !name.contains(['/', char::from(92)])
            && !name.chars().any(char::is_control)
    );
    Ok(Action::Enqueue(enc_state::queue::admission::Entry {
        key: json!(["tuple", [chat, message]]).to_string(),
        entry: json!([
            "list",
            [
                name,
                ["tuple", [user, null]],
                [
                    "tuple",
                    [
                        null,
                        null,
                        ["tuple", ["tg", ""]],
                        null,
                        ["tuple", [null, null]]
                    ]
                ]
            ]
        ])
        .to_string(),
        metadata: None,
        batch: None,
    }))
}
