//! Admission for the pinned CPU encoder. Private encoder parameters are never
//! inferred from arbitrary strings. Recheck headroom after probing and planning.
use crate::governor::{MIB, Plan, Sample};
use anyhow::{Result, ensure};
use serde_json::Value;

pub const PRESETS: [&str; 5] = [
    "av1_railway720",
    "av1_railway720_hq",
    "av1_railway720_hq_lowmem",
    "av1_railway720_fast",
    "av1_railway720_uhd8",
];
#[derive(Clone, Copy)]
pub struct Geometry {
    pub input: (u32, u32),
    pub output: (u32, u32),
}
impl Geometry {
    pub fn optional_floor(self) -> Result<u64> {
        let area = |(w, h): (u32, u32)| u64::from(w) * u64::from(h);
        let (a, b) = (area(self.input), area(self.output));
        ensure!(
            (1..=3840 * 2160).contains(&a) && (1..=1920 * 1080).contains(&b),
            "AV1 probe exceeds verified geometry"
        );
        Ok(if b > 1280 * 720 {
            768
        } else if a > 1920 * 1080 {
            640
        } else {
            512
        } * MIB)
    }
    fn native_uhd(self) -> bool {
        let (w, h) = self.output;
        w.max(h) >= 3840 && w.min(h) >= 2160
    }
}
pub fn measured_input(source: &Value) -> bool {
    let fps = source["avg_frame_rate"]
        .as_str()
        .and_then(|s| s.split_once('/'))
        .and_then(|(a, b)| Some(a.parse::<f64>().ok()? / b.parse::<f64>().ok()?));
    matches!(source["codec_name"].as_str(), Some("hevc" | "h264"))
        && source["pix_fmt"] == "yuv420p"
        && fps.is_some_and(|v| (23.9..=30.).contains(&v))
}
pub fn decoder(source: &Value, g: Geometry, p: &Plan, small_two_cpu: bool, crf: u8) -> u32 {
    let measured = match g.input {
        (3840, 2160) => p.reason == "codec_or_resolution" && p.pools == 1,
        (1920, 1080) => {
            source["codec_name"] == "h264"
                && crf == 26
                && p.tier == "BALANCED"
                && p.pools == 2
                && p.frame_threads == 1
                && p.filters == 1
                && p.lookahead == 12
        }
        _ => false,
    };
    if measured && small_two_cpu && p.strict && g.output == (1280, 720) && measured_input(source) {
        1
    } else {
        2
    }
}
pub fn admission(
    g: Geometry,
    source: &Value,
    crf: u8,
    s: Sample,
    raw: u64,
    budget: (u32, u8),
    probe: bool,
) -> Result<u32> {
    let (lp, preset) = budget;
    if s.limit > 1024 * MIB {
        return Ok(lp);
    }
    ensure!(
        s.limit > 0 && raw <= s.limit && !g.native_uhd(),
        "native UHD SVT-AV1 exceeds 1 GiB budget"
    );
    if probe {
        ensure!(raw >= g.optional_floor()?, "optional AV1 probe deferred");
        return Ok(1);
    }
    let measured = measured_input(source) && g.output.1 == 720;
    let deep = source["codec_name"] == "hevc" && source["pix_fmt"] == "yuv420p10le";
    let sdr = ["color_transfer", "color_primaries"].iter().all(|k| {
        matches!(
            source[*k].as_str(),
            None | Some("bt709" | "unknown" | "unspecified")
        )
    });
    let hd10 =
        deep && sdr && source["color_space"] == "bt709" && g.output == (1280, 720) && preset == 9;

    let (low, high) = match g.input {
        (1920, 1080) if deep => {
            if hd10 {
                (576, 768)
            } else {
                (768, 1025)
            }
        }
        (3840, 2160) if deep => (768, 896),
        (3840, 2160) if source["codec_name"] == "av1" => (704, 896),
        (1920, 1080) if measured && preset == 9 && (34..=42).contains(&crf) => (512, 640),
        (1920, 1080) if measured && (34..=42).contains(&crf) => (512, 704),
        (3840, 2160) if measured && (34..=42).contains(&crf) => (640, 768),
        (2160, 3840) if measured && source["codec_name"] == "h264" && (38..=40).contains(&crf) => {
            (400, 512)
        }
        _ => (g.optional_floor()? / MIB, 1025),
    };
    ensure!(raw >= low * MIB, "insufficient fresh AV1 headroom");
    Ok(if lp >= 2 && raw >= high * MIB && !s.stressed() {
        2
    } else {
        1
    })
}
#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn admission_boundaries() {
        let sample = Sample {
            limit: 1000 * MIB,
            available: 900 * MIB,
            used: 10.,
            non_reclaimable: 8.,
            some: 0.,
            full: 0.,
            cooldown: false,
        };
        let src = json!({"codec_name":"h264","pix_fmt":"yuv420p","avg_frame_rate":"24000/1001"});
        for (input, low, high, range) in [
            ((1920, 1080), 512, 704, 34..=42),
            ((3840, 2160), 640, 768, 34..=42),
            ((2160, 3840), 400, 512, 38..=40),
        ] {
            for q in range {
                let g = Geometry {
                    input,
                    output: (if input.0 == 2160 { 406 } else { 1280 }, 720),
                };
                let check = |m| admission(g, &src, q, sample, m * MIB, (2, 8), false);
                assert!(check(low - 1).is_err());
                assert_eq!(check(low).unwrap(), 1);
                assert_eq!(check(high).unwrap(), 2);
            }
        }
        let source = json!({"codec_name":"hevc","pix_fmt":"yuv420p10le","color_space":"bt709"});
        for (input, lo, hi) in [((1920, 1080), 576, 768), ((3840, 2160), 768, 896)] {
            let f = |n| {
                admission(
                    Geometry {
                        input,
                        output: (1280, 720),
                    },
                    &source,
                    38,
                    sample,
                    n * MIB,
                    (2, 9),
                    false,
                )
            };
            assert!(f(lo - 1).is_err());
            assert_eq!(f(lo).unwrap(), 1);
            assert_eq!(f(hi).unwrap(), 2);
        }
        for input in [(3840, 2160), (2160, 3840)] {
            let g = Geometry {
                input,
                output: input,
            };
            assert!(admission(g, &src, 38, sample, 900 * MIB, (1, 8), false).is_err());
            assert!(g.optional_floor().is_err());
        }
    }
    #[test]
    fn decoders() {
        let p = Plan {
            tier: "CONSERVATIVE",
            reason: "codec_or_resolution",
            threads: 2,
            filters: 1,
            lookahead: 12,
            strict: true,
            minimum_bytes: 0,
            pools: 1,
            frame_threads: 1,
        };
        let g = Geometry {
            input: (3840, 2160),
            output: (1280, 720),
        };
        for codec in ["hevc", "h264"] {
            let src = json!({"codec_name":codec,"pix_fmt":"yuv420p","avg_frame_rate":"25/1"});
            assert_eq!(decoder(&src, g, &p, true, 26), 1);
            assert_eq!(decoder(&src, g, &p, false, 26), 2);
            let hd = Plan {
                tier: "BALANCED",
                pools: 2,
                ..p
            };
            assert_eq!(
                decoder(
                    &src,
                    Geometry {
                        input: (1920, 1080),
                        ..g
                    },
                    &hd,
                    true,
                    26
                ),
                if codec == "h264" { 1 } else { 2 }
            );
        }
    }
}
