use crate::process::Group;
use axum::http::StatusCode as S;
use serde_json::{Value as V, json};
use std::{
    fs,
    path::Path,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tokio::{io::AsyncReadExt, process::Command};

#[derive(Default)]
pub(crate) struct Trace(Option<(Instant, u64, u64)>);
fn sample() -> (u64, u64, u64) {
    let proc = fs::read_to_string("/proc/self/status").unwrap_or_default();
    let read = |key: &str| {
        proc.lines()
            .find_map(|l| {
                l.strip_prefix(key)?
                    .split_whitespace()
                    .next()?
                    .parse::<u64>()
                    .ok()
            })
            .unwrap_or(0)
            * 1024
    };
    // SAFETY: glibc returns a by-value snapshot; no borrowed allocator pointers.
    let stats = unsafe { libc::mallinfo2() };
    (
        read("VmRSS:"),
        read("VmHWM:"),
        (stats.uordblks + stats.hblkhd) as u64,
    )
}
impl Trace {
    pub fn run(&mut self, data: &V) -> Result<V, S> {
        let (rss, hwm, heap) = sample();
        let now = Instant::now();
        let expired = self.0.is_some_and(|(until, ..)| until <= now);
        if expired {
            self.0 = None
        }
        Ok(
            match data["action"]
                .as_str()
                .unwrap_or_default()
                .trim()
                .to_lowercase()
                .as_str()
            {
                "start" => {
                    let ttl = data["ttl_s"].as_f64().unwrap_or(600.).clamp(1., 600.);
                    let frames = data["nframe"].as_i64().unwrap_or(5).clamp(1, 16);
                    self.0 = Some((now + Duration::from_secs_f64(ttl), heap, heap));
                    json!({"ok":true,"tracing":true,"nframe":frames,"ttl_s":ttl,"started_at":SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs_f64(),"source":"glibc.mallinfo2"})
                }
                "stop" => json!({"ok":true,"tracing":false,"was_running":self.0.take().is_some()}),
                "snapshot" => {
                    if let Some((end, base, peak)) = &mut self.0 {
                        *peak = heap.max(*peak);
                        json!({"ok":true,"tracing":true,"current_bytes":heap,"peak_bytes":peak,"rss_bytes":rss,"rss_peak_bytes":hwm,"remaining_s":end.duration_since(now).as_secs_f64(),"diffs":[{"file":"glibc.mallinfo2","line":0,"size_bytes":heap,"size_diff_bytes":heap as i64-*base as i64,"count":null,"count_diff":null}]})
                    } else {
                        json!({"ok":false,"tracing":false,"error":if expired{"tracemalloc session expired"}else{"tracemalloc is not running"},"diffs":[]})
                    }
                }
                _ => return Err(S::BAD_REQUEST),
            },
        )
    }
}

// Only regular, expired, explicitly disposable artifacts directly in a private root.
pub(crate) fn cleanup(root: &Path) -> std::io::Result<V> {
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
    let dir = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(root)?;
    let md = dir.metadata()?;
    // SAFETY: geteuid takes no parameters.
    if md.uid() != unsafe { libc::geteuid() } || md.mode() & 0o022 != 0 {
        return Err(std::io::ErrorKind::PermissionDenied.into());
    }
    use std::os::fd::AsRawFd;
    let path = format!("/proc/self/fd/{}", dir.as_raw_fd());
    let (mut n, mut size) = (0, 0u64);
    for entry in fs::read_dir(path)?.take(1024).flatten() {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if !name.starts_with("enc-") || !name.ends_with(".tmp") {
            continue;
        }
        let Ok(meta) = entry.metadata() else { continue };
        if meta.is_file()
            && meta.nlink() == 1
            && meta.uid() == md.uid()
            && meta
                .modified()?
                .elapsed()
                .is_ok_and(|age| age.as_secs() >= 3600)
            && fs::remove_file(entry.path()).is_ok()
        {
            size += meta.len();
            n += 1;
        }
    }
    Ok(
        json!({"ok":true,"files_removed":n,"reclaimed_bytes":size,"reclaimed_mb":(size as f64/1048576.*100.).round()/100.}),
    )
}

#[derive(Clone)]
pub(crate) enum Job {
    Cleanup(std::path::PathBuf),
    Probe(String),
}
fn pressure() -> bool {
    let read = |p| fs::read_to_string(p).ok()?.trim().parse::<u64>().ok();
    read("/sys/fs/cgroup/memory.max")
        .zip(read("/sys/fs/cgroup/memory.current"))
        .is_some_and(|(max, used)| max.saturating_sub(used) < 512 * 1048576)
}
pub(crate) async fn probe(mode: &str, idle: impl Fn() -> bool) -> V {
    static SLOT: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(1);
    let result = |s: &str| json!({"ok":s=="ready","mode":mode,"status":s});
    let Ok(_slot) = SLOT.try_acquire() else {
        return result("busy");
    };
    if !idle() {
        return result("busy");
    }
    if pressure() {
        return result("memory");
    }
    let mut cmd = Command::new("python3");
    cmd.args([
        "-I",
        "bot/utils/nsfw_visual_worker.py",
        "--probe-local",
        "384",
        mode,
    ]);
    let Ok(mut child) = Group::spawn(&mut cmd, Duration::from_secs(25)) else {
        return result("runtime_missing");
    };
    let mut out = vec![];
    let mut stdout = child.stdout.take().unwrap().take(4097);
    let read = stdout.read_to_end(&mut out);
    tokio::pin!(read);
    loop {
        tokio::select! {
        _=&mut read=>break,
        _=tokio::time::sleep(Duration::from_millis(100))=>{
        if !idle()||pressure(){let _=child.finish(true).await;return result(if idle(){"memory"}else{"busy"})}
        }
        }
    }
    if !child.finish(false).await.is_ok_and(|s| s.success()) {
        return result("incomplete");
    }
    if !idle() {
        return result("busy");
    }
    let data = serde_json::from_slice::<V>(&out).unwrap_or_default();
    match data["status"].as_str() {
        Some("runtime_missing") => result("runtime_missing"),
        Some("cache_unavailable") => result("cache_unavailable"),
        _ if data["scores"].as_array().is_some_and(|a| {
            a.len() == 1 && a[0].as_f64().is_some_and(|v| (0.0..=1.0).contains(&v))
        }) =>
        {
            json!({"ok":true,"mode":mode,"status":"ready","cap_mib":384})
        }
        _ => result("incomplete"),
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn trace_lifecycle() {
        let mut t = Trace::default();
        let snap = json!({"action":"snapshot"});
        assert_eq!(t.run(&snap).unwrap()["ok"], false);
        assert_eq!(
            t.run(&json!({"action":"start","ttl_s":999})).unwrap()["ttl_s"],
            600.
        );
        assert!(t.run(&snap).unwrap()["rss_bytes"].as_u64().unwrap() > 0);
        assert_eq!(
            t.run(&json!({"action":"stop"})).unwrap()["was_running"],
            true
        );
        assert!(t.run(&json!({})).is_err());
    }
    #[test]
    fn confined_cleanup() {
        let d = tempfile::tempdir().unwrap();
        for n in ["enc-old.tmp", "journal", "enc-fresh.tmp"] {
            let f = fs::File::create(d.path().join(n)).unwrap();
            f.set_len(25).unwrap();
            if !n.contains("fresh") {
                f.set_modified(UNIX_EPOCH).unwrap();
            }
        }
        std::os::unix::fs::symlink("journal", d.path().join("enc-link.tmp")).unwrap();
        assert_eq!(cleanup(d.path()).unwrap()["reclaimed_bytes"], 25);
        assert_eq!(fs::read_dir(d.path()).unwrap().count(), 3);
    }
    #[tokio::test]
    async fn busy() {
        assert_eq!(probe("balanced", || false).await["status"], "busy");
    }
}
