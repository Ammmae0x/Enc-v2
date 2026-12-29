//! Workspaces are private per job. No user strings enter the filter graph.
use crate::{
    governor::{Governor, MIB, Video, Window, plan_with_preset},
    process::Group,
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{
    fs::File,
    path::Path,
    time::{Duration, Instant},
};
use tokio::{io::AsyncReadExt, process::Command};
pub enum Codec {
    Avc,
    Hevc,
    Av1,
}
pub struct Recipe {
    pub codec: Codec,
    pub crf: u8,
    pub height: u32,
    pub crop: Option<[u32; 4]>,
    pub logo: bool,
    pub subtitles: bool,
    pub gallery: bool,
    pub trim: Option<(u32, u32)>,
}
fn command(dir: &Path, exe: &str) -> Command {
    let mut c = Command::new(exe);
    c.current_dir(dir).args([
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,flv,mpegts,mpeg",
    ]);
    c
}
async fn run(c: &mut Command, input: &File, gov: &mut Governor) -> Result<Vec<u8>> {
    run_monitored(c, input, gov, None).await
}
async fn run_monitored(
    c: &mut Command,
    input: &File,
    gov: &mut Governor,
    observer: Option<(&crate::media_control::MediaControl, &Path, f64)>,
) -> Result<Vec<u8>> {
    let mut g = Group::spawn(c, Duration::from_secs(21600))?;
    let registration = observer
        .map(|(media, workspace, offset)| media.register(workspace, g.control(), offset))
        .transpose()?;
    drop(g.stdin.take());
    let mut stream = g.stdout.take().unwrap();
    let mut data = Vec::new();
    let mut tick = tokio::time::interval(Duration::from_millis(250));
    let mut window = Window::default();
    let mut block = [0; 8192];
    let result = loop {
        tokio::select! {
        r=stream.read(&mut block)=>match r{
            Ok(0)=>break Ok(()),
            Ok(count)=>{
                data.extend_from_slice(&block[..count]);
                if let Some(registration)=&registration
                    && let Some(end)=data.iter().rposition(|&b|b==b'\n') {
                    for line in data[..end].split(|&b|b==b'\n') {
                        if let Some(ts)=line.strip_prefix(b"out_time_us=").and_then(|b|std::str::from_utf8(b).ok()).and_then(|s|s.parse::<u64>().ok()) {
                            registration.progress(ts as f64 / 1_000_000.);
                        }
                    }
                    data.drain(..=end);
                }
                if data.len()>262144 {break Err(anyhow::anyhow!("output limit"))}
            },
            Err(error)=>break Err(error.into())
        },
        _=tick.tick()=>if let Ok(s)=gov.tick(Path::new("/sys/fs/cgroup")){let _=window.advise(input,g.pid,s.stressed());}
        }
    };
    let status = g.finish(result.is_err()).await?;
    result?;
    ensure!(status.success(), "child failed {status}");
    Ok(data)
}
async fn probe(dir: &Path, name: &str, gov: &mut Governor) -> Result<Value> {
    let mut cmd = command(dir, "ffprobe");
    cmd.args([
        "-show_entries",
        "stream=index,codec_name,codec_type,width,height,pix_fmt,color_transfer,color_primaries,color_space,field_order,channels,avg_frame_rate:format=duration,size",
        "-of",
        "json",
        name,
    ]);
    Ok(serde_json::from_slice(
        &run(&mut cmd, &File::open(dir.join(name))?, gov).await?,
    )?)
}
fn video(v: &Value) -> Result<&Value> {
    v["streams"]
        .as_array()
        .context("bad stream list")?
        .iter()
        .find(|s| s["codec_type"] == "video")
        .context("no video")
}
pub async fn execute(dir: &Path, recipe: Recipe) -> Result<Value> {
    execute_studio(dir, recipe, None).await
}

pub async fn execute_studio(dir: &Path, r: Recipe, options: Option<&Value>) -> Result<Value> {
    execute_observed(dir, r, options, None).await
}

pub async fn execute_observed(
    dir: &Path,
    r: Recipe,
    options: Option<&Value>,
    media: Option<&crate::media_control::MediaControl>,
) -> Result<Value> {
    let mut gov = Governor::default();
    let start = Instant::now();
    for name in ["input", "logo.png", "subs.srt"] {
        if name == "input" || name == "logo.png" && r.logo || name == "subs.srt" && r.subtitles {
            ensure!(dir.join(name).symlink_metadata()?.is_file());
        }
    }
    let input = File::open(dir.join("input"))?;
    let pre = probe(dir, "input", &mut gov).await.context("input probe")?;
    let source = video(&pre)?;
    if options.is_some_and(|o| o["copy_only"] == true && o["optional_probe"] != true) {
        let mut cmd = command(dir, "ffmpeg");
        cmd.args([
            "-nostdin",
            "-n",
            "-i",
            "input",
            "-map",
            "0:V:0",
            "-map",
            "0:a?",
            "-c",
            "copy",
            "-map_metadata",
            "-1",
            "-movflags",
            "+faststart",
            "-progress",
            "pipe:1",
            "output.mp4",
        ]);
        run_monitored(&mut cmd, &input, &mut gov, media.map(|m| (m, dir, 0.))).await?;
        let post = probe(dir, "output.mp4", &mut gov).await?;
        ensure!(video(&post)?["codec_name"] == source["codec_name"]);
        if let Some(m) = media {
            m.completed(
                dir,
                post["format"]["duration"]
                    .as_str()
                    .context("duration")?
                    .parse()?,
                0.,
            )?
        }
        return Ok(json!({"mode":"copy","output":post}));
    }
    let studio = options
        .map(|options| {
            let mut settings = options
                .as_object()
                .context("studio options must be an object")?
                .clone();
            // Probe the input before planning. Track selection and output dimensions
            // are owned by the recipe in this launcher.
            settings.insert("profile".into(), source.clone());
            settings.insert(
                "interlaced_detected".into(),
                json!(matches!(
                    source["field_order"].as_str(),
                    Some("tt" | "bb" | "tb" | "bt")
                )),
            );
            settings.remove("scale_filter");
            settings.remove("audio_streams");
            settings.remove("subtitle_streams");
            if let Some(track) = pre["streams"].as_array().and_then(|streams| {
                streams
                    .iter()
                    .find(|stream| stream["codec_type"] == "audio")
            }) {
                settings.insert("channels".into(), track["channels"].clone());
            } else {
                settings.remove("channels");
                settings.remove("dialogue_boost_downmix");
                settings.remove("loudness_profile");
            }
            crate::studio::StudioPlan::build(&Value::Object(settings))
        })
        .transpose()?;
    let w = source["width"].as_u64().context("width")? as u32;
    let h = source["height"].as_u64().context("height")? as u32;
    ensure!((2..=8192).contains(&w) && (2..=8192).contains(&h) && r.crf <= 51 && r.height >= 2);
    let [cw, ch, x, y] = r.crop.unwrap_or([w, h, 0, 0]);
    ensure!(cw >= 2 && ch >= 2 && cw <= w && ch <= h && x <= w - cw && y <= h - ch);
    let oh = r.height.min(ch) & !1;
    let ow = ((cw * oh / ch) & !1).max(2);
    let codec = match r.codec {
        Codec::Avc => "libx264",
        Codec::Hevc => "libx265",
        Codec::Av1 => "libsvtav1",
    };
    let s = gov.tick(Path::new("/sys/fs/cgroup"))?;
    ensure!(s.available >= 260 * MIB, "defer launch");
    let opts = options.unwrap_or(&Value::Null);
    let railway = opts["railway"] == true && codec == "libsvtav1";
    let p9 = railway && opts["p9"] == true;
    let uhd8 = p9 && opts["uhd8"] == true;
    let preset = if p9 { 9 } else { 8 };
    let hevc720 = codec == "libx265" && opts["railway_hevc"] == true && oh == 720;
    let cpus = std::thread::available_parallelism()?.get() as u32;
    let geometry = crate::railway::Geometry {
        input: (w, h),
        output: (ow, oh),
    };
    let p = plan_with_preset(
        s,
        &Video {
            codec: codec.into(),
            width: w,
            height: h,
            ow,
            oh,
            deep: railway
                || hevc720
                || !matches!(source["pix_fmt"].as_str(), Some("yuv420p" | "nv12")),
            cpus,
        },
        railway.then_some(preset),
    );
    let decoder = if uhd8 {
        1
    } else if hevc720
        && r.crop.is_none()
        && !r.logo
        && !r.subtitles
        && opts["subtitle_asset"].is_null()
        && studio.as_ref().is_none_or(|p| p.video_filters().is_empty())
    {
        crate::railway::decoder(
            source,
            geometry,
            &p,
            cpus == 2 && s.limit <= 1024 * MIB,
            r.crf,
        )
    } else {
        2
    };
    let mut c = command(dir, "ffmpeg");
    c.args([
        "-nostdin",
        "-n",
        "-filter_threads",
        &if uhd8 { 1 } else { p.filters }.to_string(),
        "-filter_complex_threads",
        "1",
        "-threads",
        &decoder.to_string(),
        "-i",
        "input",
    ]);
    let mut graph = format!("[0:v:0]crop={cw}:{ch}:{x}:{y}");
    if let Some(studio) = &studio {
        for filter in studio.video_filters() {
            graph.push(',');
            graph.push_str(filter);
        }
        if !studio.audio_filters().is_empty() {
            c.args(["-af", &studio.audio_filters().join(","), "-b:a", "192k"]);
        }
    }
    if railway || hevc720 {
        graph.push_str(&format!(
            ",scale={ow}:{oh}:flags=lanczos,hqdn3d=1.2:1.2:4:4,setsar=1"
        ))
    } else {
        graph.push_str(&format!(",scale={ow}:{oh},setsar=1"))
    }
    let mut watermark = None;
    if let Some(text) = opts["watermark_text"].as_str() {
        ensure!(text.len() <= 512);
        let mut f = tempfile::Builder::new().prefix("wm-").tempfile_in(dir)?;
        std::io::Write::write_all(&mut f, text.as_bytes())?;
        let name = f
            .path()
            .file_name()
            .unwrap()
            .to_str()
            .context("watermark filename")?;
        ensure!(
            name.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        );
        graph.push_str(&format!(",drawtext=textfile={name}:expansion=none:fontsize=22:fontcolor=white:x=w-tw-12:y=h-th-12"));
        watermark = Some(f);
    }
    if r.logo {
        c.args([
            "-protocol_whitelist",
            "file",
            "-f",
            "png_pipe",
            "-i",
            "logo.png",
        ]);
        graph.push_str("[base];[base][1:v]overlay=W-w-8:H-h-8");
    }
    let attached = options
        .map(|options| crate::subtitle_upload::materialize(dir, options))
        .transpose()?
        .flatten();
    if let Some(sub) = &attached {
        let filename = sub
            .file
            .file_name()
            .and_then(|f| f.to_str())
            .context("subtitle name")?;
        // tempfile generates this basename. Check its character set before
        // using it in a filter expression.
        ensure!(
            filename
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        );
        if sub.burn {
            graph.push_str(",subtitles=");
            graph.push_str(filename);
        } else {
            c.args([
                "-protocol_whitelist",
                "file",
                "-f",
                sub.format,
                "-i",
                filename,
                "-map",
                if r.logo { "2:s" } else { "1:s" },
                "-c:s",
                "mov_text",
            ]);
        }
    } else if r.subtitles {
        c.args([
            "-protocol_whitelist",
            "file",
            "-f",
            "srt",
            "-i",
            "subs.srt",
            "-map",
            if r.logo { "2:s" } else { "1:s" },
            "-c:s",
            "mov_text",
        ]);
    }
    if let Some((from, to)) = r.trim {
        ensure!(to > from);
        c.args(["-ss", &from.to_string(), "-t", &(to - from).to_string()]);
    }
    let audio = options
        .and_then(|o| o["audio_map"].as_u64())
        .map_or_else(|| "0:a?".to_owned(), |i| format!("0:a:{i}"));
    graph.push_str(if railway || hevc720 || opts["native_av1"] == true {
        ",format=yuv420p10le[v]"
    } else {
        ",format=yuv420p[v]"
    });
    c.args([
        "-filter_complex",
        &graph,
        "-map",
        "[v]",
        "-map",
        &audio,
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-c:a",
        if railway && studio.as_ref().is_none_or(|p| p.audio_filters().is_empty()) {
            "copy"
        } else {
            "aac"
        },
        "-c:v",
        codec,
        "-preset",
        if p9 {
            "9"
        } else if railway {
            "8"
        } else if opts["native_av1"] == true {
            "6"
        } else if codec == "libsvtav1" {
            "10"
        } else {
            "fast"
        },
        "-threads",
        &if railway { 2 } else { p.threads }.to_string(),
        "-crf",
        &r.crf.to_string(),
    ]);
    if let Some(args) = opts["mux_args"].as_array() {
        let joined = args
            .iter()
            .filter_map(Value::as_str)
            .collect::<Vec<_>>()
            .join(" ");
        crate::bot_preferences::mux(&joined)?;
        c.args(joined.split_whitespace());
    }
    match r.codec {
        Codec::Hevc => c.args([
            "-x265-params",
            &format!(
                "pools={}:frame-threads={}:rc-lookahead={}{}",
                p.pools,
                p.frame_threads,
                p.lookahead,
                if hevc720 {
                    ":aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0"
                } else {
                    ""
                }
            ),
        ]),
        Codec::Avc => c.args(["-rc-lookahead", &p.lookahead.to_string()]),
        Codec::Av1 if railway || opts["optional_probe"] == true || opts["native_av1"] == true => {
            let root = Path::new("/sys/fs/cgroup");
            let fresh = gov.tick(root)?;
            let raw = fresh.limit.saturating_sub(
                std::fs::read_to_string(root.join("memory.current"))?
                    .trim()
                    .parse::<u64>()?,
            );
            let lp = crate::railway::admission(
                geometry,
                source,
                r.crf,
                fresh,
                raw,
                (
                    if uhd8 {
                        1
                    } else if fresh.limit > 1024 * MIB {
                        2
                    } else if h >= 2160 {
                        cpus.min(2)
                    } else if p.tier == "BOOST" {
                        2
                    } else {
                        1
                    },
                    preset,
                ),
                opts["optional_probe"] == true,
            )?;
            c.args([
                "-svtav1-params",
                &format!(
                    "lp={lp}:lookahead={}{}",
                    if uhd8 { 8 } else { p.lookahead.clamp(8, 10) },
                    if opts["lowmem"] == true {
                        ":hierarchical-levels=4"
                    } else {
                        ""
                    }
                ),
            ])
        }
        Codec::Av1 => c.args([
            "-svtav1-params",
            &format!("lp={}:lookahead={}", p.threads, p.lookahead),
        ]),
    };
    c.args([
        "-movflags",
        "+faststart",
        "-nostats",
        "-stats_period",
        "10",
        "-progress",
        "pipe:1",
        "output.mp4",
    ]);
    let offset = r.trim.map_or(0., |(start, _)| f64::from(start));
    run_monitored(
        &mut c,
        &input,
        &mut gov,
        media.map(|media| (media, dir, offset)),
    )
    .await
    .context("encode")?;
    drop(watermark);
    let elapsed = start.elapsed().as_millis();
    let post = probe(dir, "output.mp4", &mut gov).await?;
    let out = video(&post)?;
    ensure!(
        out["height"] == oh
            && out["width"] == ow
            && post["format"]["duration"]
                .as_str()
                .context("duration")?
                .parse::<f64>()?
                > 0.0
    );
    if let Some(media) = media {
        media.completed(
            dir,
            post["format"]["duration"]
                .as_str()
                .context("duration")?
                .parse()?,
            offset,
        )?;
    }
    if r.gallery {
        let mut cmd = command(dir, "ffmpeg");
        cmd.args([
            "-nostdin",
            "-n",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-i",
            "output.mp4",
            "-vf",
            "fps=1,scale=160:-2,tile=2x2",
            "-frames:v",
            "1",
            "gallery.jpg",
        ]);
        run(&mut cmd, &File::open(dir.join("output.mp4"))?, &mut gov).await?;
        ensure!(dir.join("gallery.jpg").metadata()?.len() > 0);
    }
    Ok(json!({"plan":p,"probe":post,"encode_ms":elapsed,"total_ms":start.elapsed().as_millis()}))
}
pub(crate) async fn streams(dir: &Path) -> Result<Vec<(u8, String)>> {
    let info = probe(dir, "input", &mut Governor::default()).await?;
    let streams = info["streams"].as_array().context("streams")?;
    ensure!((1..=64).contains(&streams.len()));
    streams
        .iter()
        .filter(|s| {
            matches!(
                s["codec_type"].as_str(),
                Some("audio" | "video" | "subtitle")
            )
        })
        .map(|s| {
            let n = u8::try_from(s["index"].as_u64().context("index")?)?;
            ensure!(n < 64);
            Ok((
                n,
                format!(
                    "{} {}",
                    s["codec_type"].as_str().unwrap(),
                    s["codec_name"].as_str().unwrap_or("unknown")
                ),
            ))
        })
        .collect()
}
pub(crate) async fn duration(root: &Path) -> Result<f64> {
    let doc = probe(root, "input", &mut Governor::default()).await?;
    let value = doc["format"]["duration"]
        .as_str()
        .context("duration")?
        .parse::<f64>()?;
    ensure!(value.is_finite() && value > 0.);
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn deadline() {
        let g = Group::spawn(
            Command::new("/usr/bin/sleep").arg("30"),
            Duration::from_millis(20),
        )
        .unwrap();
        let pid = g.pid;
        assert!(!g.finish(false).await.unwrap().success());
        assert!(!Path::new(&format!("/proc/{pid}")).exists());
    }
}

/// Build a launcher from durable queue metadata. Only typed parameters survive.
pub fn from_metadata(meta: &Value) -> Result<(Recipe, Value)> {
    let mut opts = meta["studio"].as_object().cloned().unwrap_or_default();
    if let Some(index) = crate::railway::PRESETS
        .iter()
        .position(|name| meta["preset"] == *name)
    {
        opts.insert("railway".into(), json!(true));
        opts.insert("codec".into(), json!("av1"));
        opts.insert("height".into(), json!(720));
        opts.entry("crf")
            .or_insert(json!(if index == 0 { 40 } else { 38 }));
        for (key, enabled) in [
            ("lowmem", index == 2),
            ("p9", index >= 3),
            ("uhd8", index == 4),
        ] {
            opts.insert(key.into(), json!(enabled));
        }
    }
    if meta["preset"] == "svtav1" {
        opts.insert("native_av1".into(), json!(true));
        opts.insert("codec".into(), json!("av1"));
        opts.insert("height".into(), json!(8192));
        opts.entry("crf").or_insert(json!(28));
    }
    if matches!(
        meta["preset"].as_str(),
        Some("hevc720_10bit" | "hevc720_fast" | "hevc720_railway")
    ) {
        opts.insert(
            "railway_hevc".into(),
            json!(meta["preset"] != "hevc720_fast"),
        );
        opts.insert("codec".into(), json!("hevc"));
        opts.insert("height".into(), json!(720));
        opts.entry("crf")
            .or_insert(json!(if meta["preset"] == "hevc720_10bit" {
                26
            } else {
                28
            }));
    }
    if meta["skip"] == "copy" {
        opts.insert("copy_only".into(), json!(true));
    }
    if let Some(crf) = meta["retry_crf"].as_u64() {
        opts.insert("crf".into(), json!(crf));
    }
    for key in ["watermark_text", "mux_args"] {
        if !meta[key].is_null() {
            opts.insert(key.into(), meta[key].clone());
        }
    }
    if !meta["subtitle_asset"].is_null() {
        for key in ["subtitle_asset", "subtitle_mode"] {
            opts.insert(key.into(), meta[key].clone());
        }
    }
    if let Some(track) = meta["audio_map"].as_u64() {
        ensure!(track < 64);
        opts.insert("audio_map".into(), json!(track));
    }
    let opts = Value::Object(opts);
    crate::studio::StudioPlan::build(&opts)?;
    let trim = match (&meta["trim_from"], &meta["trim_to"]) {
        (Value::Null, Value::Null) => None,
        (a, b) => {
            let start = if a.is_null() {
                0
            } else {
                a.as_u64().context("invalid trim")?
            };
            let end = b.as_u64().context("invalid trim end")?;
            ensure!(start < end && end <= 604800);
            Some((start as u32, end as u32))
        }
    };
    let crop = if meta["crop"].is_null() {
        None
    } else {
        let dims: [u32; 4] = serde_json::from_value(meta["crop"].clone())?;
        ensure!(dims[0] >= 2 && dims[1] >= 2 && dims.iter().all(|v| *v <= 8192));
        Some(dims)
    };
    let codec = match opts["codec"].as_str().unwrap_or("avc") {
        "avc" | "h264" => Codec::Avc,
        "hevc" | "h265" => Codec::Hevc,
        "av1" => Codec::Av1,
        _ => anyhow::bail!("unknown codec"),
    };
    let crf = opts["crf"].as_u64().unwrap_or(24);
    let height = opts["height"].as_u64().unwrap_or(720);
    ensure!(
        crf <= if matches!(codec, Codec::Av1) { 63 } else { 51 } && (2..=8192).contains(&height)
    );
    Ok((
        Recipe {
            codec,
            crf: crf as u8,
            height: height as u32,
            crop,
            trim,
            logo: opts["logo"] == true,
            gallery: opts["gallery"] == true,
            subtitles: false,
        },
        opts,
    ))
}
#[cfg(test)]
mod metadata_tests {
    use super::*;
    #[test]
    fn typed_launch() {
        for name in crate::railway::PRESETS {
            let (r, opts) = from_metadata(&json!({"preset":name})).unwrap();
            assert_eq!(r.crf, if name == "av1_railway720" { 40 } else { 38 });
            assert_eq!(
                opts["p9"],
                name.ends_with("_fast") || name.ends_with("_uhd8")
            );
            assert_eq!(opts["lowmem"], name.ends_with("_lowmem"));
        }
        let(r,_)=from_metadata(&json!({"studio":{"height":480,"crf":29},"trim_from":4,"trim_to":8,"crop":[600,400,0,4]})).unwrap();
        assert_eq!((r.height, r.crf, r.trim), (480, 29, Some((4, 8))));
        assert!(from_metadata(&json!({"trim_to":2,"trim_from":3})).is_err());
        assert!(from_metadata(&json!({"crop":"1;movie=http://example"})).is_err());
    }
}
