//! Worker selection, distinct from queue display order. Inputs are ordered V2
//! records. Only the scheduling projection is decoded. Original bytes survive.
use anyhow::{Result, ensure};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value as V;
use sqlx::{QueryBuilder, Row, Sqlite, SqliteConnection};
use std::{collections::BTreeMap, sync::LazyLock};
use unicode_casefold::UnicodeCaseFold;
use url::Url;
#[derive(Default, Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(default)]
pub struct Control {
    pub active: Option<String>,
    pub uploads: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub receipts: Vec<V>,
    pub paused: bool,
    pub pause_until: Option<f64>,
    pub draining: bool,
    pub pause_after_current: bool,
    pub maintenance: bool,
    pub abtest: bool,
    pub prefetch: bool,
    pub quick_streak: i64,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub transient: BTreeMap<String, V>,
    pub quarantine: BTreeMap<String, Failure>,
    pub cooldowns: BTreeMap<String, f64>,
}
#[derive(Default, Clone, Debug, PartialEq, Deserialize, Serialize)]
pub struct Failure {
    pub count: u32,
    pub held: bool,
    pub record: V,
}
impl Control {
    pub fn busy(&self) -> bool {
        self.active.is_some() || !self.uploads.is_empty() || self.prefetch || self.abtest
    }
    pub fn settle(&mut self) {
        if self.draining && !self.busy() {
            self.draining = false;
            self.maintenance = true;
            self.paused = true;
        } else if self.pause_after_current && !self.busy() {
            self.paused = true;
            self.pause_after_current = false
        }
    }
    pub fn owns(&self, k: &str) -> bool {
        self.active.as_deref() == Some(k) || self.uploads.iter().any(|v| v == k)
    }
}
#[derive(Clone, Debug, PartialEq, Default, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    #[default]
    Fifo,
    Sjf,
    SmartHybrid,
}
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(default)]
pub struct Options {
    pub mode: Mode,
    pub qbit: bool,
    pub aria: bool,
    pub grouping: bool,
    pub quick: bool,
    pub night: Option<bool>,
    pub split: bool,
    pub cap_mb: i64,
    pub heavy_mb: i64,
    pub fairness: i64,
}
impl Default for Options {
    fn default() -> Self {
        Self {
            mode: Mode::Fifo,
            qbit: false,
            aria: false,
            grouping: false,
            quick: false,
            night: None,
            split: false,
            cap_mb: 150,
            heavy_mb: 1024,
            fairness: 3,
        }
    }
}
pub fn plain(x: &V) -> V {
    match x[0].as_str() {
        Some("dict") => V::Object(
            x[1].as_array()
                .into_iter()
                .flatten()
                .filter_map(|p| Some((p[0].as_str()?.to_owned(), plain(&p[1]))))
                .collect(),
        ),
        Some("list" | "tuple" | "set" | "frozenset") => {
            V::Array(x[1].as_array().into_iter().flatten().map(plain).collect())
        }
        Some("Qbit_c" | "SimpleNamespace") => plain(&x[1]),
        _ => x.clone(),
    }
}
pub fn number(v: &V) -> f64 {
    v.as_f64()
        .or_else(|| v.as_str()?.trim().parse().ok())
        .filter(|f| f.is_finite() && *f > 0.)
        .unwrap_or(0.)
}
pub fn int(v: &V, default: i64) -> i64 {
    v.as_i64()
        .or_else(|| v.as_str()?.trim().parse().ok())
        .or_else(|| v.as_f64().filter(|f| f.is_finite()).map(|n| n as i64))
        .unwrap_or(default)
}
pub fn truth(v: &V) -> bool {
    match v {
        V::Null => false,
        V::Bool(b) => *b,
        V::String(s) => !s.is_empty(),
        V::Number(n) => n.as_f64() != Some(0.),
        V::Array(a) => !a.is_empty(),
        V::Object(m) => !m.is_empty(),
    }
}
pub fn text(v: &V) -> &str {
    v.as_str().unwrap_or("")
}
pub fn cost(meta: &V, speed: &V) -> f64 {
    let dur = number(&meta["media_seconds"]);
    let size = number(&meta["size_bytes"]);
    if dur == 0. && size == 0. {
        return f64::INFINITY;
    }
    let bucket = match int(&meta["height"], 0) {
        ..=0 => "any",
        1..=540 => "480p",
        541..=820 => "720p",
        821..=1200 => "1080p",
        _ => "4k",
    };
    let raw = text(if truth(&meta["vcodec"]) {
        &meta["vcodec"]
    } else {
        &meta["codec"]
    })
    .trim()
    .to_lowercase();
    let codec = match raw.as_str() {
        "libx265" | "h265" => "hevc",
        "libx264" | "avc" => "h264",
        "libsvtav1" | "libaom-av1" => "av1",
        other => other,
    };
    let preset = text(&meta["preset"]).trim().to_lowercase();
    for (label, by_size) in [
        (preset.as_str(), false),
        (codec, false),
        (&raw, false),
        (&format!("mbs/{codec}"), true),
    ] {
        if label.is_empty() || (by_size && codec.is_empty()) {
            continue;
        }
        for band in [bucket, "any"] {
            let rate = number(&speed[format!("{label}:{band}")]);
            if rate > 0. {
                let predicted = if by_size {
                    size / 1048576. / rate
                } else {
                    dur * rate
                };
                if predicted.is_finite() && predicted > 0. {
                    return predicted;
                }
            }
        }
    }
    if dur > 0. {
        dur
    } else if size > 0. {
        size / 1e6
    } else {
        f64::INFINITY
    }
}
pub fn clean(name: &str) -> String {
    let name = name.rsplit('/').next().unwrap_or(name);
    let title=match name.rsplit_once('.') {
 Some((stem,ext)) if !stem.is_empty() && "mkv mp4 m4v webm mov avi ts m2ts mts flv f4v wmv asf mpg mpeg m2v 3gp 3g2 ogm ogv vob mxf rm rmvb divx".split_whitespace().any(|x|ext.eq_ignore_ascii_case(x))=>stem,
 _=>name};
    words(title)
}
fn words(s: &str) -> String {
    s.case_fold()
        .collect::<String>()
        .split(|c: char| !c.is_alphanumeric())
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}
pub fn series(name: &str) -> Option<(String, i64, f64)> {
    static RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?i)^(.+?)(?:[\s._-]+(?:s(\d+)[ ._-]*e|part|pt|ep|episode|vol(?:ume)?|cd|disc)[ ._-]*|#|\[|\s+-\s+)(\d{1,4}(?:[.٫]\d+)?)(?:[^\pL\pN]|$)").unwrap()
    });
    let m = RE.captures(name)?;
    let title = words(&m[1]);
    let ep = m[3].replace('٫', ".").parse::<f64>().ok()?;
    if title.is_empty()
        || [480., 720., 1080., 1440., 2160., 4320.].contains(&ep)
        || (2020.0..2030.0).contains(&ep)
    {
        return None;
    }
    Some((
        title,
        m.get(2).and_then(|s| s.as_str().parse().ok()).unwrap_or(0),
        ep,
    ))
}
pub fn host(url: &str) -> String {
    if url.len() > 16384 {
        return String::new();
    }
    Url::parse(url)
        .ok()
        .filter(|u| matches!(u.scheme(), "http" | "https"))
        .and_then(|u| {
            u.host_str().map(|s| {
                s.trim_end_matches('.')
                    .trim_start_matches("www.")
                    .to_owned()
            })
        })
        .unwrap_or_default()
}
fn deadline(v: &V) -> f64 {
    if v.is_number() { number(v) } else { 0. }
}
struct Job {
    key: String,
    pos: i64,
    priority: i64,
    host: String,
    ready: f64,
    backend: i64,
    cost: f64,
    stamp: f64,
    front: bool,
    size: f64,
    group: Option<(String, i64, f64)>,
    cont: bool,
    streak: i64,
    scopes: String,
}
fn job(key: String, pos: i64, item: &V, m: &V, speed: &V) -> Result<Job> {
    let uri = text(&item[2][4][1]).trim();
    let mode = text(&item[2][2][0]).to_lowercase();
    let http =
        uri.to_lowercase().starts_with("https://") || uri.to_lowercase().starts_with("http://");
    let backend = if truth(&m["host_paused"]) {
        0
    } else if uri.is_empty() {
        1
    } else {
        match mode.as_str() {
            "qbit" => 2,
            "aria2" if !http => 4,
            "aria2" | "http" | "yt-dlp" if http => 1,
            _ => 0,
        }
    };
    let url = if truth(&m["yt_url"]) {
        text(&m["yt_url"])
    } else {
        uri
    };
    let id: V = serde_json::from_str(&key)?;
    let mut scopes = vec![format!(
        "source_chat:{}",
        id[1][0]
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| id[1][0].to_string())
    )];
    if !m["dc_id"].is_null() {
        scopes.push(format!("dc:{}", m["dc_id"].to_string().trim_matches('"')))
    }
    if let Some(targets) = m["upload_targets"].as_array() {
        ensure!(targets.len() <= 16, "target limit");
        for target in targets {
            scopes.push(format!("dest:{}", text(target)))
        }
    }
    if let Some(scope) = m["retry"]["scope"].as_str().filter(|s| *s != "job") {
        scopes.push(scope.to_owned())
    }
    Ok(Job {
        key,
        pos,
        priority: int(&m["priority"], 1),
        host: host(url),
        ready: deadline(&m["retry"]["eligible_at"]),
        backend,
        cost: cost(m, speed),
        stamp: number(&m["enqueued_at"]),
        front: truth(&m["queue_front"]),
        size: number(&m["size_bytes"]),
        group: series(text(&item[0])),
        cont: truth(&m["continue_series"]),
        streak: number(&m["quick_streak"]) as i64,
        scopes: serde_json::to_string(&scopes)?,
    })
}
pub async fn index(c: &mut SqliteConnection, epoch: &str) -> Result<()> {
    let hist: Option<String> =
        sqlx::query_scalar("SELECT value FROM records WHERE epoch=? AND store='history'")
            .bind(epoch)
            .fetch_optional(&mut *c)
            .await?;
    let speed = if let Some(v) = hist {
        plain(&serde_json::from_str(&v)?)["speed_ewma"].take()
    } else {
        V::Null
    };
    let mut pos = -1;
    loop {
        let rows=sqlx::query("SELECT q.key,q.pos,q.value,m.value FROM records q LEFT JOIN records m ON m.epoch=q.epoch AND m.store='queue_meta' AND m.key=q.key WHERE q.epoch=? AND q.store='queue' AND q.pos>? ORDER BY q.pos LIMIT 128").bind(epoch).bind(pos).fetch_all(&mut *c).await?;
        if rows.is_empty() {
            break;
        }
        let mut batch = Vec::with_capacity(128);
        for r in rows {
            pos = r.get(1);
            let item = plain(&serde_json::from_str(r.get(2))?);
            let m = plain(&serde_json::from_str(
                r.get::<Option<&str>, _>(3).unwrap_or("null"),
            )?);
            let retry = &m["retry"];
            if let Some(scope) = retry["scope"].as_str().filter(|s| *s != "job") {
                let until = deadline(retry.get("scope_until").unwrap_or(&retry["eligible_at"]));
                sqlx::query("INSERT INTO cooldown VALUES(?,?,?) ON CONFLICT(epoch,scope) DO UPDATE SET until=max(until,excluded.until)").bind(epoch).bind(scope).bind(until).execute(&mut *c).await?;
            }
            batch.push(job(r.get(0), pos, &item, &m, &speed)?)
        }
        let mut q = QueryBuilder::<Sqlite>::new("INSERT INTO jobs ");
        q.push_values(&batch, |mut b, j| {
            b.push_bind(epoch)
                .push_bind(&j.key)
                .push_bind(j.pos)
                .push_bind(j.priority)
                .push_bind(&j.host)
                .push_bind(j.ready)
                .push_bind(j.backend)
                .push_bind(j.cost)
                .push_bind(j.stamp)
                .push_bind(j.front)
                .push_bind(j.size)
                .push_bind(j.group.as_ref().map(|v| &v.0))
                .push_bind(j.group.as_ref().map(|v| v.1))
                .push_bind(j.group.as_ref().map(|v| v.2))
                .push_bind(j.cont)
                .push_bind(j.streak)
                .push_bind(&j.scopes);
        });
        q.build().persistent(false).execute(&mut *c).await?;
    }
    Ok(())
}
pub struct Pick {
    pub key: String,
    pub streak: i64,
    pub mark: Option<String>,
    pub series: Option<String>,
    pub next: Option<String>,
}
/// SQL ranks on the stable original ordinal. Pure FIFO in V2's worker
/// short-circuits before queue_intel.choose and therefore ignores priority.
pub async fn choose(
    c: &mut SqliteConnection,
    epoch: &str,
    ctrl: &Control,
    opt: &Options,
    now: f64,
) -> Result<Option<Pick>> {
    if ctrl.draining
        || ctrl.paused
        || ctrl.pause_until.is_some_and(|deadline| deadline > now)
        || ctrl.maintenance
        || ctrl.abtest
        || ctrl.pause_after_current
        || ctrl.active.is_some()
    {
        return Ok(None);
    }
    let mask = 1 + 2 * i32::from(opt.qbit) + 4 * i32::from(opt.aria);
    let excluded: Vec<_> = ctrl
        .uploads
        .iter()
        .chain(
            ctrl.quarantine
                .iter()
                .filter_map(|(k, v)| v.held.then_some(k)),
        )
        .collect();
    let mut filter = String::from(
        "epoch=?1 AND backend & ?2 AND ready<=?3 AND key NOT IN (SELECT value FROM json_each(?4))",
    );
    let scoped: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM cooldown WHERE epoch=? AND until>?)")
            .bind(epoch)
            .bind(now)
            .fetch_one(&mut *c)
            .await?;
    if scoped || !ctrl.cooldowns.is_empty() {
        filter.push_str(" AND NOT EXISTS(SELECT 1 FROM json_each(scopes) s JOIN (SELECT scope,until FROM cooldown WHERE epoch=?1 UNION ALL SELECT key,value FROM json_each(?5)) d ON d.scope=s.value WHERE d.until>?3)")
    }
    // A scored claim only needs the highest *eligible* tier. Keep the
    // ranking pass on the covering index, even for a disk-sized queue.
    if !opt.grouping && opt.mode != Mode::Fifo {
        let rank = if opt.mode == Mode::Sjf {
            format!("SELECT key FROM jobs INDEXED BY by_shortest WHERE {filter}
                     ORDER BY priority DESC,front DESC,CASE WHEN front THEN 0 ELSE cost END,pos LIMIT 1")
        } else {
            format!("WITH lane AS (SELECT priority FROM jobs INDEXED BY by_age WHERE {filter}
                     ORDER BY priority DESC LIMIT 1),
                     candidates AS (SELECT key,pos,cost,front,
                       CASE WHEN stamp>0 THEN max(0,?3-stamp) ELSE 0 END age
                       FROM jobs INDEXED BY by_age WHERE priority=(SELECT priority FROM lane) AND {filter})
                     SELECT key FROM candidates ORDER BY
                       CASE WHEN age>=21600 THEN 0 WHEN front THEN 1 ELSE 2 END,
                       CASE WHEN age>=21600 THEN -age WHEN front THEN 0 ELSE cost/(1+age/1800.0) END,
                       pos LIMIT 1")
        };
        let mut q = sqlx::query_scalar(&rank)
            .bind(epoch)
            .bind(mask)
            .bind(now)
            .bind(serde_json::to_string(&excluded)?);
        if scoped || !ctrl.cooldowns.is_empty() {
            q = q.bind(serde_json::to_string(&ctrl.cooldowns)?)
        }
        return Ok(q.fetch_optional(c).await?.map(|key| Pick {
            key,
            streak: 0,
            mark: None,
            series: None,
            next: None,
        }));
    }
    let mut sql = format!(
        "WITH eligible AS (SELECT *,CASE WHEN stamp>0 THEN max(0,?3-stamp) ELSE 0 END age FROM jobs WHERE {filter})"
    );
    let simple = opt.mode == Mode::Fifo && !opt.grouping && !opt.quick && !opt.split;
    let source = if opt.grouping {
        sql.push_str(", grouped AS (SELECT *,row_number() OVER w rn,lead(key) OVER w following,min(pos) OVER (PARTITION BY priority,series,CASE WHEN series IS NULL THEN key END) original FROM eligible WINDOW w AS (PARTITION BY priority,series,CASE WHEN series IS NULL THEN key END ORDER BY season,episode,pos))");
        "SELECT key,size,streak,series,following FROM grouped WHERE rn=1"
    } else {
        "SELECT key,size,streak,NULL,NULL FROM eligible"
    };
    sql.push(' ');
    sql.push_str(source);
    if simple {
        sql.push_str(" ORDER BY pos LIMIT 1")
    } else {
        if opt.mode == Mode::Fifo {
            sql.push_str(if opt.grouping { " AND " } else { " WHERE " });
            sql.push_str("priority=(SELECT max(priority) FROM eligible)");
        }
        sql.push_str(" ORDER BY priority DESC,");
        if opt.mode == Mode::SmartHybrid {
            sql.push_str("CASE WHEN age>=21600 THEN 0 WHEN front THEN 1 ELSE 2 END,CASE WHEN age>=21600 THEN -age WHEN front THEN 0 ELSE cost/(1+age/1800.0) END,")
        }
        if opt.mode == Mode::Sjf {
            sql.push_str("front DESC,CASE WHEN front THEN 0 ELSE cost END,")
        }
        sql.push_str(if opt.grouping {
            "cont DESC,original"
        } else {
            "pos"
        });
        if opt.mode != Mode::Fifo || !(opt.quick || opt.split) {
            sql.push_str(" LIMIT 1")
        }
    }
    let mut q = sqlx::query(&sql)
        .bind(epoch)
        .bind(mask)
        .bind(now)
        .bind(serde_json::to_string(&excluded)?);
    if scoped || !ctrl.cooldowns.is_empty() {
        q = q.bind(serde_json::to_string(&ctrl.cooldowns)?)
    }
    use futures_util::TryStreamExt;
    let mut rows = q.fetch(&mut *c);
    let mut best = None;
    let mut large = None;
    let mut score = 3;
    let mut streak = ctrl.quick_streak;
    while let Some(r) = rows.try_next().await? {
        let size = r.get::<f64, _>(1);
        let size = if size > 0. { size } else { f64::INFINITY };
        let small = opt.quick && size <= opt.cap_mb as f64 * 1048576.;
        if ctrl.quick_streak == 0 {
            streak = streak.max(r.get(2))
        }
        let candidate = Pick {
            key: r.get(0),
            streak: i64::from(small),
            mark: None,
            series: r.get(3),
            next: r.get(4),
        };
        if !small && large.is_none() {
            large = Some(Pick {
                key: candidate.key.clone(),
                streak: 0,
                mark: None,
                series: candidate.series.clone(),
                next: candidate.next.clone(),
            })
        }
        let mismatch = opt.split
            && opt
                .night
                .is_some_and(|night| night != (size >= opt.heavy_mb as f64 * 1048576.));
        let rank = 2 * i32::from(mismatch) + i32::from(!small);
        if rank < score || best.is_none() {
            best = Some(candidate);
            score = rank
        }
    }
    if opt.mode == Mode::Fifo && opt.quick {
        if streak >= opt.fairness && large.is_some() {
            return Ok(large);
        }
        if let Some(b) = &mut best
            && b.streak > 0
        {
            b.streak = streak.saturating_add(1).min(opt.fairness);
            b.mark = large.map(|v| v.key)
        }
    }
    Ok(best)
}

#[test]
fn no_timing_inputs() {
    assert!(cost(&serde_json::json!({"height":720}), &V::Null).is_infinite());
}
