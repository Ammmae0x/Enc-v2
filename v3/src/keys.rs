use crate::projection::digest;
use axum::http::StatusCode as S;
use serde_json::{Value as V, json};
use std::{
    collections::BTreeMap,
    time::{SystemTime, UNIX_EPOCH},
};
#[derive(Default)]
pub struct Keys(BTreeMap<String, V>);
fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}
impl Keys {
    pub fn role(&self, hash: &str) -> Option<&str> {
        self.0
            .get(hash)
            .filter(|v| v["expires_at"].as_u64().is_none_or(|t| t > now()))?["role"]
            .as_str()
    }
    pub fn run(&mut self, p: &str, d: &V) -> Result<V, S> {
        let t = now();
        self.0
            .retain(|_, v| v["expires_at"].as_u64().is_none_or(|end| end > t));
        match p {
            "/api/keys" => Ok(
                json!({"enabled":true,"items":self.0.values().collect::<Vec<_>>(),"max_keys":32,"roles":{"owner":["*"],"admin":["*"],"operator":["encode_control","enqueue","queue_write","read","studio_write","workflow_write"],"viewer":["read"],"ingest":["enqueue","read_minimal"]}}),
            ),
            "/api/keys/create" => {
                let label = d["label"]
                    .as_str()
                    .map(str::trim)
                    .filter(|s| {
                        (1..=48).contains(&s.len())
                            && s.bytes()
                                .all(|b| b.is_ascii_alphanumeric() || b" _.@-".contains(&b))
                    })
                    .ok_or(S::BAD_REQUEST)?;
                let role = d["role"].as_str().unwrap_or("viewer");
                if !matches!(role, "admin" | "owner" | "ingest" | "viewer" | "operator")
                    || self.0.len() >= 32
                {
                    return Err(S::BAD_REQUEST);
                }
                let expiry = if d["ttl_days"].is_null() {
                    None
                } else {
                    Some(
                        t + d["ttl_days"]
                            .as_u64()
                            .filter(|n| (1..=3650).contains(n))
                            .ok_or(S::BAD_REQUEST)?
                            * 86400,
                    )
                };
                let id = format!("{:012x}", rand::random::<u64>() & 0xffffffffffff);
                let token = format!(
                    "enc_{id}_{:032x}{:032x}",
                    rand::random::<u128>(),
                    rand::random::<u128>()
                );
                let mut row = json!({"id":id,"label":label,"role":role,"expires_at":expiry,"created_at":t,"last_used_at":null,"revoked":false});
                self.0.insert(digest(&token), row.clone());
                row["token"] = V::String(token);
                Ok(json!({"ok":true,"key":row}))
            }
            _ => {
                let id = d["id"].as_str().ok_or(S::BAD_REQUEST)?;
                let before = self.0.len();
                self.0.retain(|_, r| r["id"] != id);
                Ok(json!({"ok":true,"revoked":before!=self.0.len()}))
            }
        }
    }
}
