use anyhow::{Context, Result, bail, ensure};
use regex::{Regex, RegexBuilder};
use serde_json::{Value, json};
use std::cmp::Ordering;

const TRIGGERS: &[&str] = &["on_enqueue", "on_probe", "on_schedule", "manual"];
const FIELDS: &[&str] = &[
    "size_mb",
    "height",
    "hdr",
    "codec",
    "duration_sec",
    "languages",
    "content_class",
    "nsfw",
    "predicted_savings_pct",
    "window",
    "name_regex",
];
const ACTIONS: &[&str] = &[
    "select_preset",
    "adaptive_per_title",
    "enable_preprocess",
    "set_priority",
    "set_target_size",
    "strip_tracks",
    "watermark",
    "quarantine",
];

enum Condition {
    All(Vec<Condition>),
    Any(Vec<Condition>),
    Not(Box<Condition>),
    Leaf {
        field: String,
        operation: String,
        expected: Value,
        regex: Option<Regex>,
    },
}

struct Rule {
    id: String,
    priority: i64,
    stop: bool,
    active: bool,
    trigger: String,
    condition: Condition,
    actions: Vec<Value>,
}

fn text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        _ => value.to_string(),
    }
}

fn known<'a>(item: &'a Value, fields: &[&str]) -> &'a Value {
    fields
        .iter()
        .filter_map(|field| item.get(field))
        .find(|v| !v.is_null())
        .unwrap_or(&Value::Null)
}

fn number(value: &Value) -> Option<f64> {
    value
        .as_f64()
        .or_else(|| value.as_str()?.trim().parse().ok())
        .filter(|n| n.is_finite())
}

fn boolean(value: &Value) -> bool {
    match value {
        Value::Bool(v) => *v,
        Value::Number(n) => n.as_f64().is_some_and(|n| n != 0.),
        Value::String(s) => matches!(
            s.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        ),
        _ => false,
    }
}

fn bounded(value: &Value, depth: usize) -> bool {
    depth <= 3
        && match value {
            Value::Object(fields) => {
                fields.len() <= 48
                    && fields
                        .iter()
                        .all(|(k, v)| k.len() <= 128 && bounded(v, depth + 1))
            }
            Value::Array(items) => items.len() <= 64 && items.iter().all(|v| bounded(v, depth + 1)),
            Value::String(s) => s.chars().count() <= 1024,
            _ => true,
        }
}

impl Condition {
    fn parse(value: &Value, depth: usize) -> Result<Self> {
        ensure!(depth <= 4 && value.is_object());
        for key in ["all", "any"] {
            if let Some(children) = value.get(key) {
                let children = children
                    .as_array()
                    .filter(|items| (1..=16).contains(&items.len()))
                    .context("condition children")?;
                let parsed = children
                    .iter()
                    .map(|v| Self::parse(v, depth + 1))
                    .collect::<Result<Vec<_>>>()?;
                return Ok(if key == "all" {
                    Self::All(parsed)
                } else {
                    Self::Any(parsed)
                });
            }
        }
        if let Some(child) = value.get("not") {
            return Ok(Self::Not(Box::new(Self::parse(child, depth + 1)?)));
        }
        let field = text(&value["field"]).trim().to_ascii_lowercase();
        ensure!(FIELDS.contains(&field.as_str()));
        let mut operation = value["op"]
            .as_str()
            .unwrap_or("==")
            .trim()
            .to_ascii_lowercase();
        ensure!(matches!(
            operation.as_str(),
            ">=" | "<=" | ">" | "<" | "==" | "!=" | "in" | "contains" | "matches"
        ));
        let expected = &value["value"];
        ensure!(bounded(expected, 1));
        let regex = if operation == "matches" || field == "name_regex" {
            operation = "matches".into();
            let pattern = expected
                .as_str()
                .filter(|s| !s.is_empty() && s.len() <= 256)
                .context("regex pattern")?;
            Some(
                RegexBuilder::new(pattern)
                    .case_insensitive(true)
                    .size_limit(1 << 20)
                    .build()?,
            )
        } else {
            None
        };
        Ok(Self::Leaf {
            field,
            operation,
            expected: expected.clone(),
            regex,
        })
    }

    fn evaluate(&self, item: &Value) -> Result<bool> {
        match self {
            Self::All(children) => {
                for child in children {
                    if !child.evaluate(item)? {
                        return Ok(false);
                    }
                }
                Ok(true)
            }
            Self::Any(children) => {
                for child in children {
                    if child.evaluate(item)? {
                        return Ok(true);
                    }
                }
                Ok(false)
            }
            Self::Not(child) => Ok(!child.evaluate(item)?),
            Self::Leaf {
                field,
                operation,
                expected,
                regex,
            } => {
                let actual = extract(item, field)?;
                let test = match operation.as_str() {
                    "matches" => regex.as_ref().is_some_and(|r| r.is_match(&text(&actual))),
                    "contains" => {
                        let term = text(expected).trim().to_lowercase();
                        if let Some(values) = actual.as_array() {
                            values.contains(&Value::String(term))
                        } else {
                            text(&actual).to_lowercase().contains(&term)
                        }
                    }
                    "in" => {
                        let set = expected
                            .as_array()
                            .map_or_else(|| std::slice::from_ref(expected), Vec::as_slice);
                        set.iter().any(|v| {
                            if actual.is_boolean() {
                                actual == boolean(v)
                            } else if actual.is_string() {
                                actual == text(v).trim().to_lowercase()
                            } else if actual.is_number() {
                                v.is_number() && actual.as_f64() == v.as_f64()
                            } else {
                                &actual == v
                            }
                        })
                    }
                    op => {
                        let order = if let Some(actual) = actual.as_f64() {
                            number(expected).map(|v| actual.total_cmp(&v))
                        } else if let Some(actual) = actual.as_bool() {
                            Some(actual.cmp(&boolean(expected)))
                        } else {
                            Some(
                                text(&actual)
                                    .to_lowercase()
                                    .cmp(&text(expected).to_lowercase()),
                            )
                        };
                        matches!(
                            (op, order),
                            ("==", Some(Ordering::Equal))
                                | ("!=", Some(Ordering::Less | Ordering::Greater))
                                | (">", Some(Ordering::Greater))
                                | ("<", Some(Ordering::Less))
                                | (">=", Some(Ordering::Greater | Ordering::Equal))
                                | ("<=", Some(Ordering::Less | Ordering::Equal))
                        )
                    }
                };
                Ok(test)
            }
        }
    }
}

fn extract(item: &Value, field: &str) -> Result<Value> {
    fn numeric(item: &Value) -> f64 {
        number(item).unwrap_or_default()
    }
    Ok(match field {
        "size_mb" => json!(
            number(&item["size_mb"])
                .unwrap_or_else(|| numeric(known(item, &["size_bytes", "input_bytes"])) / 1048576.)
        ),
        "height" => json!(numeric(&item["height"]).trunc()),
        "hdr" => json!(boolean(known(item, &["hdr", "is_hdr"]))),
        "codec" => json!(
            text(known(item, &["codec", "vcodec"]))
                .trim()
                .to_lowercase()
        ),
        "duration_sec" => json!(numeric(known(item, &["duration_sec", "media_seconds"]))),
        "languages" => {
            let labels: Vec<_> = match &item["languages"] {
                Value::Null => Vec::new(),
                Value::String(s) => s.split(',').collect(),
                Value::Array(values) => values
                    .iter()
                    .map(|v| v.as_str().context("language value"))
                    .collect::<Result<_>>()?,
                _ => bail!("invalid languages"),
            };
            json!(
                labels
                    .into_iter()
                    .map(|s| s.trim().to_lowercase())
                    .filter(|s| !s.is_empty())
                    .collect::<Vec<_>>()
            )
        }
        "content_class" => json!(
            known(item, &["content_class", "category"])
                .as_str()
                .unwrap_or("general")
                .trim()
                .to_lowercase()
        ),
        "nsfw" => json!(if item["nsfw"].is_null() {
            item["category"]
                .as_str()
                .is_some_and(|s| s.eq_ignore_ascii_case("nsfw"))
        } else {
            boolean(&item["nsfw"])
        }),
        "predicted_savings_pct" => json!(numeric(known(
            item,
            &["predicted_savings_pct", "saved_pct"]
        ))),
        "window" => json!(
            item["window"]
                .as_str()
                .unwrap_or("day")
                .trim()
                .to_lowercase()
        ),
        "name_regex" => json!(text(&item["name"])),
        _ => Value::Null,
    })
}

impl Rule {
    fn parse(raw: &Value) -> Result<Self> {
        let id = raw["id"]
            .as_str()
            .map(str::trim)
            .filter(|s| {
                (1..=48).contains(&s.len())
                    && s.bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
            })
            .context("rule id")?;
        let trigger = raw["trigger"]
            .as_str()
            .unwrap_or("on_enqueue")
            .trim()
            .to_ascii_lowercase();
        ensure!(TRIGGERS.contains(&trigger.as_str()));
        let priority = if let Some(value) = raw.get("priority") {
            value.as_f64().context("rule priority")?
        } else {
            100.
        };
        ensure!((-10000.0..=10000.0).contains(&priority));
        if !raw["updated_at"].is_null() {
            ensure!(raw["updated_at"].is_number());
        }
        let actions = raw["actions"]
            .as_array()
            .filter(|a| (1..=8).contains(&a.len()))
            .context("rule actions")?;
        let actions=actions.iter().map(|a| {
            let kind=text(&a["type"]).trim().to_ascii_lowercase();
            ensure!(ACTIONS.contains(&kind.as_str()));
            ensure!(a["params"].is_null()||a["params"].is_object()&&bounded(&a["params"],0));
            Ok(json!({"type":kind,"params":a["params"].as_object().cloned().unwrap_or_default()}))
        }).collect::<Result<Vec<_>>>()?;
        Ok(Self {
            id: id.into(),
            priority: priority as i64,
            stop: boolean(&raw["stop_on_match"]),
            active: raw.get("enabled").is_none_or(boolean),
            trigger,
            condition: Condition::parse(&raw["condition"], 0)?,
            actions,
        })
    }
}

pub fn dry_run(request: &Value, default_rules: &[Value], default_items: &[Value]) -> Result<Value> {
    ensure!(request.is_object());
    let rules = request.get("rules").filter(|r| !r.is_null());
    let rules = rules
        .map(|r| {
            r.as_array()
                .map(Vec::as_slice)
                .context("rules must be an array")
        })
        .transpose()?
        .unwrap_or(default_rules);
    ensure!(rules.len() <= 64);
    let mut rules = rules.iter().map(Rule::parse).collect::<Result<Vec<_>>>()?;
    let trigger = if request["trigger"].is_null() {
        None
    } else {
        Some(
            request["trigger"]
                .as_str()
                .filter(|s| TRIGGERS.contains(s))
                .context("unknown trigger")?,
        )
    };
    rules.retain(|r| r.active && trigger.is_none_or(|s| s == r.trigger));
    rules.sort_by_key(|r| r.priority);
    let supplied = request.get("items").filter(|r| !r.is_null());
    let items = if let Some(supplied) = supplied {
        supplied
            .as_array()
            .filter(|v| v.len() <= 500 && v.iter().all(|v| v.is_object() && bounded(v, 0)))
            .context("invalid candidates")?
    } else {
        default_items
    };
    let mut count = 0;
    let mut matches = Vec::new();
    for item in items {
        let mut matched = Vec::new();
        let mut actions = Vec::new();
        for rule in &rules {
            if rule.condition.evaluate(item).unwrap_or(false) {
                matched.push(&rule.id);
                actions.extend(rule.actions.iter());
                if rule.stop {
                    break;
                }
            }
        }
        if !matched.is_empty() {
            count += 1;
            if matches.len() < 200 {
                matches.push(json!({
                "id":known(item,&["id","history_id"]).as_str().unwrap_or(""),
                "name":item["name"].as_str().unwrap_or("media").chars().take(160).collect::<String>(),
                "matched_workflows":matched,"planned_actions":actions,
            }));
            }
        }
    }
    Ok(json!({"ok":true,"total_items":items.len(),"matched_count":count,"matches":matches}))
}

pub fn validate(value: &Value) -> Result<()> {
    Rule::parse(value).map(drop)
}

#[test]
fn dry_run_uses_priority_and_stop_without_mutations() {
    let action = json!([{"type":"select_preset","params":{"name":"slow"}}]);
    let input = json!({"trigger":"on_enqueue",
        "rules":[
            {"id":"later","priority":200,"condition":{"field":"height","op":">=","value":720},"actions":action},
            {"id":"first","priority":1,"stop_on_match":true,"condition":{"all":[{"field":"hdr","value":true},{"field":"name_regex","value":"episode"}]},"actions":action}],
        "items":[{"id":"1","name":"Episode","hdr":true,"height":1080},{"id":"2","name":"Clip","height":480}]
    });
    let output = dry_run(&input, &[], &[]).unwrap();
    assert_eq!(output["total_items"], 2);
    assert_eq!(output["matches"][0]["matched_workflows"], json!(["first"]));
    assert_eq!(output["matched_count"], 1);
    assert!(
        dry_run(
            &json!({"rules":[{"condition":{"field":"name_regex","value":"("}}]}),
            &[],
            &[]
        )
        .is_err()
    );
}
