use crate::{ingress, process::Group};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{path::Path, time::Duration};
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore};

static PROBES: Semaphore = Semaphore::const_new(2);

pub async fn probe_request(data: &Value) -> Result<Value> {
    let _permit = PROBES.try_acquire()?;
    let raw = data["url"].as_str().context("URL required")?;
    let url = ingress::parse(raw)?;
    if let Some(yt) = data.get("yt") {
        ensure!(yt.is_boolean(), "invalid extractor option")
    }
    if data["yt"] == true {
        let worker = Path::new("milestone4/worker.py");
        let extracted = crate::extract::extract(Path::new("python3"), worker, url.as_str()).await?;
        let items = extracted["entries"]
            .as_array()
            .context("extractor entries")?;
        let sample: Vec<_> = items
            .iter()
            .take(5)
            .map(|item| {
                json!({
                    "title":item["title"],"duration":item["duration"],"url":item["url"]
                })
            })
            .collect();
        let kind = if items.len() > 1 {
            "playlist"
        } else {
            "single"
        };
        return Ok(
            json!({"ok":true,"detected_mode":kind,"collection":{"kind":kind,
            "title":items.first().and_then(|v|v["title"].as_str()).unwrap_or_default(),"uploader":"",
            "extractor":items.first().and_then(|v|v["extractor"].as_str()).unwrap_or_default(),
            "total_discovered":items.len(),"selected":items.len(),"new_count":items.len(),
            "duplicate_count":0,"truncated":items.len()==100,"sample":sample}}),
        );
    }
    let working = tempfile::tempdir()?;
    let path = working.path().join("probe.media");
    let mut file = tokio::fs::File::create(&path).await?;
    let remote = tokio::time::timeout(
        Duration::from_secs(30),
        ingress::sample_media(url.as_str(), &mut file),
    )
    .await??;
    drop(file);
    let doc = inspect(&path).await?;
    let name = url
        .path()
        .rsplit('/')
        .next()
        .filter(|s| !s.is_empty())
        .unwrap_or("media.mkv");
    Ok(json!({"ok":true,"detected_mode":"direct","inspection":report(&doc,name,remote)?}))
}

async fn inspect(path: &Path) -> Result<Value> {
    ensure!(path.symlink_metadata()?.is_file());
    let mut cmd = Command::new("ffprobe");
    cmd.args([
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,flv,mpegts,mpeg",
        "-show_streams",
        "-show_chapters",
        "-show_format",
        "-of",
        "json",
    ])
    .arg(path);
    let mut proc = Group::spawn(&mut cmd, Duration::from_secs(10))?;
    drop(proc.stdin.take());
    let mut output = Vec::new();
    let read = proc
        .stdout
        .take()
        .context("probe output")?
        .take(262145)
        .read_to_end(&mut output)
        .await;
    let status = proc.finish(read.is_err() || output.len() > 262144).await?;
    read?;
    ensure!(
        status.success() && output.len() <= 262144,
        "media inspection failed"
    );
    Ok(serde_json::from_slice(&output)?)
}

fn number(value: &Value) -> f64 {
    value
        .as_f64()
        .or_else(|| value.as_str()?.parse().ok())
        .filter(|v| v.is_finite() && *v >= 0.)
        .unwrap_or_default()
}

fn escaped(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}

fn report(doc: &Value, name: &str, remote: u64) -> Result<Value> {
    let streams = doc["streams"].as_array().context("streams missing")?;
    let video = streams
        .iter()
        .find(|s| s["codec_type"] == "video" && s["disposition"]["attached_pic"] != 1)
        .context("video missing")?;
    let transfer = video["color_transfer"].as_str().unwrap_or_default();
    let hdr = matches!(transfer, "smpte2084" | "arib-std-b67");
    let height = number(&video["height"]) as u32;
    let width = number(&video["width"]) as u32;
    let duration = number(&doc["format"]["duration"]);
    let fps = video["avg_frame_rate"]
        .as_str()
        .and_then(|s| {
            let (a, b) = s.split_once('/')?;
            let (a, b) = (a.parse::<f64>().ok()?, b.parse::<f64>().ok()?);
            (b > 0.0 && a.is_finite() && b.is_finite()).then_some(a / b)
        })
        .unwrap_or_default();
    let audio:Vec<_>=streams.iter().filter(|s|s["codec_type"]=="audio").take(32).map(|s|json!({
        "index":s["index"],"codec":s["codec_name"],"channels":number(&s["channels"]) as u8,
        "language":s["tags"]["language"].as_str().unwrap_or("und"),"bitrate_kbps":(number(&s["bit_rate"])/1000.).round()
    })).collect();
    let subtitles:Vec<_>=streams.iter().filter(|s|s["codec_type"]=="subtitle").take(32).map(|s|json!({
        "index":s["index"],"codec":s["codec_name"],"language":s["tags"]["language"].as_str().unwrap_or("und"),
        "title":s["tags"]["title"].as_str().unwrap_or("")
    })).collect();
    let ch = doc["chapters"].as_array().map(Vec::as_slice).unwrap_or(&[]);
    let chapters:Vec<_>=ch.iter().take(16).map(|c|json!({"start":number(&c["start_time"]),"end":number(&c["end_time"]),"title":c["tags"]["title"]})).collect();
    let basename: String = name.chars().take(200).collect();
    let category = if hdr {
        "hdr_10bit"
    } else if width < height {
        "mobile_vertical"
    } else {
        "general"
    };
    let depth = video["bits_per_raw_sample"]
        .as_str()
        .and_then(|s| s.parse::<u8>().ok())
        .unwrap_or_else(|| {
            if video["pix_fmt"]
                .as_str()
                .is_some_and(|s| s.contains("10le") || s.contains("p010"))
            {
                10
            } else {
                8
            }
        });
    let stats = crate::adaptive::decide(
        &json!({"name":basename,"height":height,"width":width,"duration_seconds":duration,
        "input_bytes":remote,"is_hdr":hdr,"content_class":category}),
        &Value::Null,
        &Value::Null,
    )?;
    Ok(json!({
        "filename":basename,"duration":(duration*100.).round()/100.,"size_bytes":if remote>0 {remote}else{number(&doc["format"]["size"]) as u64},
        "video":{"codec":video["codec_name"],"height":height,"width":width,"resolution":format!("{width}x{height}"),
            "fps":fps,"bit_depth":depth,"is_hdr":hdr,"hdr_label":if transfer=="arib-std-b67"{"HLG"}else if hdr{"HDR10"}else{"SDR"},
            "bitrate_kbps":(number(&video["bit_rate"]).max(number(&doc["format"]["bit_rate"]))/1000.).round(),
            "interlaced_hint":matches!(video["field_order"].as_str(),Some("tt"|"bb"|"tb"|"bt"))},
        "audio":audio,"subtitles":subtitles,
        "chapters":{"count":ch.len(),"op_ed_count":0,"op_ed_titles":[],"items":chapters},
        "classification":{"category":category,"confidence":if hdr {1.}else{0.5}},
        "recommendation":stats["decision"],
        "html":format!("<b>{}</b><br>{width}x{height} · {:.2}s",escaped(&basename),duration),
    }))
}

#[test]
fn projection_preserves_tracks_and_escapes_name() {
    let data = json!({"format":{"duration":"5.123"},"streams":[{"codec_type":"video","codec_name":"hevc","width":1280,"height":720,"color_transfer":"smpte2084"},
        {"codec_type":"audio","index":1,"codec_name":"aac","channels":2,"tags":{"language":"eng"}}]});
    let result = report(&data, "<media>", 1234).unwrap();
    assert_eq!(result["duration"], 5.12);
    assert_eq!(result["video"]["hdr_label"], "HDR10");
    assert_eq!(result["audio"][0]["language"], "eng");
    assert!(result["html"].as_str().unwrap().contains("&lt;media&gt;"));
}
