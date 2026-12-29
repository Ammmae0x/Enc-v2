use serde_json::{Value, json};
use std::{collections::BTreeMap, io::Write};

fn number(value: &Value) -> Option<f64> {
    value
        .as_f64()
        .or_else(|| value.as_str()?.trim().parse().ok())
        .filter(|n| n.is_finite())
}
fn integer(value: &Value) -> u64 {
    value
        .as_u64()
        .or_else(|| number(value).filter(|n| *n >= 0.).map(|n| n as u64))
        .unwrap_or_default()
}
fn timestamp(value: &Value) -> Option<f64> {
    number(value).or_else(|| {
        let raw = value.as_str()?;
        let date = chrono::DateTime::parse_from_rfc3339(raw)
            .ok()
            .map(|t| t.timestamp_millis())
            .or_else(|| {
                ["%Y-%m-%dT%H:%M:%S%.f", "%Y-%m-%d %H:%M:%S%.f"]
                    .iter()
                    .find_map(|fmt| {
                        chrono::NaiveDateTime::parse_from_str(raw, fmt)
                            .ok()
                            .map(|time| time.and_utc().timestamp_millis())
                    })
            })?;
        Some(date as f64 / 1000.)
    })
}
fn round(value: f64, scale: f64) -> f64 {
    (value * scale).round_ties_even() / scale
}

pub fn wrapped(
    period: &str,
    now: f64,
    history: &Value,
    enabled: bool,
    accuracy: &Value,
    hide: bool,
) -> Value {
    let monthly = matches!(
        period.trim().to_ascii_lowercase().as_str(),
        "month" | "monthly" | "30d"
    );
    let cutoff = now - if monthly { 30. } else { 7. } * 86400.;
    let mut codec_counts = BTreeMap::<String, u32>::new();
    let mut preset_savings = BTreeMap::<String, (f64, u32)>::new();
    let (mut jobs, mut measured, mut input, mut output) = (0u32, 0u32, 0u128, 0u128);
    let (mut media, mut elapsed) = (0., 0.);
    let mut top: Option<(i128, Value)> = None;
    for row in history["records"].as_array().into_iter().flatten() {
        if !matches!(
            row["status"].as_str().unwrap_or("completed"),
            "completed" | "success"
        ) || row["success"] == false
            || row["quarantined"] == true
            || !timestamp(&row["timestamp"]).is_some_and(|time| (cutoff..=now).contains(&time))
        {
            continue;
        }
        jobs += 1;
        let (source, result) = (integer(&row["input_bytes"]), integer(&row["output_bytes"]));
        if source > 0 && result > 0 {
            measured += 1;
            input += u128::from(source);
            output += u128::from(result);
            let saved = i128::from(source) - i128::from(result);
            let percent = 100. * saved as f64 / source as f64;
            if saved > 0 && top.as_ref().is_none_or(|best| saved > best.0) {
                let gib = round(saved as f64 / (1u64 << 30) as f64, 100.);
                let original = row["name"].as_str().unwrap_or("media");
                let name = if hide {
                    "File name hidden".into()
                } else {
                    original.chars().take(64).collect::<String>()
                };
                top = Some((
                    saved,
                    json!({"name":name,"saved_bytes":saved.min(i128::from(i64::MAX)) as i64,
                    "saved_gib":gib,"saved_gb":gib,"saved_pct":round(percent,10.)}),
                ));
            }
            let preset = row["preset"].as_str().unwrap_or("default").to_lowercase();
            let acc = preset_savings.entry(preset).or_default();
            acc.0 += percent;
            acc.1 += 1;
        }
        *codec_counts
            .entry(row["codec"].as_str().unwrap_or("unknown").to_lowercase())
            .or_default() += 1;
        if row["remuxed"] != true
            && let (Some(m), Some(e)) = (
                number(&row["media_seconds"]),
                number(&row["encode_seconds"]),
            )
            && m > 0.
            && e > 0.
        {
            media += m;
            elapsed += e;
        }
    }
    let best=preset_savings.into_iter().max_by(|(_,a),(_,b)|(a.0/f64::from(a.1)).total_cmp(&(b.0/f64::from(b.1))))
        .map(|(name,(sum,n))|json!({"name":name,"avg_saved_pct":round(sum/f64::from(n),10.),"jobs":n}));
    let saved = input as i128 - output as i128;
    let gib = |bytes: f64| round(bytes / (1u64 << 30) as f64, 100.);
    json!({"enabled":enabled,"period":if monthly {"monthly"}else{"weekly"},"generated_at":round(now,10.),
        "jobs_count":jobs,"measured_size_jobs":measured,
        "input_gib":gib(input as f64),"input_gb":gib(input as f64),
        "output_gib":gib(output as f64),"output_gb":gib(output as f64),
        "saved_bytes":(measured!=0).then_some(saved.clamp(i128::from(i64::MIN),i128::from(i64::MAX)) as i64),
        "saved_gib":(measured!=0).then(||gib(saved as f64)),"saved_gb":(measured!=0).then(||gib(saved as f64)),
        "saved_pct":(input>0).then(||round(100.*saved as f64/input as f64,10.)),
        "avg_speed_x":(elapsed>0. && media.is_finite() && elapsed.is_finite()).then(||round(media/elapsed,100.)),
        "top_saving":top.map(|(_,v)|v),"best_preset":best,"codec_breakdown":codec_counts,"adaptive_accuracy_pct":accuracy})
}

pub fn replay_spec(data: &Value, timeline: &Value) -> Option<Value> {
    let job_id = data["job_id"]
        .as_str()
        .filter(|s| (1..=64).contains(&s.len()))?;
    let meta = timeline
        .get(job_id)
        .or_else(|| timeline.as_array()?.iter().find(|v| v["job_id"] == job_id))?
        .get("meta")?;
    if meta.as_object().is_none_or(serde_json::Map::is_empty) {
        return None;
    }
    let argument =
        data["crf"].as_str().is_none_or(|s| !s.trim().is_empty()) && !data["crf"].is_null();
    let crf = if argument {
        Some(number(&data["crf"]).filter(|n| (0.0..=51.).contains(n))?)
    } else {
        number(&meta["crf"]).filter(|n| (0.0..=51.).contains(n))
    };
    let preset = data["preset"]
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .or_else(|| {
            meta["preset"]
                .as_str()
                .map(str::trim)
                .filter(|s| !s.is_empty())
        })
        .map(|s| s.to_lowercase().chars().take(48).collect::<String>());
    Some(
        json!({"ok":true,"replay":{"job_id":job_id,"name":meta["name"].as_str().unwrap_or("media").chars().take(160).collect::<String>(),
        "preset":preset,"crf":crf.map(|n|round(n,10.)),"source_chat":meta["source_chat"],"source_msg":meta["source_msg"],
        "has_telegram_source":meta["source_chat"].as_i64().is_some_and(|id|id!=0)&&meta["source_msg"].as_i64().is_some_and(|id|id>0)}}),
    )
}

const WIDTH: usize = 960;
const HEIGHT: usize = 540;
const STRIDE: usize = WIDTH * 3 + 1;

struct Card(Vec<u8>);
impl Card {
    fn rectangle(&mut self, x: usize, y: usize, w: usize, h: usize, color: [u8; 3]) {
        for row in y..(y + h).min(HEIGHT) {
            for col in x..(x + w).min(WIDTH) {
                let i = row * STRIDE + col * 3 + 1;
                self.0[i..i + 3].copy_from_slice(&color);
            }
        }
    }

    fn text(&mut self, x: usize, y: usize, s: &str, scale: usize, color: [u8; 3]) {
        for (i, c) in s.chars().take((WIDTH - x) / (6 * scale)).enumerate() {
            let c = c.to_ascii_uppercase();
            let rows = match c {
                'A' => [14, 17, 17, 31, 17, 17, 17],
                'B' => [30, 17, 17, 30, 17, 17, 30],
                'C' => [14, 17, 16, 16, 16, 17, 14],
                'D' => [30, 17, 17, 17, 17, 17, 30],
                'E' => [31, 16, 16, 30, 16, 16, 31],
                'F' => [31, 16, 16, 30, 16, 16, 16],
                'G' => [14, 17, 16, 23, 17, 17, 15],
                'H' => [17, 17, 17, 31, 17, 17, 17],
                'I' => [31, 4, 4, 4, 4, 4, 31],
                'J' => [7, 2, 2, 2, 2, 18, 12],
                'K' => [17, 18, 20, 24, 20, 18, 17],
                'L' => [16, 16, 16, 16, 16, 16, 31],
                'M' => [17, 27, 21, 21, 17, 17, 17],
                'N' => [17, 25, 21, 19, 17, 17, 17],
                'O' => [14, 17, 17, 17, 17, 17, 14],
                'P' => [30, 17, 17, 30, 16, 16, 16],
                'Q' => [14, 17, 17, 17, 21, 18, 13],
                'R' => [30, 17, 17, 30, 20, 18, 17],
                'S' => [15, 16, 16, 14, 1, 1, 30],
                'T' => [31, 4, 4, 4, 4, 4, 4],
                'U' => [17, 17, 17, 17, 17, 17, 14],
                'V' => [17, 17, 17, 17, 17, 10, 4],
                'W' => [17, 17, 17, 21, 21, 21, 10],
                'X' => [17, 17, 10, 4, 10, 17, 17],
                'Y' => [17, 17, 10, 4, 4, 4, 4],
                'Z' => [31, 1, 2, 4, 8, 16, 31],
                '0' => [14, 17, 19, 21, 25, 17, 14],
                '1' => [4, 12, 4, 4, 4, 4, 14],
                '2' => [14, 17, 1, 2, 4, 8, 31],
                '3' => [30, 1, 1, 14, 1, 1, 30],
                '4' => [2, 6, 10, 18, 31, 2, 2],
                '5' => [31, 16, 16, 30, 1, 1, 30],
                '6' => [14, 16, 16, 30, 17, 17, 14],
                '7' => [31, 1, 2, 4, 8, 8, 8],
                '8' => [14, 17, 17, 14, 17, 17, 14],
                '9' => [14, 17, 17, 15, 1, 1, 14],
                '.' => [0, 0, 0, 0, 0, 6, 6],
                '%' => [17, 2, 4, 8, 16, 17, 0],
                '-' => [0, 0, 0, 31, 0, 0, 0],
                '_' => [0, 0, 0, 0, 0, 0, 31],
                _ => [0; 7],
            };
            for (j, row) in rows.into_iter().enumerate() {
                for bit in 0..5 {
                    if row & (16 >> bit) != 0 {
                        self.rectangle(
                            x + (6 * i + bit) * scale,
                            y + j * scale,
                            scale,
                            scale,
                            color,
                        );
                    }
                }
            }
        }
    }
}

fn chunk(out: &mut Vec<u8>, kind: &[u8; 4], body: &[u8]) {
    out.extend_from_slice(&(body.len() as u32).to_be_bytes());
    out.extend_from_slice(kind);
    out.extend_from_slice(body);
    let crc = kind.iter().chain(body).fold(!0u32, |mut crc, byte| {
        crc ^= u32::from(*byte);
        for _ in 0..8 {
            crc = (crc >> 1) ^ (0xedb88320 & 0u32.wrapping_sub(crc & 1));
        }
        crc
    });
    out.extend_from_slice(&(!crc).to_be_bytes());
}

pub fn png(stats: &Value) -> std::io::Result<Vec<u8>> {
    let mut card = Card(vec![0; STRIDE * HEIGHT]);
    let ink = [226, 236, 252];
    let accent = [133, 218, 255];
    card.rectangle(0, 0, WIDTH, HEIGHT, [9, 14, 26]);
    card.rectangle(44, 122, 872, 3, [46, 64, 86]);
    card.text(44, 45, "ENC WRAPPED", 8, ink);
    card.text(
        47,
        140,
        stats["period"].as_str().unwrap_or("weekly"),
        4,
        accent,
    );
    card.text(47, 203, "COMPLETED JOBS", 4, ink);
    card.text(510, 203, "STORAGE CHANGE", 4, ink);
    card.text(47, 261, &format!("{}", stats["jobs_count"]), 9, accent);
    let storage = stats["saved_gib"]
        .as_f64()
        .map_or("NO MEASURED DATA".into(), |gib| {
            format!("{gib:.2} GIB SAVED")
        });
    card.text(510, 270, &storage, 4, accent);
    card.rectangle(44, 353, 872, 3, [46, 64, 86]);
    if let Some(name) = stats["top_saving"]["name"].as_str() {
        card.text(47, 390, "TOP SAVING", 4, ink);
        card.text(47, 439, name, 3, accent);
    }
    let mut image = b"\x89PNG\r\n\x1a\n".to_vec();
    let mut header = Vec::new();
    header.extend_from_slice(&(WIDTH as u32).to_be_bytes());
    header.extend_from_slice(&(HEIGHT as u32).to_be_bytes());
    header.extend_from_slice(&[8, 2, 0, 0, 0]);
    chunk(&mut image, b"IHDR", &header);
    let mut encoder = flate2::write::ZlibEncoder::new(Vec::new(), flate2::Compression::fast());
    encoder.write_all(&card.0)?;
    chunk(&mut image, b"IDAT", &encoder.finish()?);
    chunk(&mut image, b"IEND", &[]);
    Ok(image)
}

pub fn storyboard_id(id: &str) -> bool {
    (4..=64).contains(&id.len())
        && id
            .bytes()
            .all(|b| b.is_ascii_hexdigit() || b"_-".contains(&b))
}

fn storyboard_ppm(id: &str) -> Vec<u8> {
    use sha2::{Digest, Sha256};
    let seed = Sha256::digest(id.as_bytes());
    let mut card = Card(vec![0; STRIDE * HEIGHT]);
    for tile in 0..6 {
        let x = tile * 160;
        card.rectangle(
            x,
            0,
            160,
            90,
            [
                16 + seed[tile * 3] % 90,
                24 + seed[tile * 3 + 1] % 110,
                42 + seed[tile * 3 + 2] % 130,
            ],
        );
        card.rectangle(x, 30, 160, 30, [10, 15, 25]);
        card.text(x + 4, 41, "NO CACHED FRAME", 1, [226, 232, 240]);
    }
    let mut ppm = b"P6\n960 90\n255\n".to_vec();
    for scanline in card.0[..STRIDE * 90].as_chunks::<STRIDE>().0 {
        ppm.extend_from_slice(&scanline[1..]);
    }
    ppm
}

pub async fn storyboard(id: &str) -> anyhow::Result<Vec<u8>> {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    static ADMISSION: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(2);
    anyhow::ensure!(storyboard_id(id));
    let _permit = ADMISSION.try_acquire()?;
    let frame = storyboard_ppm(id);
    let mut command = tokio::process::Command::new("ffmpeg");
    command.args([
        "-v",
        "error",
        "-nostdin",
        "-protocol_whitelist",
        "pipe",
        "-threads",
        "1",
        "-f",
        "image2pipe",
        "-c:v",
        "ppm",
        "-i",
        "pipe:0",
        "-frames:v",
        "1",
        "-an",
        "-threads",
        "1",
        "-c:v",
        "mjpeg",
        "-f",
        "image2pipe",
        "pipe:1",
    ]);
    let mut proc = crate::process::Group::spawn(&mut command, std::time::Duration::from_secs(4))?;
    let mut stdin = proc.stdin.take().expect("piped");
    let mut stdout = proc.stdout.take().expect("piped").take(131073);
    let mut jpeg = Vec::new();
    let (sent, output) = tokio::join!(
        async move { stdin.write_all(&frame).await },
        stdout.read_to_end(&mut jpeg),
    );
    drop(stdout);
    let status = proc
        .finish(sent.is_err() || output.is_err() || jpeg.len() > 131072)
        .await?;
    anyhow::ensure!(
        status.success() && jpeg.starts_with(&[0xff, 0xd8, 0xff]) && jpeg.len() <= 131072
    );
    Ok(jpeg)
}

#[test]
fn storyboard_raster_is_seeded_and_bounded() {
    assert!(storyboard_id("a00b_8"));
    assert!(!storyboard_id("../x"));
    let frame = storyboard_ppm("aabb");
    assert!(frame.starts_with(b"P6\n960 90\n255\n"));
    assert_ne!(frame, storyboard_ppm("ccdd"));
}

#[test]
fn report_uses_window_and_redacts_filename() {
    let history = json!({"records":[{"name":"private title","timestamp":100,"input_bytes":1000,"output_bytes":400,"media_seconds":20,"encode_seconds":10},
        {"name":"old","timestamp":-1000000,"input_bytes":1000,"output_bytes":300,"media_seconds":3,"encode_seconds":1},
        {"timestamp":100,"success":false}]});
    let report = wrapped("weekly", 101., &history, true, &Value::Null, true);
    assert_eq!(report["jobs_count"], 1);
    assert_eq!(report["top_saving"]["name"], "File name hidden");
    assert_eq!(report["saved_bytes"], 600);
    assert_eq!(report["avg_speed_x"], 2.);
    assert!(png(&report).unwrap().starts_with(b"\x89PNG\r\n\x1a\n"));
}
