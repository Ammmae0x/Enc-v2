//! Local operations catalog for the isolated dashboard.
use crate::projection::{Queue, digest};
use axum::http::StatusCode as S;
use serde_json::{Value as V, json};
use std::collections::BTreeMap;
#[derive(Default)]
pub struct Catalog {
    collections: BTreeMap<String, BTreeMap<String, V>>,
    pub(crate) settings: BTreeMap<String, V>,
    active: String,
}
fn name(d: &V) -> Result<String, S> {
    d["name"]
        .as_str()
        .or_else(|| d["title"].as_str())
        .or_else(|| d["id"].as_str())
        .filter(|s| !s.trim().is_empty() && s.len() < 129 && !s.contains(['\r', '\n']))
        .map(str::to_owned)
        .ok_or(S::BAD_REQUEST)
}
pub(crate) static DEFAULTS: std::sync::LazyLock<V> = std::sync::LazyLock::new(|| {
    serde_json::from_str(include_str!("../../milestone3/settings.json")).unwrap()
});
impl Catalog {
    pub(crate) fn has_preset(&self, name: &str) -> bool {
        self.collections
            .get("presets")
            .is_some_and(|presets| presets.keys().any(|key| key.eq_ignore_ascii_case(name)))
    }
    pub(crate) fn storyboard_enabled(&self) -> bool {
        self.settings
            .get("storyboard_enabled")
            .or_else(|| DEFAULTS["values"].get("storyboard_enabled"))
            .is_some_and(|value| *value == true)
    }
    pub(crate) fn wrapped_enabled(&self) -> bool {
        self.settings
            .get("wrapped_report_enabled")
            .or_else(|| DEFAULTS["values"].get("wrapped_report_enabled"))
            .is_some_and(|value| *value == true)
    }
    pub(crate) fn adaptive_mode(&self) -> String {
        self.settings
            .get("adaptive_per_title_mode")
            .or_else(|| DEFAULTS["values"].get("adaptive_per_title_mode"))
            .and_then(V::as_str)
            .unwrap_or("off")
            .to_owned()
    }
    pub(crate) fn workflow_defaults(&self) -> Vec<V> {
        self.collections
            .get("workflows")
            .into_iter()
            .flat_map(|rows| rows.values().cloned())
            .collect()
    }
    pub fn dedup_scope(&self) -> &str {
        self.settings
            .get("queue_dedup_scope")
            .and_then(V::as_str)
            .unwrap_or("both")
    }
    pub(crate) fn settings(&self) -> V {
        let mut state = DEFAULTS.clone();
        for (key, val) in &self.settings {
            state["values"][key] = val.clone()
        }
        state
    }
    pub(crate) fn update(&mut self, data: &V) -> Result<V, S> {
        let updates = data
            .as_object()
            .filter(|m| !m.is_empty())
            .ok_or(S::BAD_REQUEST)?;
        for (k, v) in updates {
            let old = DEFAULTS["values"].get(k).ok_or(S::BAD_REQUEST)?;
            let limit = &DEFAULTS["limits"][k];
            let valid = if let Some(choices) = DEFAULTS["choices"][k].as_array() {
                choices.contains(v)
            } else if !limit.is_null() {
                v.as_f64().is_some_and(|n| {
                    n >= limit["min"].as_f64().unwrap_or(0.)
                        && n <= limit["max"].as_f64().unwrap_or(0.)
                })
            } else {
                old.is_boolean() && v.is_boolean()
                    || old.is_string() && v.as_str().is_some_and(|s| s.len() < 512)
            };
            if !valid {
                return Err(S::BAD_REQUEST);
            }
        }
        self.settings.extend(updates.clone());
        Ok(self.settings())
    }

    pub fn run(&mut self, p: &str, write: bool, d: &V, q: &mut Queue) -> Result<V, S> {
        let tail = p.strip_prefix("/api/").ok_or(S::NOT_FOUND)?;
        let (group, op) = tail.split_once('/').unwrap_or((tail, ""));
        if !write {
            let rows = self
                .collections
                .get(group)
                .map(|r| r.values().collect::<Vec<_>>())
                .unwrap_or_default();
            return Ok(match tail {
                "settings" => self.settings(),
                "adaptive" => crate::adaptive::snapshot(&self.adaptive_mode(), &V::Null),
                "presets" => {
                    json!({"presets":q.presets,"catalog":rows,"active":self.active,"items":[]})
                }
                "history" => json!({"items":rows,"total":rows.len(),"page":1}),
                "history/tags" => json!({"tags":self.collections.get("tags")}),
                "quarantine" | "alerts" | "timelines" | "workflows" | "webhooks" | "autorules"
                | "rss" => json!({"items":rows,"total":rows.len(),(group):rows}),
                "ops/memory" => {
                    let mem = std::fs::read_to_string("/sys/fs/cgroup/memory.current")
                        .ok()
                        .and_then(|s| s.trim().parse::<u64>().ok());
                    json!({"memory_current":mem})
                }
                "analytics" => {
                    json!({"queue_total":q.rows.len(),"pending":q.rows.iter().filter(|r|!r.active).count(),"paused":q.paused})
                }
                _ => return Err(S::NOT_IMPLEMENTED),
            });
        }
        if serde_json::to_vec(d).map_err(|_| S::BAD_REQUEST)?.len() > 16384 {
            return Err(S::PAYLOAD_TOO_LARGE);
        }
        match (group, op) {
            ("settings", "") => return self.update(d),
            ("adaptive", "decide") => {
                return crate::adaptive::decide(d, &V::Null, &V::Null).map_err(|_| S::BAD_REQUEST);
            }
            ("workflows", "dry_run") => {
                let mut default_items = Vec::new();
                if d["items"].is_null() {
                    match d["source"].as_str().unwrap_or("queue") {
                        "queue" => {
                            default_items = q
                                .rows
                                .iter()
                                .map(|row| serde_json::to_value(row).expect("queue row"))
                                .collect()
                        }
                        "history" => {
                            default_items = self
                                .collections
                                .get("history")
                                .into_iter()
                                .flat_map(|rows| rows.values().cloned())
                                .collect()
                        }
                        _ => return Err(S::BAD_REQUEST),
                    }
                }
                return crate::workflow::dry_run(d, &self.workflow_defaults(), &default_items)
                    .map_err(|_| S::BAD_REQUEST);
            }
            ("studio", "plan") => {
                return crate::studio::StudioPlan::build(d)
                    .map(|plan| plan.response())
                    .map_err(|_| S::BAD_REQUEST);
            }
            ("settings", "profile") => {
                let name = d["profile"].as_str().ok_or(S::BAD_REQUEST)?;
                return self.update(&DEFAULTS["profile_details"][name]);
            }
            ("queue", "bulk_remove") => {
                if d["revision"].as_u64() != Some(q.revision) || d["confirm"] != true {
                    return Err(S::CONFLICT);
                }
                let ids = d["ids"]
                    .as_array()
                    .filter(|v| !v.is_empty() && v.len() <= 5000)
                    .ok_or(S::BAD_REQUEST)?;
                let ids = ids
                    .iter()
                    .map(|id| id.as_str().ok_or(S::BAD_REQUEST))
                    .collect::<Result<std::collections::BTreeSet<_>, _>>()?;
                if q.rows
                    .iter()
                    .filter(|r| !r.active && ids.contains(r.id.as_str()))
                    .count()
                    != ids.len()
                {
                    return Err(S::CONFLICT);
                }
                q.rows.retain(|r| !ids.contains(r.id.as_str()));
                for (i, r) in q.rows.iter_mut().enumerate() {
                    r.position = i + 1
                }
                q.invalidate();
                return Ok(json!({"ok":true,"removed":ids.len()}));
            }

            (
                "queue",
                "move" | "promote" | "preset" | "remove" | "configure" | "clear_idle" | "sort",
            ) => {
                if d["revision"].as_u64() != Some(q.revision) {
                    return Err(S::CONFLICT);
                }
                let start = q.rows.iter().rposition(|r| r.active).map_or(0, |i| i + 1);
                if op == "clear_idle" {
                    if d["confirm"] != true {
                        return Err(S::BAD_REQUEST);
                    }
                    let before = q.rows.len();
                    q.rows.retain(|r| r.active);
                    for (i, r) in q.rows.iter_mut().enumerate() {
                        r.position = i + 1
                    }
                    q.invalidate();
                    return Ok(json!({"ok":true,"removed":before-q.rows.len()}));
                }
                if op == "sort" {
                    let by = d["by"]
                        .as_str()
                        .or_else(|| d["mode"].as_str())
                        .unwrap_or("natural");
                    let desc = match d["order"].as_str().unwrap_or("asc") {
                        "asc" => false,
                        "desc" => true,
                        _ => return Err(S::BAD_REQUEST),
                    };
                    if !matches!(
                        by,
                        "size" | "duration" | "dur" | "name" | "natural" | "series"
                    ) {
                        return Err(S::BAD_REQUEST);
                    }
                    q.rows[start..].sort_by(|a, b| {
                        let priority = b
                            .priority
                            .as_i64()
                            .unwrap_or(1)
                            .cmp(&a.priority.as_i64().unwrap_or(1));
                        let cmp = match by {
                            "size" => a.size_bytes.as_u64().cmp(&b.size_bytes.as_u64()),
                            "duration" | "dur" => a
                                .media_seconds
                                .as_f64()
                                .partial_cmp(&b.media_seconds.as_f64())
                                .unwrap_or(std::cmp::Ordering::Equal),
                            _ => a.name.to_lowercase().cmp(&b.name.to_lowercase()),
                        };
                        priority.then(if desc { cmp.reverse() } else { cmp })
                    });
                } else {
                    let id = d["id"]
                        .as_str()
                        .or_else(|| d["job_id"].as_str())
                        .ok_or(S::BAD_REQUEST)?;
                    let i = q
                        .rows
                        .iter()
                        .position(|r| r.id == id && !r.active)
                        .ok_or(S::CONFLICT)?;
                    match op {
                        "remove" => {
                            q.rows.remove(i);
                        }
                        "move" => {
                            let j = match d["direction"].as_str() {
                                Some("up") => i.checked_sub(1),
                                Some("down") => Some(i + 1),
                                _ => return Err(S::BAD_REQUEST),
                            }
                            .filter(|j| *j >= start && *j < q.rows.len())
                            .ok_or(S::CONFLICT)?;
                            q.rows.swap(i, j);
                        }
                        "promote" => {
                            let r = q.rows.remove(i);
                            q.rows.insert(if i < start { start - 1 } else { start }, r)
                        }
                        "preset" => {
                            if !d["preset"].is_null()
                                && !q.presets.iter().any(|s| d["preset"] == *s)
                            {
                                return Err(S::BAD_REQUEST);
                            }
                            q.rows[i].preset = d["preset"].clone()
                        }
                        _ => {
                            let row = &mut q.rows[i];
                            for (field, v) in [
                                ("spoiler", &mut row.spoiler),
                                ("rename", &mut row.rename),
                                ("target_size", &mut row.target_size),
                                ("audio_map", &mut row.audio_map),
                                ("sub_map", &mut row.sub_map),
                                ("subtitle_mode", &mut row.subtitle_mode),
                            ] {
                                if let Some(value) = d.get(field) {
                                    *v = value.clone()
                                }
                            }
                        }
                    }
                }
                for (idx, row) in q.rows.iter_mut().enumerate() {
                    row.position = idx + 1
                }
                q.invalidate();
            }
            ("presets", "activate") => {
                let key = name(d)?;
                if !q.presets.contains(&key) {
                    return Err(S::NOT_FOUND);
                }
                self.active = key;
            }
            ("history", "tags") => {
                let id = d["id"].as_str().ok_or(S::BAD_REQUEST)?;
                let tags = self.collections.entry("tags".into()).or_default();
                if tags.len() >= 256 {
                    return Err(S::CONFLICT);
                }
                tags.insert(digest(id), d["tags"].clone());
            }
            (
                "presets" | "autorules" | "workflows" | "alerts" | "webhooks" | "rss",
                "delete" | "toggle" | "add" | "save",
            ) => {
                let key = name(d)?;
                let entries = self.collections.entry(group.into()).or_default();
                match op {
                    "delete" => {
                        if d["confirm"] != true {
                            return Err(S::BAD_REQUEST);
                        }
                        entries.remove(&key).ok_or(S::NOT_FOUND)?;
                        if group == "presets" {
                            q.presets.retain(|v| v != &key);
                            q.invalidate()
                        }
                    }
                    "toggle" => {
                        let r = entries.get_mut(&key).ok_or(S::NOT_FOUND)?;
                        r["paused"] = json!(d["paused"].as_bool().unwrap_or(r["paused"] != true));
                    }
                    _ => {
                        if entries.len() >= 64 {
                            return Err(S::CONFLICT);
                        }
                        if matches!(group, "webhooks" | "rss") {
                            return Err(S::SERVICE_UNAVAILABLE);
                        }
                        if group == "workflows" {
                            crate::workflow::validate(d).map_err(|_| S::BAD_REQUEST)?;
                        }
                        if group == "presets" {
                            if !d["command"].as_str().is_some_and(|s| !s.is_empty()) {
                                return Err(S::BAD_REQUEST);
                            }
                            if !q.presets.contains(&key) {
                                q.presets.push(key.clone());
                                q.invalidate()
                            }
                        }
                        entries.insert(key, d.clone());
                    }
                }
            }
            _ => return Err(S::NOT_IMPLEMENTED),
        }
        Ok(json!({"ok":true,"revision":q.revision}))
    }
}

#[test]
fn frozen_settings_round_trip_and_reject_invalid_patches() {
    let mut catalog = Catalog::default();
    let defaults = &DEFAULTS["values"];
    for (k, v) in defaults.as_object().unwrap() {
        let accepted = catalog.update(&json!({(k):v})).unwrap();
        assert_eq!(accepted["values"][k], *v);
        if let Some(choices) = DEFAULTS["choices"][k].as_array() {
            for choice in choices {
                assert_eq!(
                    catalog.update(&json!({(k):choice})).unwrap()["values"][k],
                    *choice
                )
            }
        }
        if let Some(high) = DEFAULTS["limits"][k]["max"].as_f64() {
            assert!(catalog.update(&json!({(k):high+1.})).is_err())
        }
        let before = catalog.settings();
        assert!(catalog.update(&json!({(k):null})).is_err());
        assert_eq!(catalog.settings(), before);
    }
}
