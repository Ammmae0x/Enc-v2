use axum::http::StatusCode as S;
use serde_json::{Value as V, json};
use std::{collections::BTreeSet, sync::LazyLock};

fn height(s: &str) -> Result<u32, S> {
    s.trim()
        .strip_suffix(['p', 'P'])
        .unwrap_or(s.trim())
        .parse::<u32>()
        .ok()
        .filter(|v| (144..=4320).contains(v))
        .ok_or(S::BAD_REQUEST)
}
pub(crate) fn quality(value: &V) -> Result<V, S> {
    let text = value
        .as_str()
        .map(str::to_owned)
        .unwrap_or_else(|| value.to_string())
        .trim()
        .to_ascii_lowercase();
    if value.is_null() || matches!(text.as_str(), "" | "best" | "max" | "uncapped" | "0") {
        Ok(json!("best"))
    } else {
        Ok(json!(height(&text)?))
    }
}
fn ladder(v: &V) -> Result<V, S> {
    let text = if let Some(rows) = v.as_array() {
        rows.iter()
            .map(|item| {
                item.as_str()
                    .map(str::to_owned)
                    .unwrap_or_else(|| item.to_string())
            })
            .collect::<Vec<_>>()
            .join(",")
    } else {
        v.as_str().ok_or(S::BAD_REQUEST)?.to_owned()
    };
    let heights = text
        .split(|c: char| c == ',' || c.is_whitespace())
        .filter(|s| !s.is_empty())
        .map(height)
        .collect::<Result<BTreeSet<_>, _>>()?;
    if !(2..=4).contains(&heights.len()) {
        return Err(S::BAD_REQUEST);
    }
    Ok(json!(heights.into_iter().rev().collect::<Vec<_>>()))
}
fn target(s: &str) -> Result<(u64, String), S> {
    static RE: LazyLock<regex::Regex> =
        LazyLock::new(|| regex::Regex::new(r"^([0-9]+(?:\.[0-9]+)?)\s*([kmg](?:i?b)?)?$").unwrap());
    let text = s.trim().to_ascii_lowercase();
    if matches!(text.as_str(), "tg2g" | "tg" | "telegram" | "2g_tg") {
        return Ok((1920 << 20, "1.88 GiB (tg2g)".into()));
    }
    let captures = RE.captures(&text).ok_or(S::BAD_REQUEST)?;
    let n = captures[1].parse::<f64>().map_err(|_| S::BAD_REQUEST)?;
    let factor = match captures.get(2).and_then(|m| m.as_str().chars().next()) {
        Some('k') => 1024.,
        Some('g') => 1073741824.,
        _ => 1048576.,
    };
    let bytes = (factor * n).round_ties_even() as u64;
    if !(5 << 20..=i64::MAX as u64).contains(&bytes) {
        return Err(S::BAD_REQUEST);
    }
    let label = if bytes >= 1 << 30 {
        format!("{:.2} GiB", bytes as f64 / 1073741824.)
    } else {
        format!("{:.2} MiB", bytes as f64 / 1048576.)
    };
    Ok((bytes, label))
}
pub(crate) fn normalize(opts: &mut V) -> Result<(), S> {
    if !opts["ladder"].is_null() {
        opts["ladder"] = if opts["ladder"] == "" {
            V::Null
        } else {
            ladder(&opts["ladder"])?
        };
    }
    if let Some(t) = opts.get("target_size") {
        let text = t.as_str().ok_or(S::BAD_REQUEST)?;
        if text.is_empty() {
            for key in ["target_size", "target_size_label", "target_size_bytes"] {
                opts[key] = V::Null;
            }
        } else {
            let (bytes, label) = target(text)?;
            opts["target_size_bytes"] = json!(bytes);
            opts["target_size_label"] = json!(label);
        }
    }
    if !(opts["spoiler"].is_null() || opts["spoiler"].is_boolean())
        || !opts["auto_sub_mode"].is_null()
            && !matches!(
                opts["auto_sub_mode"].as_str(),
                Some("off" | "soft" | "hard")
            )
        || !opts["auto_sub_profile"].is_null()
            && !matches!(
                opts["auto_sub_profile"].as_str(),
                Some("low_ram" | "ultra_low_ram")
            )
    {
        return Err(S::BAD_REQUEST);
    }
    Ok(())
}
#[test]
fn options() {
    assert_eq!(quality(&json!("720p")).unwrap(), 720);
    assert!(quality(&json!(true)).is_err());
    assert_eq!(ladder(&json!("480,720p 480")).unwrap(), json!([720, 480]));
    assert!(ladder(&json!([480, 480])).is_err());
    assert_eq!(target("tg").unwrap().0, 1920 << 20);
    assert_eq!(target("1.5GiB").unwrap().0, 1536 << 20);
    assert!(target("4M").is_err());
}
