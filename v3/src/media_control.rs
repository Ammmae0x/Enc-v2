use crate::process::{Control, Group, ProcessAction};
use anyhow::{Context, Result, ensure};
use axum::{
    http::StatusCode as S,
    response::{IntoResponse, Response},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    fs::Metadata,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{io::AsyncReadExt, process::Command, sync::Semaphore};

#[derive(Clone)]
struct Attempt {
    job: Option<String>,
    id: String,
    workspace: PathBuf,
    group: Control,
    processed: f64,
    defer_until: std::time::Instant,
    offset: f64,
}

#[derive(Clone)]
struct Pair {
    id: String,
    workspace: PathBuf,
    duration: f64,
    offset: f64,
}
#[derive(Default)]
struct Inner {
    active: Option<Attempt>,
    completed: Option<Pair>,
}

#[derive(Clone)]
pub struct MediaControl {
    job: Option<String>,
    state: Arc<Mutex<Inner>>,
    frame_slot: Arc<Semaphore>,
}

impl Default for MediaControl {
    fn default() -> Self {
        Self {
            job: None,
            state: Default::default(),
            frame_slot: Arc::new(Semaphore::new(1)),
        }
    }
}

pub struct Registration {
    media: MediaControl,
    id: String,
}

impl Registration {
    pub fn progress(&self, seconds: f64) {
        if let Some(active) = self
            .media
            .state
            .lock()
            .unwrap()
            .active
            .as_mut()
            .filter(|a| a.id == self.id)
        {
            active.processed = seconds;
        }
    }
}
impl Drop for Registration {
    fn drop(&mut self) {
        let mut state = self.media.state.lock().unwrap();
        if state.active.as_ref().is_some_and(|a| a.id == self.id) {
            state.active = None;
        }
    }
}

impl MediaControl {
    pub fn for_job(&self, key: String) -> Self {
        Self {
            job: Some(key),
            ..self.clone()
        }
    }
    pub async fn cancel_owned(&self, job: &str, data: &Value) -> Result<(), S> {
        if data["confirm"] != true
            || data.get("requeue").is_some_and(|v| !v.is_boolean())
            || data.get("id").is_some_and(|v| !v.is_string())
        {
            return Err(S::BAD_REQUEST);
        }
        let a = self.active(data["id"].as_str()).map_err(|_| S::CONFLICT)?;
        if a.job.as_deref() != Some(job) || !a.group.send(ProcessAction::Cancel).await {
            return Err(S::CONFLICT);
        }
        Ok(())
    }
    pub fn register(
        &self,
        workspace: &Path,
        control: Control,
        offset: f64,
    ) -> Result<Registration> {
        let mut state = self.state.lock().unwrap();
        ensure!(state.active.is_none(), "encoder already registered");
        let id = format!("{:032x}", rand::random::<u128>());
        state.active = Some(Attempt {
            job: self.job.clone(),
            id: id.clone(),
            workspace: workspace.canonicalize()?,
            group: control,
            processed: 0.,
            defer_until: std::time::Instant::now(),
            offset,
        });
        Ok(Registration {
            media: self.clone(),
            id,
        })
    }

    pub fn completed(&self, workspace: &Path, duration: f64, offset: f64) -> Result<()> {
        ensure!(duration.is_finite() && duration > 0.);
        let workspace = workspace.canonicalize()?;
        self.state.lock().unwrap().completed = Some(Pair {
            id: format!("{:032x}", rand::random::<u128>()),
            workspace,
            duration,
            offset,
        });
        Ok(())
    }

    fn active(&self, id: Option<&str>) -> Result<Attempt, S> {
        let state = self.state.lock().unwrap();
        if id.is_some() && state.active.as_ref().map(|a| a.id.as_str()) != id {
            return Err(S::CONFLICT);
        }
        state.active.clone().ok_or(S::NOT_FOUND)
    }

    pub fn wait_longer(&self, id: &str) -> Result<()> {
        let mut state = self.state.lock().unwrap();
        let a = state
            .active
            .as_mut()
            .filter(|a| a.id == id)
            .context("expired attempt")?;
        a.defer_until = std::time::Instant::now() + Duration::from_secs(300);
        Ok(())
    }
    pub fn watchdog_due(&self) -> bool {
        self.state
            .lock()
            .unwrap()
            .active
            .as_ref()
            .is_some_and(|a| a.defer_until <= std::time::Instant::now())
    }
    pub fn identify(&self) -> Value {
        json!(
            self.state
                .lock()
                .unwrap()
                .active
                .as_ref()
                .map(|a| a.id.as_str())
        )
    }

    pub async fn change(&self, action: &str, data: &Value) -> Result<Value, S> {
        if action == "cancel" {
            if data["confirm"] != true || data.get("requeue").is_some_and(|v| !v.is_boolean()) {
                return Err(S::BAD_REQUEST);
            }
            // Queue cancellation/requeue ownership belongs to the durable actor.
            return Err(S::CONFLICT);
        }
        if data.get("id").is_some_and(|v| !v.is_string()) {
            return Err(S::CONFLICT);
        }
        let active = self.active(data["id"].as_str()).map_err(|_| S::CONFLICT)?;
        let effect = match action {
            "pause" => ProcessAction::Pause,
            "resume" => ProcessAction::Resume,
            _ => return Err(S::NOT_FOUND),
        };
        if !active.group.send(effect).await {
            return Err(S::CONFLICT);
        }
        Ok(json!({"ok":true,"action":action}))
    }

    pub async fn preview(&self, query: &BTreeMap<String, String>) -> Result<Response, S> {
        let _permit = self
            .frame_slot
            .try_acquire()
            .map_err(|_| S::SERVICE_UNAVAILABLE)?;
        let attempt = self.active(query.get("preview_id").map(String::as_str))?;
        let path = attempt.workspace.join("input");
        let stamp = fingerprint(&path).ok_or(S::NOT_FOUND)?;
        let seconds = attempt.processed.max(0.).floor() + attempt.offset;
        let image = frame(&path, seconds).await?;
        self.active(Some(&attempt.id))?;
        if fingerprint(&path) != Some(stamp) {
            return Err(S::CONFLICT);
        }
        Ok((
            [
                ("content-type", "image/jpeg"),
                ("x-frame-seconds", &seconds.to_string()),
            ],
            image,
        )
            .into_response())
    }

    pub async fn compare(&self, query: &BTreeMap<String, String>) -> Result<Value, S> {
        let _permit = self
            .frame_slot
            .try_acquire()
            .map_err(|_| S::SERVICE_UNAVAILABLE)?;
        let live = query.get("live").is_some_and(|v| v == "1") || query.contains_key("preview_id");
        // An in-progress MP4 is not necessarily decodable. Publish the finished
        // pair only after the encoder reports a valid duration.
        if live {
            self.active(query.get("preview_id").map(String::as_str))?;
            return Err(S::NOT_FOUND);
        }
        let pair = self
            .state
            .lock()
            .unwrap()
            .completed
            .clone()
            .ok_or(S::NOT_FOUND)?;
        let paths = [
            pair.workspace.join("input"),
            pair.workspace.join("output.mp4"),
        ];
        let before = paths.each_ref().map(|path| fingerprint(path));
        if before.contains(&None) {
            return Err(S::NOT_FOUND);
        }
        let seconds = pair.duration / 2.;
        let source = frame(&paths[0], seconds + pair.offset).await?;
        let output = frame(&paths[1], seconds).await?;
        if paths.each_ref().map(|path| fingerprint(path)) != before
            || self
                .state
                .lock()
                .unwrap()
                .completed
                .as_ref()
                .is_none_or(|p| p.id != pair.id)
        {
            return Err(S::CONFLICT);
        }
        Ok(
            json!({"before":format!("data:image/jpeg;base64,{}",STANDARD.encode(source)),
            "after":format!("data:image/jpeg;base64,{}",STANDARD.encode(output))}),
        )
    }
}

fn fingerprint(path: &Path) -> Option<(u64, u64, u64, i64, i64)> {
    let meta: Metadata = path.symlink_metadata().ok()?;
    meta.is_file().then(|| {
        (
            meta.dev(),
            meta.ino(),
            meta.len(),
            meta.mtime(),
            meta.mtime_nsec(),
        )
    })
}

async fn frame(path: &Path, seconds: f64) -> Result<Vec<u8>, S> {
    if !seconds.is_finite() || seconds < 0. || fingerprint(path).is_none() {
        return Err(S::NOT_FOUND);
    }
    let mut command = Command::new("ffmpeg");
    command
        .args([
            "-v",
            "error",
            "-nostdin",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,flv,mpegts,mpeg",
            "-threads",
            "1",
            "-ss",
            &format!("{seconds:.3}"),
            "-i",
        ])
        .arg(path)
        .args([
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            "1",
            "-filter_threads",
            "1",
            "-vf",
            "scale=480:-2",
            "-q:v",
            "5",
            "-threads",
            "1",
            "-c:v",
            "mjpeg",
            "-f",
            "image2pipe",
            "pipe:1",
        ]);
    let mut proc =
        Group::spawn(&mut command, Duration::from_secs(4)).map_err(|_| S::SERVICE_UNAVAILABLE)?;
    drop(proc.stdin.take());
    let mut image = Vec::new();
    let read = proc
        .stdout
        .take()
        .ok_or(S::SERVICE_UNAVAILABLE)?
        .take(262145)
        .read_to_end(&mut image)
        .await;
    let status = proc
        .finish(read.is_err() || image.len() > 262144)
        .await
        .map_err(|_| S::SERVICE_UNAVAILABLE)?;
    if !status.success() || !image.starts_with(&[0xff, 0xd8, 0xff]) || image.len() > 262144 {
        return Err(S::NOT_FOUND);
    }
    Ok(image)
}

#[tokio::test]
async fn controls_only_the_current_registered_process_group() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let mut command = Command::new("/bin/sleep");
    command.arg("60");
    let group = Group::spawn(&mut command, Duration::from_secs(60))?;
    let control = group.control();
    let media = MediaControl::default();
    let registration = media.register(dir.path(), control.clone(), 0.)?;
    assert_eq!(
        media.change("pause", &json!({"id":"stale"})).await,
        Err(S::CONFLICT)
    );
    let id = media.identify();
    assert_eq!(
        media.change("pause", &json!({"id":id})).await.unwrap()["action"],
        "pause"
    );
    assert!(media.change("resume", &json!({"id":id})).await.is_ok());
    assert!(control.send(ProcessAction::Cancel).await);
    assert!(!group.finish(false).await?.success());
    drop(registration);
    assert_eq!(media.identify(), Value::Null);
    Ok(())
}

#[cfg(test)]
mod ownership_tests {
    use super::*;
    #[tokio::test]
    async fn cancellation_requires_the_same_attempt_and_queue_owner() -> Result<()> {
        let d = tempfile::tempdir()?;
        let media = MediaControl::default();
        let child = Group::spawn(Command::new("sleep").arg("20"), Duration::from_secs(25))?;
        let _guard = media
            .for_job("queue-a".into())
            .register(d.path(), child.control(), 0.)?;
        let request = json!({"id":media.identify(),"confirm":true,"requeue":true});
        assert_eq!(
            media.cancel_owned("queue-b", &request).await,
            Err(S::CONFLICT)
        );
        assert_eq!(
            media
                .cancel_owned("queue-a", &json!({"id":"old","confirm":true}))
                .await,
            Err(S::CONFLICT)
        );
        assert!(media.cancel_owned("queue-a", &request).await.is_ok());
        assert!(!child.finish(false).await?.success());
        Ok(())
    }
}
