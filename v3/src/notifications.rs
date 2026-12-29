use anyhow::{Context, Result, ensure};
use hmac::{Hmac, Mac};
use serde_json::{Value, json};
use sha2::Sha256;
use std::time::Duration;

pub const EVENTS: &[&str] = &[
    "encode_completed",
    "encode_failed",
    "quarantined",
    "queue_drained",
    "disk_guard",
    "pre_encode",
    "post_encode",
    "on_delivery",
];
pub const FORMATS: &[&str] = &["json", "discord", "slack"];

pub fn name(value: &Value) -> Option<&str> {
    value.as_str().filter(|s| {
        (1..=48).contains(&s.len())
            && s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
    })
}

pub fn payload(kind: &str, secret: &str, event: &Value) -> Result<(Vec<u8>, Option<String>)> {
    let event_name = event["event"].as_str().context("missing event")?;
    ensure!(event_name.len() <= 64 && secret.len() <= 512);
    let event_title = event_name
        .split('_')
        .map(|word| {
            let mut chars = word.chars();
            chars.next().map_or(String::new(), |first| {
                first.to_uppercase().chain(chars).collect()
            })
        })
        .collect::<Vec<_>>()
        .join(" ");
    let title = format!("Enc-v2 · {event_title}");
    let body = match kind {
        "json" => event.clone(),
        "discord" => json!({"content":title,"allowed_mentions":{"parse":[]}}),
        "slack" => {
            json!({"text":title.replace('&',"&amp;").replace('<',"&lt;").replace('>',"&gt;")})
        }
        _ => anyhow::bail!("unsupported webhook format"),
    };
    let bytes = serde_json::to_vec(&body)?;
    let signature = if kind == "json" && !secret.is_empty() {
        let mut auth = Hmac::<Sha256>::new_from_slice(secret.as_bytes())?;
        auth.update(&bytes);
        Some(format!("sha256={:x}", auth.finalize().into_bytes()))
    } else {
        None
    };
    Ok((bytes, signature))
}

pub async fn deliver(
    url: &str,
    body: Vec<u8>,
    content_type: &str,
    signature: Option<&str>,
) -> Result<bool> {
    let url = crate::ingress::parse(url)?;
    let client = crate::delivery::turbo::pinned(&url).await?;
    for attempt in 0..3 {
        let mut request = client
            .post(url.clone())
            .timeout(Duration::from_secs(10))
            .header("content-type", content_type)
            .body(body.clone());
        if let Some(signature) = signature {
            request = request.header("x-enc-signature", signature);
        }
        if let Ok(response) = request.send().await {
            if response.status().is_success() {
                return Ok(true);
            }
            if !response.status().is_server_error()
                && response.status() != reqwest::StatusCode::TOO_MANY_REQUESTS
            {
                break;
            }
        }
        if attempt < 2 {
            tokio::time::sleep(Duration::from_secs(1 << attempt)).await;
        }
    }
    Ok(false)
}

#[test]
fn json_signature_is_only_attached_to_json_format() {
    let event = json!({"event":"test","timestamp":0});
    let (body, sig) = payload("json", "fixture", &event).unwrap();
    assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), event);
    let mut mac = Hmac::<Sha256>::new_from_slice(b"fixture").unwrap();
    mac.update(&body);
    assert_eq!(
        sig,
        Some(format!("sha256={:x}", mac.finalize().into_bytes()))
    );
    assert!(payload("discord", "fixture", &event).unwrap().1.is_none());
}
