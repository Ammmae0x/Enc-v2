//! Sort through disk-backed SQLite slots so protected keys never move.
use super::scheduler::*;
use crate::storage::Manifest;
use anyhow::{Result, ensure};
use regex::Regex;
use serde_json::Value as V;
use sqlx::{Row, SqliteConnection};
use std::sync::LazyLock;
use unicode_casefold::UnicodeCaseFold;
fn natural(name: &str) -> String {
    static DIGITS: LazyLock<Regex> = LazyLock::new(|| Regex::new("[0-9]+").unwrap());
    let raw = name.case_fold().collect::<String>();
    DIGITS
        .replace_all(&raw, |m: &regex::Captures| {
            if m[0].len() < 20 {
                format!("\x01{:020}", m[0].parse::<u64>().unwrap())
            } else {
                m[0].to_string()
            }
        })
        .into_owned()
}
fn sort_batch(v: &mut V, desc: bool) -> bool {
    let files = plain(&v[1][0])["file_list"].take();
    let Some(files) = files.as_array() else {
        return false;
    };
    if v[1][1][0] != "dict" {
        return false;
    }
    let Some(flags) = v[1][1][1].as_array_mut() else {
        return false;
    };
    if !flags.iter().all(|p| {
        p[0].as_u64()
            .is_some_and(|i| files.get(i as usize).is_some_and(V::is_string))
    }) {
        return false;
    }
    flags.sort_by_cached_key(|p| natural(text(&files[p[0].as_u64().unwrap() as usize])));
    if desc {
        flags.reverse()
    }
    true
}
pub async fn sort(
    c: &mut SqliteConnection,
    h: &Manifest,
    mode: &str,
    desc: bool,
    pins: &[String],
) -> Result<()> {
    ensure!(
        matches!(
            mode,
            "dur" | "duration" | "name" | "series" | "natural" | "size" | "pri"
        ),
        "unknown ordering"
    );
    sqlx::raw_sql("DROP TABLE IF EXISTS temp.sorting; CREATE TEMP TABLE sorting(key TEXT PRIMARY KEY,pos INTEGER,priority INTEGER,missing INTEGER,metric REAL,title TEXT)").execute(&mut *c).await?;
    let mut pos = -1;
    loop {
        let rows=sqlx::query("SELECT q.key,q.pos,q.value,m.value,b.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.store='queue_meta' AND m.key=q.key LEFT JOIN records b ON b.epoch=q.epoch AND b.store='batches' AND b.key=q.key WHERE q.epoch=? AND q.store='queue' AND q.pos>? ORDER BY q.pos LIMIT 64").bind(&h.epoch).bind(pos).fetch_all(&mut *c).await?;
        if rows.is_empty() {
            break;
        }
        for row in rows {
            pos = row.get(1);
            let key: String = row.get(0);
            if pins.contains(&key) {
                continue;
            }
            let item = plain(&serde_json::from_str(row.get(2))?);
            let m = plain(&serde_json::from_str(
                row.get::<Option<&str>, _>(3).unwrap_or("null"),
            )?);
            let name = text(&item[0]);
            let title = match mode {
                "pri" => String::new(),
                "natural" | "series" => natural(name),
                _ => name.case_fold().collect(),
            };
            let metric = match mode {
                "dur" | "duration" => number(&m["media_seconds"]),
                "size" => number(&m["size_bytes"]),
                _ => 0.,
            };
            sqlx::query("INSERT INTO sorting VALUES(?,?,?,?,?,?)")
                .bind(&key)
                .bind(pos)
                .bind(int(&m["priority"], 1))
                .bind(metric == 0.)
                .bind(if desc { -metric } else { metric })
                .bind(title)
                .execute(&mut *c)
                .await?;
            if mode == "natural"
                && let Some(batch) = row.get::<Option<&str>, _>(4)
            {
                let mut data = serde_json::from_str(batch)?;
                if sort_batch(&mut data, desc) {
                    sqlx::query(
                        "UPDATE records SET value=? WHERE epoch=? AND store='batches' AND key=?",
                    )
                    .bind(data.to_string())
                    .bind(&h.epoch)
                    .bind(key)
                    .execute(&mut *c)
                    .await?;
                }
            }
        }
    }
    sqlx::query("UPDATE records SET pos=-1-pos WHERE epoch=? AND store='queue' AND key IN (SELECT key FROM sorting)").bind(&h.epoch).execute(&mut *c).await?;
    let reverse = desc && matches!(mode, "natural" | "series" | "name");
    sqlx::query("WITH ranked AS MATERIALIZED (SELECT key,row_number() OVER(ORDER BY priority DESC,missing,metric,CASE WHEN ? THEN title END DESC,title,pos) i FROM sorting), slots AS MATERIALIZED (SELECT pos,row_number() OVER(ORDER BY pos) i FROM sorting) UPDATE records AS r SET pos=slots.pos FROM ranked JOIN slots USING(i) WHERE r.epoch=? AND r.store='queue' AND r.key=ranked.key").bind(reverse).bind(&h.epoch).execute(&mut *c).await?;
    sqlx::query("DROP TABLE temp.sorting").execute(c).await?;
    Ok(())
}
