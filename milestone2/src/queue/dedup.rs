use super::scheduler::*;
use crate::storage::{Manifest, hex};
use anyhow::{Result, ensure};
use regex::Regex;
use serde_json::Value as V;
use sqlx::{Row, SqliteConnection};
use std::{collections::BTreeSet, sync::LazyLock};
use url::{Url, form_urlencoded};

static REG: LazyLock<V> =
    LazyLock::new(|| serde_json::from_str(include_str!("aliases.json")).unwrap());
fn canonical_host(raw: &str) -> &str {
    let raw = raw
        .strip_prefix("www.")
        .or_else(|| raw.strip_prefix("m."))
        .or_else(|| raw.strip_prefix("mobile."))
        .unwrap_or(raw);
    let mut h = raw;
    loop {
        for k in ["social", "mirror"] {
            if let Some(v) = REG[k][h].as_str() {
                return v;
            }
        }
        if h != raw && REG["base"][h] == true {
            return h;
        }
        if let Some((_, suffix)) = h.split_once('.') {
            h = suffix
        } else {
            break;
        }
    }
    let mut h = raw;
    for _ in 0..2 {
        if let Some((p, r)) = h.split_once('.')
            && r.contains('.')
            && "www m mobile ar de fr es it pt jp rt cn pl nl cz ru tr en uk br mx"
                .split_whitespace()
                .any(|s| s == p)
        {
            h = r
        } else {
            break;
        }
    }
    if REG["domains"][h] == true { h } else { raw }
}
pub fn url_key(raw: &str) -> Option<String> {
    let url = Url::parse(raw.trim()).ok()?;
    let raw_host = url.host_str()?.trim_end_matches('.');
    let host = canonical_host(raw_host);
    let path = url.path().trim_end_matches('/');
    let mut params: Vec<_> = url
        .query_pairs()
        .filter(|(k, v)| {
            !v.is_empty()
                && !k.to_lowercase().starts_with("utm_")
                && !REG["tracking"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|x| x == &k.to_lowercase())
        })
        .collect();
    params.sort();
    let query = form_urlencoded::Serializer::new(String::new())
        .extend_pairs(&params)
        .finish();
    let mut canonical = format!("{host}{}", if path.is_empty() { "/" } else { path });
    if !query.is_empty() {
        canonical.push('?');
        canonical.push_str(&query)
    }
    static RULES: LazyLock<Vec<(&str, Regex, &str)>> = LazyLock::new(|| {
        [
            (
                "youtube.com",
                r"(?i)^/embed/([A-Za-z0-9_-]{6,20})$",
                "youtube.com/watch?v=",
            ),
            (
                "youtu.be",
                r"^/([A-Za-z0-9_-]{6,20})$",
                "youtube.com/watch?v=",
            ),
            ("vimeo.com", r"^/video/([0-9]+)$", "vimeo.com/"),
            ("dai.ly", r"^/([a-zA-Z0-9]+)$", "dailymotion.com/video/"),
            ("b23.tv", r"(?i)^/(BV[a-z0-9]+)$", "bilibili.com/video/"),
            (
                "nico.ms",
                r"(?i)^/((?:sm|nm|so)\d+)$",
                "nicovideo.jp/watch/",
            ),
            (
                "pmvhaven.com",
                r"(?i)^/(?:video/(?:[^/?#]*_)?|videos/)([0-9a-f]{24})$",
                "pmvhaven.com/videos/",
            ),
        ]
        .into_iter()
        .map(|(h, r, s)| (h, Regex::new(r).unwrap(), s))
        .collect()
    });
    for (h, re, p) in RULES.iter() {
        if (*h == host || *h == raw_host.trim_start_matches("www."))
            && let Some(m) = re.captures(path)
        {
            canonical = format!("{p}{}", &m[1]);
            if *h == "pmvhaven.com" {
                canonical = canonical.to_lowercase()
            }
            break;
        }
    }
    if matches!(host, "pornhub.com" | "pornhubpremium.com") {
        let id = if path.eq_ignore_ascii_case("/view_video.php") {
            params
                .iter()
                .find(|(k, _)| k.eq_ignore_ascii_case("viewkey"))
                .map(|(_, v)| v.trim())
        } else {
            path.strip_prefix("/embed/")
                .or_else(|| path.strip_prefix("/shorties/"))
        };
        if let Some(v) = id
            && (4..=40).contains(&v.len())
            && v.bytes().all(|b| b.is_ascii_alphanumeric())
        {
            canonical = format!("{host}/view_video.php?viewkey={v}")
        }
    }
    Some(format!("yturl:{}", &hex(canonical.as_bytes())[..20]))
}
pub fn keys(item: &V, m: &V) -> Vec<String> {
    let mut out = Vec::new();
    let uid = text(&m["file_unique_id"]).trim();
    if !uid.is_empty() {
        out.push(uid.to_owned())
    }
    for v in [&item[2][4][1], &m["yt_url"], &m["source_url"]] {
        if let Some(s) = v.as_str().and_then(url_key) {
            out.push(s)
        }
    }
    if truth(&m["yt_id"]) && truth(&m["yt_extractor"]) {
        static CLEAN: LazyLock<Regex> = LazyLock::new(|| Regex::new("[^a-z0-9:._-]+").unwrap());
        let raw = text(&m["yt_extractor"]).trim().to_lowercase();
        let safe = CLEAN.replace_all(&raw, "_");
        let name = safe.trim_matches('_');
        let aliases = &REG["aliases"];
        let label = aliases[name]
            .as_str()
            .or_else(|| aliases[name.split(':').next().unwrap()].as_str())
            .unwrap_or(name);
        let id = m["yt_id"]
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| m["yt_id"].to_string());
        let id = id.split_whitespace().collect::<Vec<_>>().join("_");
        out.push(format!(
            "ytdlp:{label}:{}",
            id.chars().take(120).collect::<String>()
        ))
    }
    out
}
pub fn duplicate(
    name: &str,
    duration: f64,
    size: f64,
    prior: &V,
    duration_tol: f64,
    size_pct: f64,
) -> bool {
    let d = number(&prior["media_seconds"]);
    let b = number(prior.get("input_bytes").unwrap_or(&prior["size_bytes"]));
    let title = prior["title"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or(text(&prior["name"]));
    duration > 0.
        && size > 0.
        && d > 0.
        && b > 0.
        && (duration - d).abs() <= duration_tol
        && (size - b).abs() <= b * size_pct / 100.
        && !clean(name).is_empty()
        && clean(name) == clean(title)
}
pub async fn duplicates(
    c: &mut SqliteConnection,
    h: &Manifest,
    scope: &str,
) -> Result<Vec<String>> {
    let queue = !matches!(scope, "history" | "history_only");
    let mut seen = BTreeSet::new();
    if !matches!(scope, "queue" | "queue_only")
        && let Some(s) = sqlx::query_scalar::<_, String>(
            "SELECT value FROM records WHERE epoch=? AND store='history'",
        )
        .bind(&h.epoch)
        .fetch_optional(&mut *c)
        .await?
    {
        let hist = plain(&serde_json::from_str(&s)?);
        if let Some(ids) = hist["seen_unique_ids"].as_object() {
            seen.extend(ids.keys().cloned())
        }
        for rec in hist["records"].as_array().into_iter().flatten() {
            seen.extend(keys(&V::Null, rec))
        }
    }
    let pins = super::mutations::pinned(c, h).await?;
    let mut out = vec![];
    let mut rows=sqlx::query("SELECT q.key,q.value,m.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.key=q.key AND m.store='queue_meta' WHERE q.epoch=? AND q.store='queue' ORDER BY q.key IN (SELECT value FROM json_each(?)) DESC,q.pos").bind(&h.epoch).bind(serde_json::to_string(&pins)?).fetch(c);
    use futures_util::TryStreamExt;
    while let Some(row) = rows.try_next().await? {
        let k: String = row.get(0);
        let item = plain(&serde_json::from_str(row.get(1))?);
        let m = plain(&serde_json::from_str(
            row.get::<Option<&str>, _>(2).unwrap_or("null"),
        )?);
        let ids = keys(&item, &m);
        if !pins.contains(&k) && !truth(&m["force_dup"]) && ids.iter().any(|i| seen.contains(i)) {
            out.push(k)
        } else if queue {
            seen.extend(ids)
        }
        ensure!(
            seen.len() <= 150000 && out.len() <= 5000,
            "dedup budget exceeded"
        );
    }
    Ok(out)
}
