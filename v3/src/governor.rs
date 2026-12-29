use anyhow::{Result, anyhow, ensure};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File},
    os::fd::AsRawFd,
    os::unix::fs::MetadataExt,
    path::Path,
    time::{Duration, Instant},
};
pub const MIB: u64 = 1 << 20;
#[derive(Clone, Copy, Deserialize, Serialize, Debug)]
pub struct Sample {
    pub limit: u64,
    pub available: u64,
    pub used: f64,
    pub non_reclaimable: f64,
    pub some: f64,
    pub full: f64,
    pub cooldown: bool,
}
impl Sample {
    pub fn stressed(self) -> bool {
        self.used >= 80.
            || self.non_reclaimable >= 70.
            || self.some >= 5.
            || self.full >= 1.
            || self.cooldown
    }
    pub fn overlap(self) -> bool {
        self.available >= 300 * MIB && !self.stressed()
    }
    fn low(&self) -> bool {
        self.overlap()
            && self.used < 68.
            && self.non_reclaimable < 52.
            && self.some < 1.5
            && self.full < 0.3
    }
    pub fn hot_stage(&self, size: u64) -> bool {
        self.low() && size <= 64 * MIB && self.available.saturating_sub(size) >= 380 * MIB
    }
}
#[derive(Default)]
pub struct Governor {
    last_oom: Option<u64>,
    until: Option<Instant>,
}
fn field(data: &str, key: &str) -> Result<u64> {
    Ok(data
        .lines()
        .find_map(|l| {
            let (k, v) = l.split_once(' ')?;
            (k == key).then_some(v)
        })
        .ok_or(anyhow!("missing stat"))?
        .parse()?)
}
impl Governor {
    fn observe(&mut self, events: u64, now: Instant) -> bool {
        if self
            .last_oom
            .replace(events)
            .is_some_and(|last| events > last)
        {
            self.until = Some(now + Duration::from_secs(600))
        }
        self.until.is_some_and(|t| t > now)
    }
    pub fn tick(&mut self, root: &Path) -> Result<Sample> {
        let read = |name| fs::read_to_string(root.join(name));
        let limit: u64 = read("memory.max")?.trim().parse()?;
        let current: u64 = read("memory.current")?.trim().parse()?;
        ensure!(limit > 0, "invalid cgroup limit");
        let stat = read("memory.stat")?;
        let events = read("memory.events")?;
        let non = field(&stat, "anon")?.saturating_add(field(&stat, "shmem")?);
        let file = field(&stat, "file")?.saturating_sub(field(&stat, "shmem")?);
        let inactive = field(&stat, "inactive_file")?.min(file);
        let pressure = read("memory.pressure").unwrap_or_default();
        let psi = |key: &str| {
            pressure
                .lines()
                .find_map(|s| {
                    s.strip_prefix(key)?
                        .split_whitespace()
                        .next()?
                        .strip_prefix("avg10=")?
                        .parse::<f64>()
                        .ok()
                })
                .filter(|n| n.is_finite() && *n >= 0.)
                .unwrap_or(100.)
        };
        Ok(Sample {
            limit,
            available: limit.saturating_sub(current.saturating_sub(inactive)),
            used: current as f64 * 100. / limit as f64,
            non_reclaimable: non as f64 * 100. / limit as f64,
            some: psi("some "),
            full: psi("full "),
            cooldown: self.observe(
                field(&events, "oom")?.saturating_add(field(&events, "oom_kill")?),
                Instant::now(),
            ),
        })
    }
}
#[derive(Debug, Deserialize, Clone)]
pub struct Video {
    pub codec: String,
    pub width: u32,
    pub height: u32,
    pub ow: u32,
    pub oh: u32,
    pub deep: bool,
    pub cpus: u32,
}
#[derive(Debug, Serialize, PartialEq)]
pub struct Plan {
    pub tier: &'static str,
    pub reason: &'static str,
    pub threads: u32,
    pub filters: u32,
    pub lookahead: u32,
    pub strict: bool,
    pub minimum_bytes: u64,
    pub pools: u32,
    pub frame_threads: u32,
}
pub fn plan(s: Sample, v: &Video) -> Plan {
    plan_with_preset(s, v, None)
}
pub fn plan_with_preset(s: Sample, v: &Video, preset: Option<u8>) -> Plan {
    let cpu = v.cpus.max(1);
    let x264 = matches!(v.codec.as_str(), "libx264" | "libx264rgb");
    let hevc = v.codec == "libx265";
    let svt = v.codec == "libsvtav1";
    let strict = |reason| Plan {
        tier: "CONSERVATIVE",
        reason,
        threads: cpu.min(2),
        filters: 1,
        lookahead: if svt || v.codec.contains("libaom") {
            8
        } else {
            12
        },
        strict: true,
        minimum_bytes: 0,
        pools: 1,
        frame_threads: 1,
    };
    if s.cooldown {
        return strict("oom_cooldown");
    }
    let large = s.limit > 1024 * MIB;
    let (floor, boost_floor) = if large { (300, 480) } else { (260, 380) };
    if s.stressed() || s.available < floor * MIB {
        return strict("pressure");
    }
    if !(x264 || hevc || svt)
        || !(1..3840).contains(&v.width)
        || !(1..2160).contains(&v.height)
        || !(1..=8192).contains(&v.ow)
        || !(1..=8192).contains(&v.oh)
    {
        return strict("codec_or_resolution");
    }
    let frame = |w: u32, h: u32| w as u64 * h as u64 * 3 * if v.deep { 2 } else { 1 };
    let minimum = |limit: u64, count: u64| {
        (limit * MIB).max(
            128 * MIB
                + (12 * frame(v.width, v.height) + (count - 12) * frame(v.ow, v.oh)).div_ceil(2),
        )
    };
    let balanced = minimum(floor, if x264 { 32 } else { 48 });
    if balanced > s.available {
        return strict("frame_budget");
    }
    let mut upper = minimum(boost_floor, if x264 { 56 } else { 72 });
    if svt
        && !large
        && cpu == 2
        && v.deep
        && v.width <= 1920
        && v.height <= 1080
        && (v.ow, v.oh) == (1280, 720)
    {
        upper = upper.max(if preset == Some(8) { 704 } else { 768 } * MIB)
    }
    let sd = v.oh <= 720 && v.ow <= 1280;
    let fits = sd || (v.oh <= 1080 && v.ow <= 1920 && (x264 || hevc && !v.deep));
    let boost = fits && s.low() && s.available >= upper;
    let wpp = hevc && s.available >= 320 * MIB;
    let mut p = Plan {
        tier: if boost { "BOOST" } else { "BALANCED" },
        threads: cpu.min(if wpp { 4 } else { 2 }),
        reason: if fits {
            "moderate_headroom"
        } else {
            "resolution"
        },
        minimum_bytes: if boost { upper } else { balanced },
        ..strict("pressure")
    };
    if large {
        p.reason = "larger_container";
        p.threads = cpu;
        p.filters = cpu.min(2);
        p.lookahead = 0;
        p.strict = false;
        return p;
    }
    if boost {
        p.reason = "headroom";
        p.threads = cpu.min(if svt { 3 } else { 4 });
        p.filters = p.threads.min(2);
        p.lookahead = if svt {
            if v.deep { 10 } else { 12 }
        } else if hevc && (v.deep || !sd) {
            14
        } else {
            16
        };
        if hevc && sd && !v.deep {
            p.frame_threads = p.threads.min(2)
        }
    } else if sd && x264 {
        p.lookahead = 18
    }
    if wpp {
        p.minimum_bytes = p.minimum_bytes.max(320 * MIB);
        p.pools = p.threads
    }
    p
}
#[derive(Default)]
pub struct Window {
    ahead: u64,
    shed: u64,
}
impl Window {
    pub fn advise(&mut self, input: &File, pid: u32, pressure: bool) -> Result<u64> {
        let info = input.metadata()?;
        ensure!(info.is_file(), "regular file required");
        for e in fs::read_dir(format!("/proc/{pid}/fd"))?.take(256) {
            let fd = e?;
            let Ok(m) = fs::metadata(fd.path()) else {
                continue;
            };
            if (m.dev(), m.ino()) != (info.dev(), info.ino()) {
                continue;
            }
            let status = fs::read_to_string(format!(
                "/proc/{pid}/fdinfo/{}",
                fd.file_name().to_string_lossy()
            ))?;
            let pos = status
                .lines()
                .find_map(|l| l.strip_prefix("pos:")?.trim().parse::<u64>().ok())
                .ok_or(anyhow!("no position"))?
                .min(info.len());
            if !field(&status.replace('\t', " "), "ino:").is_ok_and(|i| i == info.ino()) {
                continue;
            }
            let (a, b, kind) = if pressure {
                (
                    self.shed,
                    pos.saturating_sub(4 * MIB) / 4096 * 4096,
                    libc::POSIX_FADV_DONTNEED,
                )
            } else {
                let end = (pos + 8 * MIB).min(info.len());
                (
                    if self.ahead >= end + 8 * MIB {
                        pos
                    } else {
                        pos.max(self.ahead)
                    },
                    end,
                    libc::POSIX_FADV_WILLNEED,
                )
            };
            if b <= a {
                return Ok(0);
            }
            // SAFETY: input owns this descriptor throughout the syscall.
            ensure!(
                unsafe { libc::posix_fadvise(input.as_raw_fd(), a as i64, (b - a) as i64, kind) }
                    == 0,
                "advice failed"
            );
            if pressure {
                self.shed = b;
                self.ahead = 0
            } else {
                self.ahead = b
            }
            return Ok(b - a);
        }
        Ok(0)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn replay() {
        #[derive(Deserialize)]
        struct Case {
            sample: Sample,
            video: Video,
            expected: serde_json::Value,
        }
        let cases: Vec<Case> =
            serde_json::from_str(include_str!("../../milestone5/plans.json")).unwrap();
        assert_eq!(cases.len(), 576);
        for c in cases {
            assert_eq!(
                serde_json::to_value(plan(c.sample, &c.video)).unwrap(),
                c.expected,
                "{:?} {:?}",
                c.video,
                c.sample
            )
        }
    }
    #[test]
    fn cooldown() {
        let mut g = Governor::default();
        let t = Instant::now();
        assert!(!g.observe(0, t));
        assert!(g.observe(1, t));
        assert!(g.observe(1, t + Duration::from_secs(599)));
        assert!(!g.observe(1, t + Duration::from_secs(600)));
    }
}
