use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::HashMap, path::Path, sync::LazyLock};

#[derive(Deserialize)]
struct Profile {
    base_crf: f64,
    crf_bias: f64,
    preferred_preset: String,
    min_ssim_floor: f64,
    min_psnr_floor: f64,
    downscale_penalty: f64,
    complexity_scale: f64,
}

static PROFILES: LazyLock<HashMap<String, Profile>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("adaptive_profiles.json")).expect("profiles")
});

#[derive(Clone, Serialize)]
struct Point {
    height: i64,
    scale: String,
    crf: f64,
    est_kbps: f64,
    est_ssim: f64,
    est_psnr: f64,
    meets_floor: bool,
    on_hull: bool,
}

fn round(v: f64, n: f64) -> f64 {
    (v * n).round_ties_even() / n
}

fn number(v: &Value) -> Option<f64> {
    v.as_f64()
        .or_else(|| v.as_str()?.trim().parse().ok())
        .filter(|n| n.is_finite())
}

fn label<'a>(v: &'a Value, fallback: &'a str) -> &'a str {
    v.as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(fallback)
}

fn content(raw: &Value, hdr: bool) -> String {
    if hdr {
        return "hdr_10bit".to_owned();
    }
    let class = label(raw, "general")
        .to_ascii_lowercase()
        .replace(['-', ' '], "_");
    match class.as_str() {
        "movie" => "live_action",
        "cinema" | "grain" => "film_grain",
        "screen" | "tutorial" => "screencast",
        "hdr" | "hdr10" | "hlg" | "pq" => "hdr_10bit",
        name if PROFILES.contains_key(name) => name,
        _ => "general",
    }
    .into()
}

fn bucket_part(s: &str, fallback: &str) -> String {
    let s = s.trim();
    if s.is_empty() {
        return fallback.into();
    }
    s.to_lowercase()
        .replace('|', "_")
        .chars()
        .take(24)
        .collect()
}

fn tier(height: i64) -> &'static str {
    match height {
        1800.. => "2160p",
        1300.. => "1440p",
        900.. => "1080p",
        640.. => "720p",
        420.. => "480p",
        1.. => "360p",
        _ => "unknown",
    }
}

fn bucket(codec: &str, name: &str, height: i64, class: &str, preset: &str) -> String {
    let container = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("mkv");
    [
        bucket_part(codec, "unknown"),
        bucket_part(container, "mkv"),
        tier(height).into(),
        class.into(),
        bucket_part(preset, "default"),
    ]
    .join("|")
}

#[derive(Clone)]
struct Calibration {
    count: u64,
    bias: f64,
    error: Option<f64>,
    mae: Option<f64>,
    updated: f64,
    delta: Option<f64>,
}

fn calibration(value: &Value) -> Option<Calibration> {
    let count = number(&value["count"])?;
    let bias = number(&value["ratio_bias"])?;
    if count < 1. || count.fract() != 0. || bias <= 0. {
        return None;
    }
    Some(Calibration {
        count: count as u64,
        bias: bias.clamp(0.5, 1.8),
        error: number(&value["mape_pct"]).filter(|n| *n >= 0.),
        mae: number(&value["mae_mb"]).filter(|n| *n >= 0.),
        updated: number(&value["updated_at"]).unwrap_or(0.).max(0.),
        delta: number(&value["last_delta_mb"]),
    })
}

pub fn snapshot(mode: &str, value: &Value) -> Value {
    let mut rows: Vec<_> = value
        .as_object()
        .into_iter()
        .flatten()
        .filter_map(|(key, v)| Some((key, calibration(v)?)))
        .collect();
    rows.sort_by(|a, b| b.1.updated.total_cmp(&a.1.updated));
    let count = rows
        .iter()
        .fold(0u64, |total, (_, row)| total.saturating_add(row.count));
    let (sum, n) = rows
        .iter()
        .filter_map(|(_, row)| Some((row.error? * row.count as f64, row.count as f64)))
        .fold((0., 0.), |(a, b), (x, y)| (a + x, b + y));
    let error = (n > 0.).then(|| round(sum / n, 10.));
    let items:Vec<_>=rows.iter().take(40).map(|(key,r)|json!({"bucket_key":key,"count":r.count,
        "ratio_bias":r.bias,"mae_mb":r.mae,"mape_pct":r.error,"updated_at":r.updated,"last_delta_mb":r.delta})).collect();
    json!({"mode":mode,"enabled":mode!="off","total_samples":count,"buckets":rows.len(),
        "avg_error_pct":error,"accuracy_pct":error.map(|e|round((100.-e).max(0.),10.)),"items":items})
}

pub fn decide(data: &Value, history: &Value, stored: &Value) -> Result<Value> {
    ensure!(data.is_object());
    for field in [
        "height",
        "width",
        "input_bytes",
        "duration_seconds",
        "complexity_score",
        "ssim_floor",
    ] {
        ensure!(data[field].is_null() || number(&data[field]).is_some());
    }
    let height = number(&data["height"])
        .filter(|n| *n != 0.)
        .unwrap_or(1080.) as i64;
    let src = height.max(240);
    let bytes = number(&data["input_bytes"]).unwrap_or(0.).max(0.);
    let duration = number(&data["duration_seconds"])
        .filter(|n| *n != 0.)
        .unwrap_or(60.)
        .max(1.);
    let mode = if data["mode"] == "auto" {
        "auto"
    } else {
        "recommend"
    };
    let class = content(&data["content_class"], data["is_hdr"] == true);
    let profile = &PROFILES[&class];
    let codec = label(&data["codec"], "libx265").to_ascii_lowercase();
    let preset = label(&data["preset"], &profile.preferred_preset).to_ascii_lowercase();
    let key = bucket(
        &codec,
        label(&data["name"], "media.mkv"),
        height,
        &class,
        &preset,
    );
    let crf = profile.base_crf + profile.crf_bias;
    let min_ssim = number(&data["ssim_floor"]).unwrap_or(profile.min_ssim_floor);
    let complexity = number(&data["complexity_score"]).unwrap_or(1.);
    let comp = (if complexity == 0. { 1. } else { complexity }).clamp(0.35, 2.4)
        * profile.complexity_scale;
    let efficiency = match codec.as_str() {
        "av1" | "libsvtav1" => 0.62,
        "hevc" | "h265" | "libx265" => 0.72,
        "h264" | "libx264" => 1.,
        _ => 0.78,
    };
    let kbps = bytes * 8. / duration / 1000.;
    let baseline = (src as f64 / 720.).powf(1.75) * 1600. * comp * efficiency;
    let anchor = if kbps > 50. {
        0.55 * (kbps * 0.85).min(baseline * 1.45) + 0.45 * baseline
    } else {
        baseline
    };
    let mut points = Vec::new();
    for h in std::iter::once(src)
        .chain(
            [2160, 1440, 1080, 720, 540, 480]
                .into_iter()
                .filter(|h| *h < src),
        )
        .take(3)
    {
        let ratio = h as f64 / src as f64;
        for crf in [crf - 2., crf, crf + 2.] {
            let est_kbps = round(
                (anchor * ratio.powi(2) * 2f64.powf((23. - crf) / 6.)).max(80.),
                10.,
            );
            let loss = (1. - ratio) * profile.downscale_penalty * 2.2
                + (crf - 16.).max(0.) * 0.0042 * (1. + 0.18 * (comp - 1.));
            let ssim = (0.992 - loss).clamp(0.75, 0.996);
            let psnr =
                (20. + 18. * (1. / (1. - ssim).max(0.002)).max(1.01).log10()).clamp(24., 52.);
            let est_ssim = round(ssim, 10000.);
            let est_psnr = round(psnr, 100.);
            points.push(Point {
                height: h,
                scale: if h == src {
                    "keep".into()
                } else {
                    format!("-2:{h}")
                },
                crf,
                est_kbps,
                est_ssim,
                est_psnr,
                meets_floor: est_ssim >= min_ssim && est_psnr >= profile.min_psnr_floor,
                on_hull: false,
            });
        }
    }
    points.sort_by(|a, b| {
        a.est_kbps
            .total_cmp(&b.est_kbps)
            .then(b.est_ssim.total_cmp(&a.est_ssim))
            .then(b.est_psnr.total_cmp(&a.est_psnr))
            .then(b.meets_floor.cmp(&a.meets_floor))
    });
    let mut frontier: Vec<Point> = Vec::new();
    for mut point in points {
        if !frontier.iter().any(|p| {
            p.est_ssim >= point.est_ssim
                && p.est_psnr >= point.est_psnr
                && (p.meets_floor || !point.meets_floor)
        }) {
            point.on_hull = true;
            frontier.push(point);
        }
    }
    let chosen = frontier.iter().find(|p| p.meets_floor).unwrap_or_else(|| {
        frontier
            .iter()
            .max_by(|a, b| {
                a.est_ssim
                    .total_cmp(&b.est_ssim)
                    .then(b.est_kbps.total_cmp(&a.est_kbps))
            })
            .expect("nonempty")
    });
    let input = (bytes / 1048576.).max(0.01);
    let mut output = chosen.est_kbps * 1000. * duration / 8. / 1048576.;
    let mut confidence: f64 = 0.42;
    let mut reasons = vec![format!("class={class}"), format!("tier={}", tier(height))];
    if !data["complexity_score"].is_null() {
        confidence += 0.2;
        reasons.push(format!("probe={complexity:.2}"));
    }
    let mut priors = 0;
    let mut ratios = 0.;
    for row in history["records"].as_array().into_iter().flatten() {
        if !matches!(label(&row["status"], "completed"), "completed" | "success")
            || row["success"] == false
            || row["quarantined"] == true
            || row["remuxed"] == true
        {
            continue;
        }
        let row_bucket = bucket(
            label(&row["codec"], "unknown"),
            label(&row["name"], "media.mkv"),
            number(&row["height"]).unwrap_or(0.) as i64,
            &content(&row["category"], false),
            label(&row["preset"], "default"),
        );
        if row_bucket == key
            && let (Some(input), Some(output)) =
                (number(&row["input_bytes"]), number(&row["output_bytes"]))
            && input > 0.
            && output > 0.
        {
            ratios += (output / input).clamp(0.05, 2.);
            priors += 1;
        }
    }
    if priors >= 2 {
        let n = priors as f64;
        let weight = (0.25 + 0.08 * n).min(0.65);
        output = (1. - weight) * output + weight * (input * ratios / n);
        confidence += (0.06 * n).min(0.25);
        reasons.push(format!("prior_n={priors}"));
    }
    if let Some(cal) = calibration(&stored[&key]) {
        output *= cal.bias;
        confidence += (0.03 * cal.count as f64).min(0.12);
        reasons.push(format!("cal={:.2}x", cal.bias));
    }
    output = round(output, 100.).max(0.05);
    reasons.push(format!("crf={}", chosen.crf));
    reasons.push(if chosen.scale == "keep" {
        "native".into()
    } else {
        format!("downscale {}p", chosen.height)
    });
    reasons.push(format!("est_ssim={:.3}", chosen.est_ssim));
    reasons.push(
        if chosen.meets_floor {
            "meets quality floor"
        } else {
            "held quality above floor limit"
        }
        .into(),
    );
    Ok(json!({"ok":true,"decision":{
        "recommended_crf":chosen.crf,"recommended_preset":preset,"recommended_scale":chosen.scale,
        "predicted_output_mb":output,"predicted_savings_pct":round(100.*(input-output)/input,10.),
        "confidence":round(confidence.clamp(0.2,0.98),100.),"reason_summary":reasons.join("; "),
        "content_class":class,"mode":mode,"bucket_key":key,"complexity_score":round(complexity,1000.),"hull_points":frontier
    }}))
}

#[test]
fn decision_uses_measured_calibration_and_reports_quality() {
    let data = json!({"height":1080,"input_bytes":500_000_000,"codec":"libx265","content_class":"anime","name":"episode.mkv"});
    let cold = decide(&data, &Value::Null, &Value::Null).unwrap();
    let key = cold["decision"]["bucket_key"].as_str().unwrap();
    let stored = json!({(key):{"count":2,"ratio_bias":1.4,"mape_pct":10.}});
    let warm = decide(&data, &Value::Null, &stored).unwrap();
    assert!(
        warm["decision"]["predicted_output_mb"].as_f64()
            > cold["decision"]["predicted_output_mb"].as_f64()
    );
    assert_eq!(snapshot("recommend", &stored)["accuracy_pct"], 90.);
    assert!(decide(&json!({"height":"NaN"}), &Value::Null, &Value::Null).is_err());
}
