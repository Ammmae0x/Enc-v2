//! A dropped caller closes the cancellation channel. The independent monitor
//! remains responsible for the entire group, including orphaned grandchildren.
use anyhow::{Result, ensure};
use std::process::{ExitStatus, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use tokio::{
    process::{Child, ChildStdin, ChildStdout, Command},
    sync::{mpsc, oneshot},
    task::JoinHandle,
    time::{Duration, Instant, sleep},
};
static ACTIVE: AtomicUsize = AtomicUsize::new(0);
pub async fn drain() {
    while ACTIVE.load(Ordering::Acquire) != 0 {
        sleep(Duration::from_millis(20)).await;
    }
}
pub struct Group {
    pub pid: u32,
    pub stdin: Option<ChildStdin>,
    pub stdout: Option<ChildStdout>,
    stop: oneshot::Sender<()>,
    control: Control,
    done: JoinHandle<Result<ExitStatus>>,
}
#[derive(Clone, Copy)]
pub enum ProcessAction {
    Pause,
    Resume,
    Cancel,
}

#[derive(Clone)]
pub struct Control(mpsc::Sender<(ProcessAction, oneshot::Sender<bool>)>);
impl Control {
    pub async fn send(&self, action: ProcessAction) -> bool {
        let (reply, result) = oneshot::channel();
        self.0.try_send((action, reply)).is_ok() && result.await.unwrap_or(false)
    }
}
pub fn subreaper() -> Result<()> {
    // SAFETY: prctl accepts integer arguments for this option.
    ensure!(
        unsafe { libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) } == 0,
        "subreaper unavailable"
    );
    Ok(())
}
fn signal(pid: i32, signal: i32) -> bool {
    // SAFETY: pid was returned by spawn and is the new process group ID.
    pid > 1 && unsafe { libc::kill(-pid, signal) == 0 }
}
async fn monitor(
    mut child: Child,
    pid: i32,
    limit: Duration,
    mut stop: oneshot::Receiver<()>,
    mut control: mpsc::Receiver<(ProcessAction, oneshot::Sender<bool>)>,
) -> Result<ExitStatus> {
    let deadline = sleep(limit);
    tokio::pin!(deadline);
    let mut cancel_reply = None;
    let mut paused = false;
    let mut status = loop {
        tokio::select! {
            biased;
            result=child.wait()=>break result.ok(),
            _=&mut deadline=>break None,
            _=&mut stop=>break None,
            Some((action,reply))=control.recv()=>{
                if matches!(action,ProcessAction::Cancel) {
                    cancel_reply=Some(reply);
                    break None
                }
                let success=match action {
                    ProcessAction::Pause if !paused=>signal(pid,libc::SIGSTOP),
                    ProcessAction::Resume if paused=>signal(pid,libc::SIGCONT),
                    _=>false
                };
                if success {paused=matches!(action,ProcessAction::Pause);}
                let _=reply.send(success);
            }
        }
    };
    drop(control);
    if paused && status.is_none() {
        signal(pid, libc::SIGCONT);
    }
    signal(pid, libc::SIGTERM);
    let end = Instant::now() + Duration::from_millis(750);
    let mut escalated = false;
    loop {
        if status.is_none() {
            status = child.try_wait()?
        }
        if let Some(s) = status {
            // SAFETY: Wait only for exited children of this group. No status pointer.
            let n = unsafe { libc::waitpid(-pid, std::ptr::null_mut(), libc::WNOHANG) };
            if n > 0 {
                continue;
            }
            if n < 0 && std::io::Error::last_os_error().raw_os_error() == Some(libc::ECHILD) {
                if let Some(reply) = cancel_reply {
                    let _ = reply.send(true);
                }
                return Ok(s);
            }
        }
        if !escalated && Instant::now() >= end {
            signal(pid, libc::SIGKILL);
            if status.is_none() {
                status = Some(child.wait().await?)
            }
            escalated = true;
        }
        sleep(Duration::from_millis(10)).await;
    }
}
impl Group {
    pub fn spawn(cmd: &mut Command, limit: Duration) -> Result<Self> {
        subreaper()?;
        let mut child = cmd
            .process_group(0)
            .env_clear()
            // Fedora puts our pinned FFmpeg binaries outside execvp's default path.
            .env("PATH", "/usr/local/bin:/usr/bin:/bin")
            .env("LANG", "C.UTF-8")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()?;
        let pid = child.id().unwrap() as i32;
        let stdin = child.stdin.take();
        let stdout = child.stdout.take();
        let (stop, rx) = oneshot::channel();
        let (control, actions) = mpsc::channel(4);
        ACTIVE.fetch_add(1, Ordering::Release);
        let done = tokio::spawn(async move {
            let result = monitor(child, pid, limit, rx, actions).await;
            ACTIVE.fetch_sub(1, Ordering::Release);
            result
        });
        Ok(Self {
            pid: pid as u32,
            stdin,
            stdout,
            stop,
            control: Control(control),
            done,
        })
    }
    pub fn control(&self) -> Control {
        self.control.clone()
    }
    pub async fn finish(self, cancel: bool) -> Result<ExitStatus> {
        drop(self.stdin);
        drop(self.stdout);
        if cancel {
            let _ = self.stop.send(());
        }
        self.done.await?
    }
}

#[tokio::test]
async fn child_path_includes_image_binaries_without_inheriting_secrets() -> Result<()> {
    use tokio::io::AsyncReadExt;
    let mut cmd = Command::new("/usr/bin/printenv");
    cmd.env("ENC_PRIVATE_FIXTURE", "must-not-pass")
        .args(["PATH", "ENC_PRIVATE_FIXTURE"]);
    let mut child = Group::spawn(&mut cmd, Duration::from_secs(5))?;
    let mut data = String::new();
    child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut data)
        .await?;
    ensure!(!child.finish(false).await?.success());
    ensure!(data.trim() == "/usr/local/bin:/usr/bin:/bin");
    Ok(())
}
