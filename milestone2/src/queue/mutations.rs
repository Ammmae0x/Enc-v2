use super::scheduler::*;
use crate::storage::{Manifest, copy_epoch, hex, wal};
use anyhow::{Context, Result, bail, ensure};
use mongodb::bson::oid::ObjectId;
use serde::{Deserialize, Serialize};
use serde_json::{Value as V, json};
use sqlx::{Row, SqliteConnection};
use std::collections::BTreeSet;
use std::path::PathBuf;

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum Action {
    BatchSelection {
        key: String,
        revision: i64,
        selected: Vec<u32>,
    },
    Import {
        file: PathBuf,
        sha256: String,
        #[serde(default)]
        control: Control,
    },
    Enqueue(super::admission::Entry),
    RestoreQueue {
        entries: Vec<super::admission::Entry>,
        replace: bool,
        now: f64,
    },
    ReplaceStore {
        store: String,
        encoded: V,
    },
    UserAccess {
        user: i64,
        permitted: bool,
    },
    EnqueueMany {
        entries: Vec<super::admission::Entry>,
    },
    QuarantineClear {
        keys: Vec<String>,
    },
    FailTransient {
        key: String,
    },
    RetryAs {
        key: String,
        revision: i64,
        metadata: String,
    },
    RetryTransient {
        keys: Vec<String>,
    },
    QuarantineReplay {
        jobs: Vec<(String, super::admission::Entry)>,
    },
    Claim {
        now: f64,
        #[serde(default)]
        options: Options,
    },
    Release {
        key: String,
    },
    Deliver {
        key: String,
    },
    Delivered {
        key: String,
        receipts: V,
        complete: bool,
    },
    Complete {
        key: String,
    },
    Pause,
    TimedPause {
        until: f64,
    },
    ClearPending {
        keys: Vec<String>,
        now: f64,
    },
    StudioOptions {
        key: String,
        options: V,
        now: f64,
    },
    Arm,
    Disarm,
    Boundary {
        prefetch: bool,
        abtest: bool,
    },
    Drain,
    Resume,
    Sort {
        mode: String,
        #[serde(default)]
        descending: bool,
        now: f64,
    },
    Move {
        key: String,
        to: usize,
    },
    Bulk {
        keys: Vec<String>,
        kind: String,
        now: f64,
        #[serde(default)]
        mode: Mode,
        #[serde(default)]
        value: V,
    },
    Undo {
        now: f64,
        pressure: f64,
    },
    ClearUndo {
        now: f64,
        pressure: f64,
    },
    Failure {
        key: String,
        record: V,
        threshold: u32,
    },
    Success {
        key: String,
    },
    Dedup {
        scope: String,
        now: f64,
    },
}
pub fn permanent(record: &V) -> bool {
    let reason = text(&record["reason"]).to_lowercase();
    ![
        "disk full",
        "no space left",
        "permission denied",
        "timeout",
        "timed out",
        "out of memory",
        "sigkill",
    ]
    .iter()
    .any(|w| reason.contains(w))
        && !truth(&record["is_transient"])
        && !matches!(
            text(&record["err_type"]),
            "CANCELLED" | "SHUTDOWN" | "BLOAT_GUARD"
        )
        && (record["category"] == "CORRUPT_MEDIA"
            || [
                "unsupported codec",
                "incompatible stream",
                "incomplete mp4",
                "unsupported format",
            ]
            .iter()
            .any(|s| reason.contains(s)))
}
async fn patch(
    c: &mut SqliteConnection,
    e: &str,
    k: &str,
    field: &str,
    value: Option<V>,
) -> Result<()> {
    let raw: Option<String> = sqlx::query_scalar(
        "SELECT value FROM records WHERE epoch=? AND store='queue_meta' AND key=?",
    )
    .bind(e)
    .bind(k)
    .fetch_optional(&mut *c)
    .await?;
    let mut m: V = serde_json::from_str(raw.as_deref().unwrap_or("[\"dict\",[]]"))?;
    ensure!(m[0] == "dict", "opaque metadata");
    let entries = m[1]
        .as_array_mut()
        .ok_or_else(|| anyhow::anyhow!("bad meta"))?;
    entries.retain(|p| p[0] != field);
    if let Some(v) = value {
        entries.push(json!([field, v]))
    }
    sqlx::query("INSERT INTO records SELECT ?,'queue','queue_meta',?,coalesce(max(pos)+1,0),? FROM records WHERE epoch=? AND store='queue_meta' ON CONFLICT(epoch,store,key) DO UPDATE SET value=excluded.value").bind(e).bind(k).bind(m.to_string()).bind(e).execute(c).await?;
    Ok(())
}
async fn remove(c: &mut SqliteConnection, e: &str, k: &str) -> Result<()> {
    sqlx::query("DELETE FROM records WHERE epoch=? AND bucket='queue' AND key=?")
        .bind(e)
        .bind(k)
        .execute(c)
        .await?;
    Ok(())
}
pub async fn pinned(c: &mut SqliteConnection, h: &Manifest) -> Result<Vec<String>> {
    let mut p = h.control.uploads.clone();
    p.extend(h.control.active.clone());
    if let Some(k) =
        sqlx::query_scalar::<_, String>("SELECT key FROM jobs WHERE epoch=? ORDER BY pos LIMIT 1")
            .bind(&h.epoch)
            .fetch_optional(c)
            .await?
    {
        p.push(k)
    }
    Ok(p)
}
async fn save_undo(c: &mut SqliteConnection, old: &Manifest, now: f64, action: &str) -> Result<()> {
    let bytes:i64=sqlx::query_scalar("SELECT coalesce(sum(length(cast(value AS BLOB))+length(key)),0) FROM records WHERE epoch=?").bind(&old.epoch).fetch_one(&mut *c).await?;
    ensure!(bytes <= 128 * 1024 * 1024, "undo budget exceeded");
    sqlx::query("INSERT OR REPLACE INTO undo VALUES(1,?,?,?)")
        .bind(&old.epoch)
        .bind(now + 600.)
        .bind(action)
        .execute(c)
        .await?;
    Ok(())
}
async fn reorder(
    c: &mut SqliteConnection,
    e: &str,
    pins: &[String],
    keys: &[String],
    top: bool,
) -> Result<()> {
    sqlx::query("UPDATE records SET pos=-1-pos WHERE epoch=? AND store='queue'")
        .bind(e)
        .execute(&mut *c)
        .await?;
    sqlx::query("WITH ranked AS MATERIALIZED (SELECT key,row_number() OVER(ORDER BY CASE WHEN key IN (SELECT value FROM json_each(?)) THEN 0 WHEN (key IN (SELECT value FROM json_each(?)))=? THEN 1 ELSE 2 END,pos DESC)-1 n FROM records WHERE epoch=? AND store='queue') UPDATE records AS r SET pos=ranked.n FROM ranked WHERE r.epoch=? AND r.store='queue' AND r.key=ranked.key").bind(serde_json::to_string(pins)?).bind(serde_json::to_string(keys)?).bind(top).bind(e).bind(e).execute(c).await?;
    Ok(())
}
async fn enforce_pending(c: &mut SqliteConnection, head: &Manifest, keys: &[String]) -> Result<()> {
    ensure!(!keys.iter().any(|key| head.control.owns(key)), "active job");
    let n: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM jobs WHERE epoch=? AND key IN (SELECT value FROM json_each(?))",
    )
    .bind(&head.epoch)
    .bind(serde_json::to_string(keys)?)
    .fetch_one(c)
    .await?;
    ensure!(n == keys.len() as i64, "queue selection changed");
    Ok(())
}

async fn insert_admission(
    c: &mut SqliteConnection,
    epoch: &str,
    control: &Control,
    entry: &super::admission::Entry,
) -> Result<()> {
    entry.insert(c, epoch, control).await?;
    if let Some(undo) = sqlx::query_scalar::<_, String>("SELECT epoch FROM undo")
        .fetch_optional(&mut *c)
        .await?
    {
        remove(c, &undo, &entry.key).await?;
        entry.insert(c, &undo, control).await?;
    }
    Ok(())
}

impl Action {
    pub fn digest(&self) -> Result<String> {
        Ok(hex(&serde_json::to_vec(self)?))
    }
    pub async fn stage(
        &self,
        c: &mut SqliteConnection,
        old: &Manifest,
        h: &mut Manifest,
    ) -> Result<bool> {
        use Action::*;
        let ctrl = &mut h.control;
        match self {
            BatchSelection {
                key,
                revision,
                selected,
            } => {
                ensure!(
                    *revision == old.generation
                        && !old.control.owns(key)
                        && !selected.is_empty()
                        && selected.len() <= 4096
                );
                let raw: String = sqlx::query_scalar(
                    "SELECT value FROM records WHERE epoch=? AND store='batches' AND key=?",
                )
                .bind(&old.epoch)
                .bind(key)
                .fetch_one(&mut *c)
                .await?;
                let mut b: V = serde_json::from_str(&raw)?;
                ensure!(b[1][1][0] == "dict");
                let mut wanted = selected.iter().copied().collect::<BTreeSet<_>>();
                for item in b[1][1][1].as_array_mut().context("batch selection")? {
                    if matches!(item[1].as_i64(), Some(0 | 1)) {
                        let id = u32::try_from(item[0].as_u64().context("batch index")?)?;
                        item[1] = json!(u8::from(wanted.remove(&id)));
                    }
                }
                ensure!(wanted.is_empty(), "invalid selection");
                copy_epoch(c, old, h).await?;
                sqlx::query(
                    "UPDATE records SET value=? WHERE epoch=? AND store='batches' AND key=?",
                )
                .bind(serde_json::to_string(&b)?)
                .bind(&h.epoch)
                .bind(key)
                .execute(&mut *c)
                .await?;
                return Ok(true);
            }
            Import {
                file,
                sha256,
                control,
            } => {
                ensure!(!old.control.busy(), "owned snapshot");
                ensure!(
                    control.uploads.len() <= 16 && control.cooldowns.len() <= 512,
                    "control limit"
                );
                sqlx::query("DELETE FROM undo").execute(&mut *c).await?;
                h.epoch = ObjectId::new().to_hex();
                *ctrl = control.clone();
                wal::load(c, &h.epoch, file, sha256).await?;
                return Ok(true);
            }
            RestoreQueue {
                entries,
                replace,
                now,
            } => {
                ensure!(
                    entries.len() <= 25000 && old.generation > 0,
                    "restore capacity"
                );
                let pins = pinned(c, old).await?;
                save_undo(c, old, *now, "del").await?;
                copy_epoch(c, old, h).await?;
                if *replace {
                    sqlx::query("DELETE FROM records WHERE epoch=? AND bucket='queue' AND key NOT IN (SELECT value FROM json_each(?))")
                        .bind(&h.epoch).bind(serde_json::to_string(&pins)?).execute(&mut *c).await?;
                }
                // Restore replaces the queue as a whole. Keep its undo snapshot
                // intact rather than treating restored entries as new arrivals.
                for entry in entries {
                    entry.insert(c, &h.epoch, &old.control).await?;
                }
                return Ok(true);
            }
            ReplaceStore { store, encoded } => {
                ensure!(
                    matches!(
                        store.as_str(),
                        "workflows" | "webhooks" | "alerts_hub" | "rss" | "overrides" | "thumb"
                    ),
                    "forbidden store write"
                );
                let value = encoded.to_string();
                ensure!(
                    value.len() <= 1 << 20 && old.generation > 0,
                    "store payload limit"
                );
                copy_epoch(c, old, h).await?;
                sqlx::query("DELETE FROM records WHERE epoch=? AND store=?")
                    .bind(&h.epoch)
                    .bind(store)
                    .execute(&mut *c)
                    .await?;
                let mut rows = vec![crate::storage::Record {
                    store: store.clone(),
                    key: "null".into(),
                    pos: 0,
                    value,
                }];
                wal::insert(c, &h.epoch, &mut rows).await?;
                return Ok(true);
            }
            UserAccess { user, permitted } => {
                ensure!(*user != 0 && old.generation > 0, "invalid user");
                let previous: Option<String> = sqlx::query_scalar(
                    "SELECT value FROM records WHERE epoch=? AND store='users' AND key='null'",
                )
                .bind(&old.epoch)
                .fetch_optional(&mut *c)
                .await?;
                let mut users = match previous {
                    Some(raw) => {
                        let v: V = serde_json::from_str(&raw)?;
                        ensure!(v[0] == "list", "unsupported legacy permissions");
                        v[1].as_array().context("invalid users")?.clone()
                    }
                    None => Vec::new(),
                };
                let matches =
                    |v: &V| v.as_i64().or_else(|| v.as_str()?.parse().ok()) == Some(*user);
                if *permitted && !users.iter().any(matches) {
                    users.push(json!(user));
                }
                if !*permitted {
                    users.retain(|v| !matches(v));
                }
                ensure!(users.len() <= 10000, "user capacity");
                copy_epoch(c, old, h).await?;
                sqlx::query("DELETE FROM records WHERE epoch=? AND store='users' AND key='null'")
                    .bind(&h.epoch)
                    .execute(&mut *c)
                    .await?;
                let mut rows = vec![crate::storage::Record {
                    store: "users".into(),
                    key: "null".into(),
                    pos: 0,
                    value: json!(["list", users]).to_string(),
                }];
                wal::insert(c, &h.epoch, &mut rows).await?;
                return Ok(true);
            }
            Enqueue(entry) => {
                ensure!(old.generation > 0, "initial import required");
                copy_epoch(c, old, h).await?;
                insert_admission(c, &h.epoch, &old.control, entry).await?;
                return Ok(true);
            }
            EnqueueMany { entries } => {
                ensure!(
                    old.generation > 0 && (1..=100).contains(&entries.len()),
                    "admission limit"
                );
                copy_epoch(c, old, h).await?;
                for entry in entries {
                    insert_admission(c, &h.epoch, &old.control, entry).await?;
                }
                return Ok(true);
            }
            QuarantineClear { keys } => {
                ensure!(
                    (1..=5000).contains(&keys.len()),
                    "quarantine selection limit"
                );
                for key in keys {
                    ensure!(
                        !ctrl.owns(key) && ctrl.quarantine.get(key).is_some_and(|f| f.held),
                        "hold changed"
                    );
                    ctrl.quarantine.remove(key);
                }
                copy_epoch(c, old, h).await?;
                // A later queue undo must not reintroduce the cleared job.
                if let Some(epoch) = sqlx::query_scalar::<_, String>("SELECT epoch FROM undo")
                    .fetch_optional(&mut *c)
                    .await?
                {
                    for key in keys {
                        remove(c, &epoch, key).await?;
                    }
                }
                for key in keys {
                    remove(c, &h.epoch, key).await?;
                }
                return Ok(true);
            }
            FailTransient { key } => {
                ensure!(
                    ctrl.active.as_ref() == Some(key) && ctrl.transient.len() < 128,
                    "no active owner or retry limit"
                );
                let(row,meta):(String,Option<String>)=sqlx::query_as("SELECT q.value,m.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.key=q.key AND m.store='queue_meta' WHERE q.epoch=? AND q.key=? AND q.store='queue' AND NOT EXISTS(SELECT 1 FROM records b WHERE b.epoch=q.epoch AND b.key=q.key AND b.store='batches')").bind(&old.epoch).bind(key).fetch_one(&mut *c).await?;
                let record = json!({"job_entry":row,"queue_meta":meta});
                ctrl.transient.insert(key.clone(), record);
                ensure!(
                    serde_json::to_vec(&ctrl.transient)?.len() <= 1 << 20,
                    "retry manifest limit"
                );
                ctrl.active = None;
                ctrl.settle();
                copy_epoch(c, old, h).await?;
                remove(c, &h.epoch, key).await?;
                sqlx::query("DELETE FROM records WHERE epoch IN (SELECT epoch FROM undo) AND bucket='queue' AND key=?").bind(key).execute(c).await?;
                return Ok(true);
            }
            RetryAs {
                key,
                revision,
                metadata,
            } => {
                ensure!(
                    *revision == old.generation
                        && metadata.len() <= 65536
                        && !ctrl.owns(key)
                        && !ctrl.quarantine.contains_key(key),
                    "stale retry"
                );
                let record = ctrl.transient.remove(key).context("expired failure")?;
                let entry = super::admission::Entry {
                    key: key.clone(),
                    entry: record["job_entry"].as_str().context("entry")?.into(),
                    metadata: Some(metadata.clone()),
                    batch: None,
                };
                copy_epoch(c, old, h).await?;
                insert_admission(c, &h.epoch, &old.control, &entry).await?;
                return Ok(true);
            }
            RetryTransient { keys } => {
                ensure!(
                    (1..=128).contains(&keys.len()),
                    "invalid transient selection"
                );
                copy_epoch(c, old, h).await?;
                for key in keys {
                    let record = h
                        .control
                        .transient
                        .remove(key)
                        .context("stale transient retry")?;
                    ensure!(
                        !h.control.owns(key) && !h.control.quarantine.contains_key(key),
                        "protected retry"
                    );
                    let entry = super::admission::Entry {
                        key: key.clone(),
                        entry: record["job_entry"]
                            .as_str()
                            .context("invalid entry")?
                            .into(),
                        metadata: record["queue_meta"].as_str().map(String::from),
                        batch: None,
                    };
                    insert_admission(c, &h.epoch, &old.control, &entry).await?;
                }
                return Ok(true);
            }
            QuarantineReplay { jobs } => {
                ensure!(
                    (1..=5000).contains(&jobs.len()),
                    "quarantine selection limit"
                );
                copy_epoch(c, old, h).await?;
                let ctrl = &mut h.control;
                for (key, entry) in jobs {
                    ensure!(
                        key == &entry.key
                            && !ctrl.owns(key)
                            && ctrl.quarantine.get(key).is_some_and(|f| f.held),
                        "hold changed"
                    );
                    let existing: Option<String> = sqlx::query_scalar(
                        "SELECT value FROM records WHERE epoch=? AND store='queue' AND key=?",
                    )
                    .bind(&h.epoch)
                    .bind(key)
                    .fetch_optional(&mut *c)
                    .await?;
                    if let Some(existing) = existing {
                        ensure!(
                            plain(&serde_json::from_str(&existing)?)
                                == plain(&serde_json::from_str(&entry.entry)?),
                            "queue identity collision"
                        );
                    } else {
                        insert_admission(c, &h.epoch, &old.control, entry).await?;
                    }
                    ctrl.quarantine.remove(key);
                }
                return Ok(true);
            }
            Claim { now, options } => {
                let Some(pick) = choose(c, &old.epoch, ctrl, options, *now).await? else {
                    bail!("no eligible job")
                };
                ctrl.active = Some(pick.key.clone());
                let stamp = options.mode == Mode::SmartHybrid
                    && sqlx::query_scalar::<_, bool>(
                        "SELECT EXISTS(SELECT 1 FROM jobs WHERE epoch=? AND stamp=0)",
                    )
                    .bind(&old.epoch)
                    .fetch_one(&mut *c)
                    .await?;
                let fifo = options.mode == Mode::Fifo;
                if stamp || fifo && (options.quick || options.grouping) {
                    copy_epoch(c, old, h).await?;
                    if stamp {
                        // One SQL pass over missing ages, including rows with no metadata.
                        sqlx::query("INSERT INTO records SELECT ?,'queue','queue_meta',j.key,(SELECT coalesce(max(pos)+1,0) FROM records WHERE epoch=? AND store='queue_meta')+row_number() OVER(ORDER BY j.pos),? FROM jobs j WHERE j.epoch=? AND j.stamp=0 AND NOT EXISTS(SELECT 1 FROM records m WHERE m.epoch=? AND m.store='queue_meta' AND m.key=j.key)").bind(&h.epoch).bind(&h.epoch).bind(json!(["dict",[]]).to_string()).bind(&old.epoch).bind(&h.epoch).execute(&mut *c).await?;
                        sqlx::query("UPDATE records SET value=json_insert(json_set(value,'$[1]',json(coalesce((SELECT json_group_array(json(v.value)) FROM json_each(records.value,'$[1]') v WHERE json_extract(v.value,'$[0]')!='enqueued_at'),'[]'))),'$[1][#]',json_array('enqueued_at',?)) WHERE epoch=? AND store='queue_meta' AND json_extract(value,'$[0]')='dict' AND key IN (SELECT key FROM jobs WHERE epoch=? AND stamp=0)").bind(now).bind(&h.epoch).bind(&old.epoch).execute(&mut *c).await?;
                    }
                    if fifo && options.quick {
                        h.control.quick_streak = pick.streak;
                        clear_markers(c, old, h, None).await?;
                        if let Some(k) = pick.mark {
                            patch(c, &h.epoch, &k, "quick_streak", Some(json!(pick.streak))).await?
                        }
                    }
                    if fifo && let Some(group) = pick.series {
                        clear_markers(c, old, h, Some(&group)).await?;
                        if let Some(k) = pick.next {
                            patch(c, &h.epoch, &k, "continue_series", Some(json!(true))).await?
                        }
                    }
                    return Ok(true);
                }
            }
            Release { key } => {
                ensure!(ctrl.active.as_ref() == Some(key), "owner mismatch");
                ctrl.active = None;
                ctrl.settle()
            }
            Deliver { key } => {
                ensure!(
                    ctrl.active.as_ref() == Some(key) && ctrl.uploads.len() < 2,
                    "invalid delivery"
                );
                ctrl.active = None;
                ctrl.uploads.push(key.clone());
            }
            Delivered { key, .. } | Complete { key } => {
                if let Delivered {
                    receipts, complete, ..
                } = self
                {
                    ensure!(
                        ctrl.uploads.contains(key)
                            && receipts
                                .as_array()
                                .is_some_and(|a| (1..=2).contains(&a.len()))
                            && receipts.to_string().len() < 1024
                    );
                    if ctrl.receipts.len() >= 128 {
                        ctrl.receipts.remove(0);
                    }
                    ctrl.receipts.push(
                        json!({"job":hex(key.as_bytes()),"targets":receipts,"complete":complete}),
                    );
                    if !complete {
                        return Ok(false);
                    }
                }
                ensure!(ctrl.owns(key), "owner mismatch");
                if ctrl.active.as_ref() == Some(key) {
                    ctrl.active = None
                }
                ctrl.uploads.retain(|k| k != key);
                ctrl.quarantine.remove(key);
                ctrl.settle();
                copy_epoch(c, old, h).await?;
                remove(c, &h.epoch, key).await?;
                // Never resurrect completed work on undo.
                sqlx::query("DELETE FROM records WHERE epoch IN (SELECT epoch FROM undo) AND bucket='queue' AND key=?").bind(key).execute(c).await?;
                return Ok(true);
            }
            TimedPause { until } => {
                ensure!(until.is_finite() && *until > 0., "invalid pause deadline");
                ctrl.paused = false;
                ctrl.pause_until = Some(*until);
            }
            ClearPending { keys, now } => {
                ensure!(
                    (1..=5000).contains(&keys.len())
                        && keys.iter().collect::<BTreeSet<_>>().len() == keys.len(),
                    "invalid clear selection"
                );
                let reserved = pinned(c, old).await?;
                enforce_pending(c, old, keys).await?;
                if !old.control.paused && !old.control.pause_until.is_some_and(|until| until > *now)
                {
                    ensure!(
                        !keys.iter().any(|key| reserved.contains(key)),
                        "protected selection"
                    );
                }
                save_undo(c, old, *now, "del").await?;
                copy_epoch(c, old, h).await?;
                for key in keys {
                    remove(c, &h.epoch, key).await?;
                }
                return Ok(true);
            }
            StudioOptions { key, options, now } => {
                let reserved = pinned(c, old).await?;
                ensure!(!reserved.contains(key), "protected selection");
                enforce_pending(c, old, std::slice::from_ref(key)).await?;
                let fields = options
                    .as_object()
                    .context("studio options must be an object")?;
                ensure!((1..=16).contains(&fields.len()), "invalid studio options");
                for (field, value) in fields {
                    ensure!(
                        matches!(
                            field.as_str(),
                            "trim_from"
                                | "trim_to"
                                | "crop"
                                | "audio_map"
                                | "sub_map"
                                | "subtitle_mode"
                                | "subtitle_asset"
                                | "preset"
                                | "studio"
                                | "target_size"
                                | "target_size_bytes"
                                | "target_size_label"
                                | "ladder"
                                | "rename"
                                | "spoiler"
                                | "auto_sub_mode"
                                | "auto_sub_profile"
                        ) && value.to_string().len()
                            <= if field == "subtitle_asset" {
                                1400000
                            } else {
                                16384
                            },
                        "invalid studio field"
                    );
                }
                save_undo(c, old, *now, "studio").await?;
                copy_epoch(c, old, h).await?;
                for (field, value) in fields {
                    patch(
                        c,
                        &h.epoch,
                        key,
                        field,
                        (!value.is_null()).then(|| value.clone()),
                    )
                    .await?;
                }
                return Ok(true);
            }
            Pause => {
                ctrl.paused = true;
                ctrl.pause_until = None;
            }
            Arm => ctrl.pause_after_current = true,
            Disarm => ctrl.pause_after_current = false,
            Boundary { prefetch, abtest } => {
                ctrl.prefetch = *prefetch;
                ctrl.abtest = *abtest;
                ctrl.settle()
            }
            Drain => {
                if !ctrl.maintenance {
                    ctrl.draining = true
                }
            }
            Resume => {
                ctrl.paused = false;
                ctrl.pause_until = None;
                ctrl.pause_after_current = false;
                ctrl.maintenance = false;
                ctrl.draining = false
            }
            Failure {
                key,
                record,
                threshold,
            } => {
                ensure!(*threshold > 0, "invalid threshold");
                if permanent(record) {
                    let r = ctrl.quarantine.entry(key.clone()).or_default();
                    r.count = r.count.saturating_add(1);
                    r.record = record.clone();
                    r.held = r.count >= *threshold;
                }
            }
            Success { key } => {
                ctrl.quarantine.remove(key);
            }
            Sort {
                mode,
                descending,
                now,
            } => {
                save_undo(c, old, *now, "sort").await?;
                copy_epoch(c, old, h).await?;
                let pins = if old.control.paused && !old.control.busy() {
                    vec![]
                } else {
                    pinned(c, old).await?
                };
                super::order::sort(c, h, mode, *descending, &pins).await?;
                return Ok(true);
            }
            Move { key, to } => {
                let pins = pinned(c, old).await?;
                ensure!(!pins.contains(key), "protected source");
                let from: i64 = sqlx::query_scalar("SELECT pos FROM jobs WHERE epoch=? AND key=?")
                    .bind(&old.epoch)
                    .bind(key)
                    .fetch_one(&mut *c)
                    .await?;
                let target: String = sqlx::query_scalar(
                    "SELECT key FROM jobs WHERE epoch=? ORDER BY pos LIMIT 1 OFFSET ?",
                )
                .bind(&old.epoch)
                .bind(i64::try_from(*to)?)
                .fetch_one(&mut *c)
                .await?;
                ensure!(
                    !pins.contains(&target) && &target != key,
                    "invalid destination"
                );
                copy_epoch(c, old, h).await?;
                // Reassign pending ordinals only. Protected rows retain their positions.
                sqlx::query("UPDATE records SET pos=-1-pos WHERE epoch=? AND store='queue' AND key NOT IN (SELECT value FROM json_each(?))").bind(&h.epoch).bind(serde_json::to_string(&pins)?).execute(&mut *c).await?;
                sqlx::query("WITH slots AS MATERIALIZED (SELECT key,-1-pos p FROM records WHERE epoch=?1 AND store='queue' AND pos<0), dst AS (SELECT p FROM slots WHERE key=?2), ranked AS MATERIALIZED (SELECT key,row_number() OVER(ORDER BY CASE WHEN key=?3 THEN (SELECT p FROM dst) ELSE p END,CASE WHEN key=?3 THEN CASE WHEN (SELECT p FROM dst)>?4 THEN 1 ELSE -1 END ELSE 0 END) i FROM slots), ord AS MATERIALIZED (SELECT p,row_number() OVER(ORDER BY p) i FROM slots) UPDATE records AS r SET pos=ord.p FROM ranked JOIN ord USING(i) WHERE r.epoch=?1 AND r.store='queue' AND r.key=ranked.key").bind(&h.epoch).bind(target).bind(key).bind(from).execute(c).await?;
                return Ok(true);
            }
            Bulk {
                keys,
                kind,
                now,
                mode,
                value,
            } => {
                let pins = pinned(c, old).await?;
                ensure!(
                    !keys.is_empty()
                        && keys.len() <= 5000
                        && keys.iter().collect::<BTreeSet<_>>().len() == keys.len(),
                    "invalid bulk"
                );
                ensure!(
                    keys.iter()
                        .all(|k| !ctrl.owns(k) && (!pins.contains(k) || kind == "resume")),
                    "protected selection"
                );
                let count:i64=sqlx::query_scalar("SELECT count(*) FROM jobs WHERE epoch=? AND key IN (SELECT value FROM json_each(?))").bind(&old.epoch).bind(serde_json::to_string(keys)?).fetch_one(&mut *c).await?;
                ensure!(count == keys.len() as i64, "selection changed");
                save_undo(c, old, *now, kind).await?;
                copy_epoch(c, old, h).await?;
                match kind.as_str() {
                    "top" | "bottom" => {
                        reorder(c, &h.epoch, &pins, keys, kind == "top").await?;
                        if kind == "top" && *mode != Mode::Fifo {
                            for k in keys {
                                patch(c, &h.epoch, k, "queue_front", Some(json!(true))).await?
                            }
                        }
                    }
                    "del" => {
                        for k in keys {
                            remove(c, &h.epoch, k).await?
                        }
                    }
                    "pause" | "resume" => {
                        for k in keys {
                            patch(
                                c,
                                &h.epoch,
                                k,
                                "host_paused",
                                (kind == "pause").then_some(json!(true)),
                            )
                            .await?
                        }
                    }
                    "preset" | "pri" | "target" => {
                        for k in keys {
                            let row:Option<String>=sqlx::query_scalar("SELECT value FROM records WHERE epoch=? AND store='queue_meta' AND key=?").bind(&h.epoch).bind(k).fetch_optional(&mut *c).await?;
                            let m = plain(&serde_json::from_str(row.as_deref().unwrap_or("null"))?);
                            let mut explicit = m["explicit_fields"]
                                .as_array()
                                .into_iter()
                                .flatten()
                                .filter_map(V::as_str)
                                .map(|v| v.trim().to_lowercase())
                                .collect::<BTreeSet<_>>();
                            explicit.insert(kind.clone());
                            match kind.as_str() {
                                "pri" => {
                                    ensure!(
                                        value.as_i64().is_some_and(|v| (0..=2).contains(&v)),
                                        "invalid priority"
                                    );
                                    patch(
                                        c,
                                        &h.epoch,
                                        k,
                                        "priority",
                                        (*value != 1).then(|| value.clone()),
                                    )
                                    .await?
                                }
                                "preset" => {
                                    ensure!(
                                        value.is_null()
                                            || value
                                                .as_str()
                                                .is_some_and(|v| !v.is_empty() && v.len() <= 128),
                                        "bad resolved preset"
                                    );
                                    patch(
                                        c,
                                        &h.epoch,
                                        k,
                                        "preset",
                                        (!value.is_null()).then(|| value.clone()),
                                    )
                                    .await?
                                }
                                _ => {
                                    ensure!(
                                        value.is_null()
                                            || value["bytes"]
                                                .as_i64()
                                                .is_some_and(|n| n >= 5242880)
                                                && value["label"].is_string(),
                                        "bad resolved target"
                                    );
                                    patch(c, &h.epoch, k, "target_size", None).await?;
                                    for f in ["bytes", "label"] {
                                        patch(
                                            c,
                                            &h.epoch,
                                            k,
                                            &format!("target_size_{f}"),
                                            (!value.is_null()).then(|| value[f].clone()),
                                        )
                                        .await?
                                    }
                                }
                            }
                            patch(
                                c,
                                &h.epoch,
                                k,
                                "explicit_fields",
                                Some(json!(["list", explicit])),
                            )
                            .await?;
                        }
                        if kind == "pri" {
                            reorder(c, &h.epoch, &pins, &[], false).await?;
                            super::order::sort(c, h, "pri", false, &pins).await?
                        }
                    }
                    _ => bail!("unsupported mutation"),
                }
                return Ok(true);
            }
            Dedup { scope, now } => {
                let keys = super::dedup::duplicates(c, old, scope).await?;
                if !keys.is_empty() {
                    save_undo(c, old, *now, "del").await?;
                    copy_epoch(c, old, h).await?;
                    for k in keys {
                        remove(c, &h.epoch, &k).await?
                    }
                    return Ok(true);
                }
            }
            Undo { now, pressure } | ClearUndo { now, pressure } => {
                let row = sqlx::query("SELECT epoch,expires,action FROM undo")
                    .fetch_optional(&mut *c)
                    .await?;
                if let Some(row) = row {
                    let expired = *pressure >= 80. || *now > row.get::<f64, _>(1);
                    if expired || matches!(self, Undo { .. }) {
                        sqlx::query("DELETE FROM undo").execute(&mut *c).await?;
                    }
                    if expired {
                        sqlx::query("DELETE FROM records WHERE epoch=? AND epoch<>?")
                            .bind(row.get::<String, _>(0))
                            .bind(&old.epoch)
                            .execute(&mut *c)
                            .await?;
                    }
                    if matches!(self, Undo { .. }) && !expired {
                        let action: &str = row.get(2);
                        let pins = if action == "sort" && old.control.paused && !old.control.busy()
                        {
                            vec![]
                        } else {
                            pinned(c, old).await?
                        };
                        let snapshot: String = row.get(0);
                        h.epoch = ObjectId::new().to_hex();
                        sqlx::query("INSERT INTO records SELECT ?,bucket,store,key,pos,value FROM records WHERE epoch=?").bind(&h.epoch).bind(snapshot).execute(&mut *c).await?;
                        if action == "sort" {
                            // Fill only currently pending slots in the saved order.
                            sqlx::query(
                                "UPDATE records SET pos=-1-pos WHERE epoch=? AND store='queue'",
                            )
                            .bind(&h.epoch)
                            .execute(&mut *c)
                            .await?;
                            sqlx::query("WITH pinned AS MATERIALIZED (SELECT value AS key FROM json_each(?1)),
                              slots AS MATERIALIZED (SELECT pos,row_number() OVER(ORDER BY pos) n FROM jobs WHERE epoch=?2 AND key NOT IN pinned),
                              pending AS MATERIALIZED (SELECT key,row_number() OVER(ORDER BY pos DESC) n FROM records WHERE epoch=?3 AND store='queue' AND key NOT IN pinned),
                              restored AS (SELECT key,pos FROM pending JOIN slots USING(n) UNION ALL SELECT key,pos FROM jobs WHERE epoch=?2 AND key IN pinned)
                              UPDATE records AS r SET pos=restored.pos FROM restored WHERE r.epoch=?3 AND r.store='queue' AND r.key=restored.key")
                              .bind(serde_json::to_string(&pins)?).bind(&old.epoch).bind(&h.epoch).execute(&mut *c).await?;
                        } else {
                            reorder(c, &h.epoch, &pins, &[], false).await?;
                        }
                        // Files detached by committed removal no longer exist.
                        if action == "del" {
                            let keys=sqlx::query_scalar::<_,String>("SELECT key FROM records WHERE epoch=? AND store='queue_meta' AND key NOT IN (SELECT key FROM jobs WHERE epoch=?) AND EXISTS (SELECT 1 FROM json_each(records.value,'$[1]') WHERE json_extract(value,'$[0]')='web_subtitle') LIMIT 5001").bind(&h.epoch).bind(&old.epoch).fetch_all(&mut *c).await?;
                            ensure!(keys.len() <= 5000, "undo limit");
                            for k in keys {
                                patch(c, &h.epoch, &k, "web_subtitle", None).await?;
                                patch(c, &h.epoch, &k, "subtitle_mode", None).await?;
                            }
                        }
                        sqlx::query("UPDATE records AS r SET value=m.value FROM records m WHERE r.epoch=? AND m.epoch=? AND r.store=m.store AND r.store IN ('batches','queue_meta') AND r.key=m.key AND r.key IN (SELECT value FROM json_each(?))").bind(&h.epoch).bind(&old.epoch).bind(serde_json::to_string(&pins)?).execute(c).await?;
                        return Ok(true);
                    }
                }
            }
        }
        Ok(false)
    }
}
async fn clear_markers(
    c: &mut SqliteConnection,
    old: &Manifest,
    h: &Manifest,
    group: Option<&str>,
) -> Result<()> {
    let field = if group.is_some() {
        "continue_series"
    } else {
        "quick_streak"
    };
    sqlx::query("UPDATE records AS m SET value=json_set(value,'$[1]',json((SELECT json_group_array(json(v.value)) FROM json_each(m.value,'$[1]') v WHERE json_extract(v.value,'$[0]')<>?))) WHERE epoch=? AND store='queue_meta' AND json_extract(value,'$[0]')='dict' AND key IN (SELECT key FROM jobs WHERE epoch=? AND (? IS NULL OR series=?))").bind(field).bind(&h.epoch).bind(&old.epoch).bind(group).bind(group).execute(c).await?;
    Ok(())
}

#[cfg(test)]
mod admin_tests {
    use super::*;

    #[tokio::test]
    async fn retry_restores_the_original_entry_once() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let db = wal::Wal::open(&dir.path().join("db")).await?;
        let key = json!(["tuple", [101, 4]]).to_string();
        let entry = json!(["list", ["item.mkv", [101, null], []]]).to_string();
        let original = Manifest {
            epoch: "first".into(),
            generation: 1,
            control: Control {
                active: Some(key.clone()),
                ..Default::default()
            },
            ..Default::default()
        };
        let mut tx = db.writer.begin().await?;
        let mut rows = vec![crate::storage::Record {
            store: "queue".into(),
            key: key.clone(),
            value: entry.clone(),
            pos: 0,
        }];
        wal::insert(&mut tx, &original.epoch, &mut rows).await?;
        let mut failed = original.clone();
        Action::FailTransient { key: key.clone() }
            .stage(&mut tx, &original, &mut failed)
            .await?;
        assert!(failed.control.active.is_none());
        let mut ready = failed.clone();
        let retry = Action::RetryTransient { keys: vec![key] };
        retry.stage(&mut tx, &failed, &mut ready).await?;
        let value: String =
            sqlx::query_scalar("SELECT value FROM records WHERE epoch=? AND store='queue'")
                .bind(&ready.epoch)
                .fetch_one(&mut *tx)
                .await?;
        assert_eq!(value, entry);
        assert!(
            retry
                .stage(&mut tx, &ready, &mut ready.clone())
                .await
                .is_err()
        );
        Ok(())
    }

    #[tokio::test]
    async fn quarantine_clear_removes_stranded_metadata_and_retains_other_rows() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let db = wal::Wal::open(&dir.path().join("test.sqlite")).await?;
        let key = r#"["tuple",[1,2]]"#.to_owned();
        let other = r#"["tuple",[1,3]]"#.to_owned();
        let base = Manifest {
            epoch: "old".to_owned(),
            generation: 1,
            control: Control {
                quarantine: [(
                    key.clone(),
                    Failure {
                        count: 2,
                        held: true,
                        record: json!({"name":"bad.mkv"}),
                    },
                )]
                .into(),
                ..Default::default()
            },
            ..Default::default()
        };
        let mut tx = db.writer.begin().await?;
        let mut rows = vec![];
        for (pos, k) in [&key, &other].into_iter().enumerate() {
            rows.push(crate::storage::Record {
                store: "queue".into(),
                key: k.clone(),
                pos: pos as i64,
                value: r#"["list",["test.mkv",[1,null]]]"#.into(),
            });
        }
        rows.push(crate::storage::Record {
            store: "queue_meta".into(),
            key: key.clone(),
            pos: 0,
            value: r#"["dict",[]]"#.into(),
        });
        wal::insert(&mut tx, &base.epoch, &mut rows).await?;
        let mut head = base.clone();
        assert!(
            Action::QuarantineClear {
                keys: vec![key.clone()]
            }
            .stage(&mut tx, &base, &mut head)
            .await?
        );
        assert!(head.control.quarantine.is_empty());
        let remaining: Vec<String> =
            sqlx::query_scalar("SELECT key FROM records WHERE epoch=? ORDER BY pos")
                .bind(&head.epoch)
                .fetch_all(&mut *tx)
                .await?;
        assert_eq!(remaining, [other]);
        let source: i64 = sqlx::query_scalar("SELECT count(*) FROM records WHERE epoch=?")
            .bind(&base.epoch)
            .fetch_one(&mut *tx)
            .await?;
        assert_eq!(source, 3);
        Ok(())
    }
}
