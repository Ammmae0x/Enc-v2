//! A dropped caller closes the cancellation channel. The independent monitor
//! remains responsible for the entire group, including orphaned grandchildren.
use anyhow::{Result, ensure};
use std::process::{ExitStatus, Stdio};
use tokio::{
    process::{Child, ChildStdin, ChildStdout, Command},
    sync::oneshot,
    task::JoinHandle,
    time::{Duration, Instant, sleep},
};
pub struct Group {
    pub pid: u32,
    pub stdin: Option<ChildStdin>,
    pub stdout: Option<ChildStdout>,
    stop: oneshot::Sender<()>,
    done: JoinHandle<Result<ExitStatus>>,
}
pub fn subreaper() -> Result<()> {
    // SAFETY: prctl accepts integer arguments for this option.
    ensure!(
        unsafe { libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) } == 0,
        "subreaper unavailable"
    );
    Ok(())
}
fn signal(pid: i32, signal: i32) {
    // SAFETY: pid was returned by spawn and is the new process group ID.
    if pid > 1 {
        unsafe {
            libc::kill(-pid, signal);
        }
    }
}
async fn monitor(
    mut child: Child,
    pid: i32,
    limit: Duration,
    stop: oneshot::Receiver<()>,
) -> Result<ExitStatus> {
    let mut status = tokio::select! {r=child.wait()=>r.ok(),_=sleep(limit)=>None,_=stop=>None};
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
        let done = tokio::spawn(monitor(child, pid, limit, rx));
        Ok(Self {
            pid: pid as u32,
            stdin,
            stdout,
            stop,
            done,
        })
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
