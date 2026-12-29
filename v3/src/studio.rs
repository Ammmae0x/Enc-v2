use anyhow::{Context, Result, bail, ensure};
use serde::Serialize;
use serde_json::{Value, json};
use std::collections::BTreeSet;

#[derive(Default, Serialize)]
struct Preprocess {
    video_filters: Vec<String>,
    applied_steps: Vec<String>,
    warnings: Vec<String>,
    hdr_detected: bool,
    tonemapped: bool,
    deinterlaced: bool,
    denoise_preset: String,
}

#[derive(Default, Serialize)]
pub struct StudioPlan {
    preprocess: Preprocess,
    audio_filters: Vec<String>,
    audio_codec_args: Vec<String>,
    subtitle_args: Vec<String>,
    metadata_args: Vec<String>,
    disposition_args: Vec<String>,
    warnings: Vec<String>,
}

fn option<'a>(value: &'a Value, fallback: &'a str) -> &'a str {
    value.as_str().filter(|s| !s.is_empty()).unwrap_or(fallback)
}

fn flag(value: &Value) -> bool {
    value
        .as_bool()
        .unwrap_or_else(|| value.as_i64().is_some_and(|n| n != 0))
}

fn pair(args: &mut Vec<String>, key: impl Into<String>, value: impl Into<String>) {
    args.extend([key.into(), value.into()]);
}

fn scale(raw: &Value) -> Result<Option<String>> {
    if raw.is_null() {
        return Ok(None);
    }
    let raw = raw.as_str().context("scale must be text")?.trim();
    if raw.is_empty() || raw.eq_ignore_ascii_case("keep") {
        return Ok(None);
    }
    ensure!(
        raw.len() <= 128
            && raw
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"=:_+-".contains(&b))
    );
    let fields: Vec<_> = raw
        .strip_prefix("scale=")
        .unwrap_or(raw)
        .split(':')
        .collect();
    ensure!((2..=5).contains(&fields.len()));
    let dimension = |s: &str| -> Result<i32> {
        let n: i32 = s.parse()?;
        ensure!(s == n.to_string() && (matches!(n, -1 | -2) || (16..=15360).contains(&n)));
        Ok(n)
    };
    let (mut w, mut h, extra) = if fields[0].contains('=') || fields[1].contains('=') {
        (None, None, &fields[..])
    } else {
        (
            Some(dimension(fields[0])?),
            Some(dimension(fields[1])?),
            &fields[2..],
        )
    };
    let mut options = Vec::new();
    let mut seen = BTreeSet::new();
    for field in extra {
        let (key, value) = field.split_once('=').context("invalid scale option")?;
        ensure!(seen.insert(key));
        match key {
            "w" if w.is_none() => w = Some(dimension(value)?),
            "h" if h.is_none() => h = Some(dimension(value)?),
            "force_original_aspect_ratio"
                if matches!(value, "disable" | "decrease" | "increase") =>
            {
                options.push(*field)
            }
            "force_divisible_by"
                if value
                    .parse::<u8>()
                    .is_ok_and(|v| (1..=64).contains(&v) && value == v.to_string()) =>
            {
                options.push(*field)
            }
            "flags"
                if value.split('+').all(|f| {
                    matches!(
                        f,
                        "lanczos"
                            | "bicubic"
                            | "bilinear"
                            | "spline"
                            | "fast_bilinear"
                            | "area"
                            | "neighbor"
                            | "gauss"
                            | "sinc"
                            | "accurate_rnd"
                            | "full_chroma_int"
                            | "full_chroma_inp"
                    )
                }) =>
            {
                options.push(*field)
            }
            _ => bail!("unsupported scale option"),
        }
    }
    let (w, h) = (w.context("width required")?, h.context("height required")?);
    ensure!(w > 0 || h > 0);
    let mut filter = format!("scale={w}:{h}");
    for option in options {
        filter.push(':');
        filter.push_str(option);
    }
    Ok(Some(filter))
}

fn color(value: &Value, fallback: &str) -> String {
    let value = option(value, fallback).trim().to_ascii_lowercase();
    if matches!(value.as_str(), "" | "unknown" | "unspecified" | "reserved")
        || value.len() > 32
        || !value
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"_-".contains(&b))
    {
        return fallback.to_owned();
    }
    match value.as_str() {
        "pq" => "smpte2084".into(),
        "hlg" => "arib-std-b67".into(),
        "bt2020_ncl" | "bt2020ncl" => "bt2020nc".into(),
        _ => value,
    }
}

fn preprocess(d: &Value) -> Result<Preprocess> {
    let profile = &d["profile"];
    let transfer = color(&profile["color_transfer"], "");
    let hdr_detected = matches!(transfer.as_str(), "smpte2084" | "arib-std-b67");
    let mode = option(&d["hdr_mode"], "off");
    let tonemapped = hdr_detected
        && !matches!(
            mode.trim().to_ascii_lowercase().as_str(),
            "off" | "preserve" | "false" | "0" | "no" | "none"
        );
    let deinterlaced = flag(&d["auto_deinterlace"]) && flag(&d["interlaced_detected"]);
    let denoise = option(&d["denoise_preset"], "off");
    let mut plan = Preprocess {
        hdr_detected,
        tonemapped,
        deinterlaced,
        denoise_preset: denoise.trim().to_ascii_lowercase(),
        ..Default::default()
    };
    if deinterlaced {
        plan.video_filters
            .push("bwdif=mode=send_frame:parity=auto:deint=interlaced".into());
        plan.applied_steps.push("deinterlace:bwdif".into());
    }
    if tonemapped {
        let primaries = color(&profile["color_primaries"], "bt2020");
        let matrix = color(&profile["color_space"], "bt2020nc");
        let algo = if mode.trim().eq_ignore_ascii_case("mobius") {
            "mobius"
        } else {
            "hable"
        };
        plan.video_filters.push(format!("zscale=t=linear:npl=100:pin={primaries}:min={matrix}:tin={transfer}:p={primaries}:m={matrix},format=gbrpf32le,zscale=p=bt709,tonemap={algo}:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"));
        plan.applied_steps.push(format!("hdr_tonemap:{mode}"));
    }
    let filter = match plan.denoise_preset.as_str() {
        "off" => None,
        "light" => Some("hqdn3d=1.2:1.2:4:4"),
        "medium" => Some("atadenoise=0a=0.02:0b=0.04:1a=0.02:1b=0.04,hqdn3d=1.5:1.2:5:5"),
        _ => bail!("unknown denoise preset"),
    };
    if let Some(filter) = filter {
        plan.video_filters.push(filter.into());
        plan.applied_steps.push(format!("denoise:{denoise}"));
    }
    if let Some(filter) = scale(&d["scale_filter"])? {
        plan.applied_steps.push(format!("scale:{filter}"));
        plan.video_filters.push(filter);
    }
    Ok(plan)
}

fn streams(value: &Value) -> Result<&[Value]> {
    if value.is_null() {
        return Ok(&[]);
    }
    let streams = value.as_array().context("streams must be an array")?;
    ensure!(
        streams.len() <= 64
            && streams.iter().all(|s| s.is_object()
                && ["tags", "disposition"]
                    .iter()
                    .all(|k| s[k].is_null() || s[k].is_object()))
    );
    Ok(streams)
}

fn channels(value: &Value) -> Result<u64> {
    if value.is_null() {
        return Ok(0);
    }
    let n = value
        .as_u64()
        .or_else(|| {
            value
                .as_str()
                .filter(|s| s.bytes().all(|b| b.is_ascii_digit()))?
                .parse()
                .ok()
        })
        .context("invalid channel count")?;
    ensure!(n <= 64);
    Ok(n)
}

fn language(stream: &Value) -> String {
    let language = option(&stream["tags"]["language"], option(&stream["language"], ""))
        .trim()
        .to_ascii_lowercase();
    let base = language.split(['-', '_']).next().unwrap_or_default();
    LANGUAGES
        .get(&language)
        .or_else(|| LANGUAGES.get(base))
        .cloned()
        .unwrap_or_else(|| {
            if base.len() <= 64 && base.chars().all(char::is_alphanumeric) {
                base.into()
            } else {
                String::new()
            }
        })
}

static LANGUAGES: std::sync::LazyLock<std::collections::HashMap<String, String>> =
    std::sync::LazyLock::new(|| {
        serde_json::from_str(include_str!("studio_languages.json")).expect("language table")
    });

impl StudioPlan {
    pub fn build(d: &Value) -> Result<Self> {
        ensure!(d.is_object());
        let audio = streams(&d["audio_streams"])?;
        let subtitles = streams(&d["subtitle_streams"])?;
        let mut channel_count = channels(&d["channels"])?;
        if channel_count == 0
            && let Some(first) = audio.first()
        {
            channel_count = channels(&first["channels"])?;
        }
        let preprocess = preprocess(d)?;
        let mut result = Self {
            warnings: preprocess.warnings.clone(),
            preprocess,
            ..Default::default()
        };
        if flag(&d["dialogue_boost_downmix"]) {
            if channel_count >= 6 {
                result.audio_filters.push("pan=stereo|FL<0.5*FC+0.707*FL+0.35*BL+0.35*SL+0.25*LFE|FR<0.5*FC+0.707*FR+0.35*BR+0.35*SR+0.25*LFE,alimiter=limit=0.95".into());
            } else if channel_count > 0 {
                result.warnings.push(format!("Dialogue-boost downmix skipped for {channel_count}ch input (requires >= 6ch surround)"));
            }
        }
        let loudness = option(&d["loudness_profile"], "passthrough")
            .trim()
            .to_ascii_lowercase();
        if loudness != "passthrough" {
            let target = match loudness.as_str() {
                "cinema" => (-24., 11., -2.),
                "streaming" => (-14., 11., -1.),
                "voice" => (-16., 7., -1.5),
                _ => bail!("unknown loudness profile"),
            };
            result.audio_filters.push(format!(
                "loudnorm=I={:.1}:LRA={:.1}:TP={:.1}:print_format=summary",
                target.0, target.1, target.2
            ));
            result.audio_filters.push(
                "aeval='if(isnan(val(ch))+isinf(val(ch)),0,val(ch))':channel_layout=same".into(),
            );
        }
        if !result.audio_filters.is_empty() {
            result.audio_codec_args = ["-c:a", "aac", "-b:a", "192k"].map(str::to_owned).into();
        }
        if flag(&d["hygiene_tags"]) {
            result.audio_tags(audio);
            result.subtitles(d, subtitles);
        }
        Ok(result)
    }

    fn audio_tags(&mut self, streams: &[Value]) {
        let mut default_assigned = false;
        for (i, stream) in streams.iter().enumerate() {
            let lang = language(stream);
            if !lang.is_empty() {
                pair(
                    &mut self.metadata_args,
                    format!("-metadata:s:a:{i}"),
                    format!("language={lang}"),
                );
            }
            if flag(&stream["disposition"]["default"]) {
                pair(
                    &mut self.disposition_args,
                    format!("-disposition:a:{i}"),
                    if default_assigned { "0" } else { "default" },
                );
                default_assigned = true;
            }
        }
        if !default_assigned && !streams.is_empty() {
            pair(&mut self.disposition_args, "-disposition:a:0", "default");
        }
    }

    fn subtitles(&mut self, d: &Value, streams: &[Value]) {
        if streams.is_empty() {
            return;
        }
        let mp4 = matches!(
            option(&d["container"], "mkv")
                .trim()
                .to_ascii_lowercase()
                .trim_start_matches('.'),
            "mp4" | "m4v" | "mov"
        );
        let contains_codec = |patterns: &[&str]| {
            streams.iter().any(|s| {
                let codec = option(&s["codec_name"], "").to_ascii_lowercase();
                patterns.iter().any(|pattern| codec.contains(pattern))
            })
        };
        let bitmap = contains_codec(&["pgs", "dvd_sub", "dvb_sub", "xsub"]);
        let text = contains_codec(&[
            "ass", "ssa", "srt", "subrip", "webvtt", "vtt", "text", "ttml", "utf8",
        ]);
        let burn = flag(&d["burn_subtitles"]);
        if mp4 && bitmap {
            if burn || flag(&d["preserve_subtitles"]) {
                self.warnings.push("Bitmap subtitles detected for MP4; -sn suppressed because subtitle burn-in/preservation is active".into());
                self.warnings
                    .push("Use MKV or select only text subtitle tracks for MP4".into());
            } else {
                self.subtitle_args.push("-sn".into());
                self.warnings.push(
                    "Bitmap subtitles omitted because MP4 does not support them safely".into(),
                );
            }
            return;
        }
        if burn {
            return;
        }
        if mp4 && text {
            pair(&mut self.subtitle_args, "-c:s", "mov_text");
        }
        if !mp4 {
            pair(&mut self.subtitle_args, "-c:s", "copy");
        }
        for (i, stream) in streams.iter().enumerate() {
            let lang = language(stream);
            if !lang.is_empty() {
                pair(
                    &mut self.metadata_args,
                    format!("-metadata:s:s:{i}"),
                    format!("language={lang}"),
                );
            }
            let forced = flag(&stream["disposition"]["forced"]);
            let default = i == 0 && flag(&stream["disposition"]["default"]);
            let disposition = match (forced, default) {
                (true, true) => "forced+default",
                (true, false) => "forced",
                (false, true) => "default",
                (false, false) => "0",
            };
            pair(
                &mut self.disposition_args,
                format!("-disposition:s:{i}"),
                disposition,
            );
        }
    }

    pub fn video_filters(&self) -> &[String] {
        &self.preprocess.video_filters
    }
    pub fn audio_filters(&self) -> &[String] {
        &self.audio_filters
    }
    pub fn arguments(&self) -> Vec<String> {
        let mut args = Vec::new();
        if !self.video_filters().is_empty() {
            pair(&mut args, "-vf", self.video_filters().join(","));
        }
        if !self.audio_filters.is_empty() {
            pair(&mut args, "-af", self.audio_filters.join(","));
        }
        for group in [
            &self.audio_codec_args,
            &self.subtitle_args,
            &self.metadata_args,
            &self.disposition_args,
        ] {
            args.extend(group.iter().cloned());
        }
        args
    }

    pub fn response(&self) -> Value {
        json!({"ok":true,"plan":self,"ffmpeg_args":self.arguments()})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plans_ordered_safe_filters_and_track_hygiene() {
        let plan = StudioPlan::build(&json!({
            "auto_deinterlace":true,"interlaced_detected":true,"hdr_mode":"mobius",
            "profile":{"color_transfer":"pq"},"denoise_preset":"light","scale_filter":"h=720:w=-2:flags=lanczos",
            "channels":6,"dialogue_boost_downmix":true,"loudness_profile":"streaming",
            "container":"mp4","hygiene_tags":true,
            "audio_streams":[{"tags":{"language":"ja"},"disposition":{"default":1}}],
            "subtitle_streams":[{"codec_name":"subrip","tags":{"language":"en"},"disposition":{"forced":1}}]
        })).unwrap();
        assert!(plan.video_filters()[0].starts_with("bwdif="));
        assert!(plan.video_filters()[1].contains("tonemap=mobius"));
        assert_eq!(plan.video_filters()[3], "scale=-2:720:flags=lanczos");
        assert!(plan.audio_filters()[0].starts_with("pan=stereo"));
        assert!(plan.arguments().contains(&"language=jpn".into()));
        assert!(plan.arguments().contains(&"mov_text".into()));
        assert!(StudioPlan::build(&json!({"scale_filter":"1280:720,movie=local"})).is_err());
    }

    #[test]
    fn bitmap_mp4_omit_has_no_stale_track_flags() {
        let plan = StudioPlan::build(&json!({"container":"mp4","hygiene_tags":true,
            "subtitle_streams":[{"codec_name":"hdmv_pgs_subtitle","tags":{"language":"eng"}}]}))
        .unwrap();
        assert_eq!(plan.arguments(), ["-sn"]);
        assert_eq!(plan.warnings.len(), 1);
    }
}
