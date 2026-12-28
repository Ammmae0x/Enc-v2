//! Bounded shadow selections. Revision is the snapshot generation. Apply
//! reviewed IDs only at that generation, rechecking slot ownership in stage().
use super::scheduler::*;
use crate::storage::Manifest;
use anyhow::{Result, bail, ensure};
use futures_util::TryStreamExt;
use regex::{Regex, RegexBuilder};
use serde_json::Value as V;
use sqlx::{Row, SqliteConnection};
use std::sync::LazyLock;
use unicode_casefold::UnicodeCaseFold;

enum Clause {
    Text(String),
    Pattern(Regex),
    Host(String),
    Status(String),
    Preset(String),
    Spoiler(bool),
    Priority(i64),
    Range(usize, usize),
    Size(String, i64),
    Target(Option<i64>),
}
fn threshold(v: &str, target: bool) -> Result<i64> {
    static SIZE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^(\d+(?:\.\d+)?)\s*(b|[kmgt](?:i?b)?)?$").unwrap());
    if target && (matches!(v, "tg2g" | "tg" | "telegram" | "2g_tg") || v.ends_with(" (tg2g)")) {
        return Ok(1920 << 20);
    }
    let m = SIZE
        .captures(v)
        .ok_or_else(|| anyhow::anyhow!("invalid size"))?;
    let unit = m
        .get(2)
        .map(|s| s.as_str())
        .unwrap_or(if target { "m" } else { "b" });
    let scale = match unit.as_bytes()[0] {
        b'b' if !target => 0,
        b'k' => 10,
        b'm' => 20,
        b'g' => 30,
        b't' if !target => 40,
        _ => bail!("bad unit"),
    };
    let size = (m[1].parse::<f64>()? * (1u64 << scale) as f64).round_ties_even();
    ensure!(
        size < i64::MAX as f64 && (!target || size >= 5242880.),
        "invalid size"
    );
    Ok(size as i64)
}
impl Clause {
    fn parse(token: &str) -> Result<Self> {
        let low = token.to_lowercase();
        let (name, value) = low.split_once(':').unwrap_or(("", ""));
        let v = value.trim();
        Ok(match name {
            "host" | "domain" => {
                ensure!(!v.is_empty(), "missing host");
                Self::Host(v.strip_prefix("www.").unwrap_or(v).into())
            }
            "status" => {
                ensure!(
                    matches!(v, "queued" | "pending" | "paused" | "active"),
                    "bad status"
                );
                Self::Status(if v == "pending" { "queued" } else { v }.into())
            }
            "preset" | "pre" => Self::Preset(v.into()),
            "target" => Self::Target(match v {
                "off" | "none" | "-" => None,
                "any" | "*" => Some(0),
                _ => Some(threshold(v, true)?),
            }),
            "re" => {
                ensure!(
                    !v.is_empty() && token[3..].chars().count() <= 256,
                    "invalid regex"
                );
                Self::Pattern(
                    RegexBuilder::new(&token[3..])
                        .case_insensitive(true)
                        .size_limit(262144)
                        .dfa_size_limit(262144)
                        .build()?,
                )
            }
            "spoiler" => Self::Spoiler(match v {
                "on" | "true" | "yes" | "1" => true,
                "off" | "false" | "no" | "0" => false,
                _ => bail!("bad spoiler"),
            }),
            "priority" | "pri" => Self::Priority(match v {
                "high" | "hi" | "h" | "2" => 2,
                "normal" | "norm" | "med" | "n" | "1" => 1,
                "low" | "lo" | "l" | "0" => 0,
                _ => bail!("bad priority"),
            }),
            "range" => {
                let (a, b) = v
                    .split_once('-')
                    .ok_or_else(|| anyhow::anyhow!("bad range"))?;
                let (a, b) = (a.trim().parse::<usize>()?, b.trim().parse::<usize>()?);
                Self::Range(a.min(b), a.max(b))
            }
            _ => {
                if let Some(rest) = low.strip_prefix("size") {
                    for op in [">=", "<=", ">", "<", "="] {
                        if let Some(size) = rest.trim().strip_prefix(op) {
                            return Ok(Self::Size(op.into(), threshold(size.trim(), false)?));
                        }
                    }
                }
                Self::Text(token.case_fold().collect())
            }
        })
    }
    fn matches(&self, i: usize, name: &str, meta: &V, host: &str, status: &str) -> bool {
        match self {
            Self::Text(t) => name.case_fold().collect::<String>().contains(t),
            Self::Pattern(re) => re.is_match(name),
            Self::Host(h) => host == h,
            Self::Status(s) => status == s,
            Self::Range(a, b) => (*a..=*b).contains(&i),
            Self::Spoiler(b) => truth(&meta["spoiler"]) == *b,
            Self::Priority(p) => int(&meta["priority"], 1) == *p,
            Self::Preset(p) => {
                let cur = text(&meta["preset"]).trim().to_lowercase();
                match p.as_str() {
                    "none" | "default" | "-" => cur.is_empty(),
                    "any" | "*" => !cur.is_empty(),
                    _ => &cur == p,
                }
            }
            Self::Target(t) => {
                let s = int(&meta["target_size_bytes"], 0);
                let l = text(&meta["target_size_label"]).trim().to_lowercase();
                match t {
                    None => s <= 0 && l.is_empty(),
                    Some(0) => s > 0 || !l.is_empty(),
                    Some(x) => {
                        if s > 0 {
                            s == *x
                        } else {
                            threshold(&l, true).ok() == Some(*x)
                        }
                    }
                }
            }
            Self::Size(op, n) => {
                let s = int(&meta["size_bytes"], 0);
                s > 0
                    && match op.as_str() {
                        ">" => s > *n,
                        "<" => s < *n,
                        ">=" => s >= *n,
                        "<=" => s <= *n,
                        _ => s == *n,
                    }
            }
        }
    }
}
pub async fn select(
    c: &mut SqliteConnection,
    h: &Manifest,
    expr: &str,
    include_active: bool,
) -> Result<Vec<String>> {
    ensure!(expr.len() <= 4096, "filter limit");
    let tokens =
        shlex::split(expr).unwrap_or_else(|| expr.split_whitespace().map(str::to_owned).collect());
    ensure!((1..=32).contains(&tokens.len()), "clause limit");
    let clauses = tokens
        .iter()
        .map(|t| Clause::parse(t))
        .collect::<Result<Vec<_>>>()?;
    let mut rows=sqlx::query("SELECT j.key,j.host,q.value,m.value FROM jobs j JOIN records q ON q.epoch=j.epoch AND q.store='queue' AND q.key=j.key LEFT JOIN records m ON m.epoch=j.epoch AND m.store='queue_meta' AND m.key=j.key WHERE j.epoch=? ORDER BY j.pos").bind(&h.epoch).fetch(c);
    let mut ids = Vec::new();
    let mut idx = 0;
    while let Some(row) = rows.try_next().await? {
        let i = idx;
        idx += 1;
        let key: &str = row.get(0);
        let owned = h.control.owns(key);
        if !include_active && (i == 0 || owned) {
            continue;
        }
        let entry = plain(&serde_json::from_str(row.get(2))?);
        let m = plain(&serde_json::from_str(
            row.get::<Option<&str>, _>(3).unwrap_or("null"),
        )?);
        let status = if owned {
            "active"
        } else if truth(&m["host_paused"]) {
            "paused"
        } else {
            "queued"
        };
        if clauses
            .iter()
            .all(|cl| cl.matches(i, text(&entry[0]), &m, row.get(1), status))
        {
            ensure!(ids.len() < 5000, "narrow filter");
            ids.push(key.to_owned());
        }
    }
    Ok(ids)
}
