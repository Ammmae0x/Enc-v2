use crate::{ingress, ops::mutate, queue_admin::encode, web::Shared};
use axum::{body::Bytes, http::StatusCode as S};
use enc_state::{
    queue::{
        admission::Entry,
        mutations::{Action, pinned},
        scheduler::plain,
    },
    storage::{Manifest, State},
};
use futures_util::{TryStreamExt, stream};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    io::{Read, Write},
    time::{SystemTime, UNIX_EPOCH},
};

const LIMIT: usize = 8 << 20;
const EXPANDED: usize = 32 << 20;

fn unavailable(_: impl std::fmt::Display) -> S {
    S::SERVICE_UNAVAILABLE
}

pub async fn multipart(content_type: &str, bytes: Bytes) -> Result<Value, S> {
    if bytes.len() > LIMIT {
        return Err(S::PAYLOAD_TOO_LARGE);
    }
    let boundary = multer::parse_boundary(content_type).map_err(|_| S::UNSUPPORTED_MEDIA_TYPE)?;
    let mut multipart = multer::Multipart::new(
        stream::once(async move { Ok::<_, std::io::Error>(bytes) }),
        boundary,
    );
    let mut fields = BTreeMap::new();
    while let Some(field) = multipart.next_field().await.map_err(|_| S::BAD_REQUEST)? {
        let name = field.name().ok_or(S::BAD_REQUEST)?.to_owned();
        if !matches!(
            name.as_str(),
            "file" | "mode" | "dry_run" | "confirm" | "confirm_empty"
        ) || fields.contains_key(&name)
        {
            return Err(S::BAD_REQUEST);
        }
        let is_gz = if name == "file" {
            let filename = field
                .file_name()
                .ok_or(S::BAD_REQUEST)?
                .to_ascii_lowercase();
            if !filename.ends_with(".json") && !filename.ends_with(".json.gz") {
                return Err(S::BAD_REQUEST);
            }
            filename.ends_with(".json.gz")
        } else {
            false
        };
        let data = field.bytes().await.map_err(|_| S::BAD_REQUEST)?;
        let value = if name == "file" {
            if is_gz {
                tokio::task::spawn_blocking(move || {
                    let mut decoded = Vec::new();
                    flate2::read::GzDecoder::new(data.as_ref())
                        .take((EXPANDED + 1) as u64)
                        .read_to_end(&mut decoded)
                        .map_err(|_| S::BAD_REQUEST)?;
                    if decoded.len() > EXPANDED {
                        return Err(S::PAYLOAD_TOO_LARGE);
                    }
                    serde_json::from_slice(&decoded).map_err(|_| S::BAD_REQUEST)
                })
                .await
                .map_err(unavailable)??
            } else {
                serde_json::from_slice(&data).map_err(|_| S::BAD_REQUEST)?
            }
        } else {
            if data.len() > 64 {
                return Err(S::BAD_REQUEST);
            }
            Value::String(
                std::str::from_utf8(&data)
                    .map_err(|_| S::BAD_REQUEST)?
                    .into(),
            )
        };
        fields.insert(name, value);
    }
    Ok(json!(fields))
}

fn qid(row: &Value) -> Option<String> {
    let id = row.get("queue_id")?;
    let atom = |v: &Value| {
        v.is_i64()
            || v.as_str()
                .is_some_and(|s| !s.trim().is_empty() && s.len() <= 256)
    };
    if let Some(items) = id.as_array() {
        if !items.is_empty()
            && items.len() <= 8
            && items.iter().all(atom)
            && (items.len() == 2 || row["queue_id_is_tuple"] == true)
        {
            return Some(json!(["tuple", items]).to_string());
        }
        None
    } else {
        atom(id).then(|| id.to_string())
    }
}

fn queue_entry(value: &Value) -> Option<Value> {
    let fields = value.as_array()?;
    let name = fields.first()?.as_str()?.trim();
    if name.is_empty() || name.len() > 512 || name.chars().any(char::is_control) {
        return None;
    }
    let default = json!([null, null, ["tg", "None"], null, [true, null]]);
    let settings = fields.get(2).filter(|v| v.is_array()).unwrap_or(&default);
    let sender = fields.get(1).and_then(|v| v.get(0)).unwrap_or(&Value::Null);
    let mode = settings[2][0].as_str().unwrap_or("tg");
    if !matches!(
        mode,
        "tg" | "telegram" | "aria2" | "http" | "yt-dlp" | "qbit"
    ) {
        return None;
    }
    let source = settings[4][1].as_str().unwrap_or_default();
    let uri = (!source.is_empty()).then_some(source);
    Some(json!([
        "list",
        [
            name,
            ["tuple", [sender, null]],
            [
                "tuple",
                [
                    encode(&settings[0]),
                    encode(&settings[1]),
                    ["tuple", [mode, settings[2][1]]],
                    encode(&settings[3]),
                    ["tuple", [uri.is_some() && settings[4][0] != false, uri]]
                ]
            ]
        ]
    ]))
}

pub async fn export(db: &State, head: &Manifest) -> Result<Value, S> {
    let mut tx = db.local.readers.begin().await.map_err(unavailable)?;
    let mut rows = sqlx::query_as::<_, (String, String, String)>(
        "SELECT store,key,value FROM records WHERE epoch=? AND bucket='queue' ORDER BY store,pos",
    )
    .bind(&head.epoch)
    .fetch(&mut *tx);
    let mut queue = Vec::new();
    let mut meta = Vec::new();
    let mut warnings = Vec::new();
    let mut bytes = 0usize;
    while let Some((store, key, value)) = rows.try_next().await.map_err(unavailable)? {
        bytes += key.len() + value.len();
        if bytes > EXPANDED {
            return Err(S::PAYLOAD_TOO_LARGE);
        }
        let id: Value = serde_json::from_str(&key).map_err(unavailable)?;
        let value = plain(&serde_json::from_str(&value).map_err(unavailable)?);
        let identifier = json!({"queue_id":plain(&id),"queue_id_is_tuple":id[0]=="tuple"});
        if store == "queue" {
            if let Some(entry) = queue_entry(&value) {
                let mut item = identifier;
                item["entry"] = plain(&entry);
                queue.push(item);
            } else if warnings.len() < 16 {
                warnings.push("Skipped an unsupported queue entry");
            }
        } else if store == "queue_meta" && value.is_object() {
            let mut item = identifier;
            let mut clean = value;
            if let Some(map) = clean.as_object_mut() {
                for key in ["web_subtitle", "subtitle_path", "aux_subtitle_path"] {
                    if map.remove(key).is_some() && warnings.len() < 16 {
                        warnings.push("Workspace subtitle attachment omitted");
                    }
                }
            }
            item["meta"] = clean;
            meta.push(item);
        } else if store == "batches" && warnings.len() < 16 {
            warnings.push("Batch selection requires separate export");
        }
    }
    let time = chrono::DateTime::<chrono::Utc>::from(SystemTime::now());
    Ok(
        json!({"schema":"enc_v2_backup","version":1,"exported_at":time.to_rfc3339(),
        "exported_ts":time.timestamp_millis() as f64/1000.,
        "queue":queue,"queue_meta":meta,"web_subtitles":{},"batch_queue":[],
        "failed_jobs":[],"quarantine":{},"presets":{},"autorules":[],"settings":{},"export_warnings":warnings}),
    )
}

pub async fn restore(
    db: &mut State,
    web: &Shared,
    head: &Manifest,
    fields: Value,
) -> Result<Value, S> {
    let replace = match fields["mode"].as_str().unwrap_or("merge") {
        "merge" => false,
        "replace" => true,
        _ => return Err(S::BAD_REQUEST),
    };
    let mode = if replace { "replace" } else { "merge" };
    let dry_run = match fields["dry_run"].as_str().unwrap_or("true") {
        "true" => true,
        "false" => false,
        _ => return Err(S::BAD_REQUEST),
    };
    if !dry_run && fields["confirm"] != "true" {
        return Err(S::BAD_REQUEST);
    }
    let file = &fields["file"];
    if !file.is_object()
        || !file["schema"].is_null() && file["schema"] != "enc_v2_backup"
        || !file["version"].is_null() && file["version"] != 1
    {
        return Err(S::BAD_REQUEST);
    }
    // The queue-only importer refuses to discard portable sections it cannot restore.
    for section in [
        "batch_queue",
        "web_subtitles",
        "failed_jobs",
        "quarantine",
        "presets",
        "autorules",
        "settings",
    ] {
        match &file[section] {
            Value::Null => {}
            Value::Object(v) if v.is_empty() => {}
            Value::Array(v) if v.is_empty() => {}
            _ => return Err(S::UNPROCESSABLE_ENTITY),
        }
    }
    let rows = file["queue"]
        .as_array()
        .filter(|rows| rows.len() <= 25000)
        .ok_or(S::BAD_REQUEST)?;
    if replace && rows.is_empty() && !dry_run && fields["confirm_empty"] != "true" {
        return Err(S::BAD_REQUEST);
    }
    let mut cursor = db.local.readers.acquire().await.map_err(unavailable)?;
    let pins = pinned(&mut cursor, head).await.map_err(unavailable)?;
    let mut selected=sqlx::query_as::<_,(String,Option<String>)>(
        "SELECT q.key,m.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.store='queue_meta' AND m.key=q.key WHERE q.epoch=? AND q.store='queue' ORDER BY q.pos"
    ).bind(&head.epoch).fetch(&mut *cursor);
    let mut seen = BTreeSet::new();
    let mut uids = BTreeSet::new();
    while let Some((key, meta)) = selected.try_next().await.map_err(unavailable)? {
        if replace && !pins.contains(&key) {
            continue;
        }
        if let Some(meta) = meta {
            let meta = plain(&serde_json::from_str(&meta).map_err(unavailable)?);
            if let Some(uid) = meta["file_unique_id"]
                .as_str()
                .filter(|uid| !uid.is_empty())
            {
                uids.insert(uid.to_owned());
            }
        }
        seen.insert(key);
        if seen.len() > 25000 {
            return Err(S::PAYLOAD_TOO_LARGE);
        }
    }
    drop(selected);
    drop(cursor);
    let mut meta = BTreeMap::new();
    if let Some(entries) = file.get("queue_meta").filter(|v| !v.is_null()) {
        let entries = entries
            .as_array()
            .filter(|rows| rows.len() <= 25000)
            .ok_or(S::BAD_REQUEST)?;
        for row in entries {
            let key = qid(row).ok_or(S::BAD_REQUEST)?;
            if row["meta"].as_object().is_none_or(|v| {
                ["web_subtitle", "aux_subtitle_path", "subtitle_path"]
                    .iter()
                    .any(|key| v.contains_key(*key))
            }) {
                return Err(S::BAD_REQUEST);
            }
            meta.insert(key, &row["meta"]);
        }
    }
    let (mut skipped_qid, mut skipped_uid) = (0, 0);
    let mut entries = Vec::new();
    for row in rows {
        let key = qid(row).ok_or(S::BAD_REQUEST)?;
        let entry = queue_entry(&row["entry"]).ok_or(S::BAD_REQUEST)?;
        let decoded = plain(&entry);
        if let Some(url) = decoded[2][4][1].as_str().filter(|v| !v.is_empty()) {
            let parsed = ingress::parse(url).map_err(|_| S::BAD_REQUEST)?;
            ingress::resolve(&parsed)
                .await
                .map_err(|_| S::BAD_REQUEST)?;
        }
        if seen.contains(&key) {
            skipped_qid += 1;
            continue;
        }
        let metadata = meta.get(&key).copied().unwrap_or(&Value::Null);
        if let Some(uid) = metadata["file_unique_id"]
            .as_str()
            .filter(|uid| !uid.is_empty())
            && !uids.insert(uid.to_owned())
            && metadata["force_dup"] != true
        {
            skipped_uid += 1;
            continue;
        }
        seen.insert(key.clone());
        entries.push(Entry {
            key,
            entry: entry.to_string(),
            metadata: (!metadata.is_null()).then(|| encode(metadata).to_string()),
            batch: None,
        });
    }
    let summary = json!({"queue_added":entries.len(),"queue_skipped_qid":skipped_qid,
        "queue_skipped_uid":skipped_uid,"queue_total":seen.len(),"mode":mode,"batches_restored":0,"batches_pruned":0,"failed_restored":0});
    if dry_run {
        return Ok(
            json!({"ok":true,"dry_run":true,"mode":mode,"preview":summary,"empty_replace":replace&&rows.is_empty()}),
        );
    }
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64();
    if replace || !entries.is_empty() {
        mutate(
            db,
            web,
            Action::RestoreQueue {
                entries,
                replace,
                now,
            },
        )
        .await
        .map_err(unavailable)?;
    }
    Ok(json!({"ok":true,"dry_run":false,"summary":summary}))
}

pub fn gzip(value: &Value) -> Result<Vec<u8>, S> {
    let mut encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
    serde_json::to_writer(&mut encoder, value).map_err(unavailable)?;
    encoder.flush().map_err(unavailable)?;
    let body = encoder.finish().map_err(unavailable)?;
    if body.len() >= LIMIT - (64 << 10) {
        return Err(S::PAYLOAD_TOO_LARGE);
    }
    Ok(body)
}

#[tokio::test]
async fn multipart_checks_fields_and_decodes_backup() {
    let data=Bytes::from_static(b"--test\r\nContent-Disposition: form-data; name=\"mode\"\r\n\r\nmerge\r\n--test\r\nContent-Disposition: form-data; name=\"file\"; filename=\"queue.json\"\r\n\r\n{\"queue\":[]}\r\n--test--\r\n");
    let doc = multipart("multipart/form-data; boundary=test", data)
        .await
        .unwrap();
    assert_eq!(doc["file"]["queue"], json!([]));
    assert_eq!(doc["mode"], "merge");
    assert!(multipart("application/json", Bytes::new()).await.is_err());
    assert_eq!(
        qid(&json!({"queue_id":[1,2],"queue_id_is_tuple":true})).as_deref(),
        Some(r#"["tuple",[1,2]]"#)
    );
}
