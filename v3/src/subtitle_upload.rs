use anyhow::{Result, ensure};
use axum::{body::Bytes, http::StatusCode as S};
use base64::{Engine, engine::general_purpose::STANDARD};
use futures_util::stream;
use regex::Regex;
use serde_json::{Value, json};
use std::{io::Write, path::Path, sync::LazyLock};

pub const LIMIT: usize = 1024 * 1024;
static SRT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?m)^[ \t]*\d{1,3}:[0-5]\d:[0-5]\d[,.]\d{1,3}[ \t]*-->[ \t]*\d{1,3}:[0-5]\d:[0-5]\d[,.]\d{1,3}").unwrap()
});

pub fn valid(data: &[u8], ext: &str) -> bool {
    if data.is_empty()
        || data.len() > LIMIT
        || data
            .iter()
            .any(|b| *b < 32 && !matches!(*b, b'\t' | b'\n' | b'\r'))
    {
        return false;
    }
    let Ok(text) = std::str::from_utf8(data) else {
        return false;
    };
    let text = text.trim_start_matches('\u{feff}').trim();
    match ext {
        "ass" | "ssa" => text
            .lines()
            .any(|line| line.trim_end().eq_ignore_ascii_case("[Script Info]")),
        "vtt" => text
            .strip_prefix("WEBVTT")
            .is_some_and(|s| s.is_empty() || s.starts_with(char::is_whitespace)),
        "srt" => SRT.is_match(text),
        _ => false,
    }
}

pub async fn multipart(content_type: &str, payload: Bytes) -> Result<Value, S> {
    if payload.len() > LIMIT + 32768 {
        return Err(S::PAYLOAD_TOO_LARGE);
    }
    let boundary = multer::parse_boundary(content_type).map_err(|_| S::UNSUPPORTED_MEDIA_TYPE)?;
    let mut parts = multer::Multipart::new(
        stream::once(async move { Ok::<_, std::io::Error>(payload) }),
        boundary,
    );
    let mut fields = serde_json::Map::new();
    while let Some(field) = parts.next_field().await.map_err(|_| S::BAD_REQUEST)? {
        let key = field.name().ok_or(S::BAD_REQUEST)?.to_owned();
        if !matches!(key.as_str(), "file" | "job_id" | "revision" | "mode")
            || fields.contains_key(&key)
        {
            return Err(S::BAD_REQUEST);
        }
        if key == "file" {
            let extension = Path::new(field.file_name().ok_or(S::BAD_REQUEST)?)
                .extension()
                .and_then(|s| s.to_str())
                .unwrap_or_default()
                .to_ascii_lowercase();
            if extension == "torrent" {
                let filename = field.file_name().ok_or(S::BAD_REQUEST)?.to_owned();
                let bytes = field.bytes().await.map_err(|_| S::BAD_REQUEST)?;
                fields.insert(key, crate::torrent::parse(&filename, &bytes)?);
                continue;
            }
            if !matches!(extension.as_str(), "srt" | "ass" | "ssa" | "vtt") {
                return Err(S::UNSUPPORTED_MEDIA_TYPE);
            }
            let bytes = field.bytes().await.map_err(|_| S::BAD_REQUEST)?;
            if !valid(&bytes, &extension) {
                return Err(S::BAD_REQUEST);
            }
            fields.insert(
                key,
                json!({"extension":extension,"data":STANDARD.encode(bytes)}),
            );
        } else {
            let bytes = field.bytes().await.map_err(|_| S::BAD_REQUEST)?;
            if bytes.len() > 256 {
                return Err(S::PAYLOAD_TOO_LARGE);
            }
            fields.insert(
                key,
                json!(std::str::from_utf8(&bytes).map_err(|_| S::BAD_REQUEST)?),
            );
        }
    }
    if !fields.contains_key("file")
        || (!fields.contains_key("job_id") && fields["file"]["extension"] != "torrent")
    {
        return Err(S::BAD_REQUEST);
    }
    Ok(Value::Object(fields))
}

pub struct Attachment {
    pub file: tempfile::TempPath,
    pub format: &'static str,
    pub burn: bool,
}

pub fn materialize(dir: &Path, options: &Value) -> Result<Option<Attachment>> {
    let asset = &options["subtitle_asset"];
    if asset.is_null() {
        return Ok(None);
    }
    let extension = asset["extension"].as_str().unwrap_or_default();
    let format = match extension {
        "srt" => "srt",
        "ass" | "ssa" => "ass",
        "vtt" => "webvtt",
        _ => anyhow::bail!("unknown subtitle format"),
    };
    let encoded = asset["data"].as_str().unwrap_or_default();
    ensure!(encoded.len() <= LIMIT.div_ceil(3) * 4, "subtitle capacity");
    let decoded = STANDARD.decode(encoded)?;
    ensure!(valid(&decoded, extension), "bad subtitle");
    let mode = options["subtitle_mode"].as_str().unwrap_or("softsub");
    ensure!(
        matches!(mode, "softsub" | "hardsub"),
        "unsupported subtitle mode"
    );
    let mut file = tempfile::Builder::new()
        .prefix("subtitle-")
        .suffix(&format!(".{extension}"))
        .tempfile_in(dir)?;
    file.write_all(&decoded)?;
    file.flush()?;
    Ok(Some(Attachment {
        file: file.into_temp_path(),
        format,
        burn: mode == "hardsub",
    }))
}

#[test]
fn validates_srt_and_materializes_only_within_workspace() -> Result<()> {
    let path = tempfile::tempdir()?;
    let text = b"1\r\n00:00:00,100 --> 00:00:01,200\r\nExample\r\n";
    let attached = materialize(
        path.path(),
        &json!({"subtitle_asset":{"extension":"srt","data":STANDARD.encode(text)}}),
    )?
    .unwrap();
    assert!(attached.file.starts_with(path.path()));
    assert_eq!(std::fs::read(&attached.file)?, text);
    assert!(!valid(b"a\0b", "vtt"));
    assert!(!valid(b"plain text", "srt"));
    Ok(())
}
