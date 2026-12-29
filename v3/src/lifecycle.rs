//! One private, disposable work directory per attempt. Never reuse partial outputs.
use crate::{
    delivery::{Coordinator, Destination, Receipt},
    encode,
    media_control::MediaControl,
    telegram::Transport,
};
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use tokio_util::sync::CancellationToken;

pub struct Render {
    directory: tempfile::TempDir,
    pub report: Value,
}
impl Render {
    pub fn output(&self) -> PathBuf {
        self.directory.path().join("output.mp4")
    }
    pub async fn run(
        root: &Path,
        metadata: &Value,
        media: Option<&MediaControl>,
        preview: bool,
    ) -> Result<Self> {
        let directory = tempfile::Builder::new()
            .prefix("enc-render-")
            .tempdir_in(root)?;
        let (mut recipe, mut options) = encode::from_metadata(metadata)?;
        for name in ["input", "logo.png", "subs.srt"] {
            let path = root.join(name);
            if name == "input" || path.exists() {
                ensure!(
                    path.symlink_metadata()?.is_file(),
                    "non-regular media input"
                );
                std::fs::hard_link(path, directory.path().join(name))?;
            }
        }
        if preview {
            let (start, end) = recipe.trim.unwrap_or((0, 10));
            recipe.trim = Some((start, end.min(start.saturating_add(10))));
            recipe.gallery = false;
            options["optional_probe"] = json!(true);
        }
        let report =
            encode::execute_observed(directory.path(), recipe, Some(&options), media).await?;
        Ok(Self { directory, report })
    }
    pub async fn deliver<T: Transport>(
        &self,
        coordinator: &Coordinator<'_, T>,
        job: &str,
        targets: &[Destination<'_>],
        cancel: &CancellationToken,
    ) -> Result<Vec<Receipt>> {
        let outcomes = coordinator
            .send_receipts(job, &self.output(), targets, cancel)
            .await?;
        // Every target has settled independently, including a successful sibling.
        outcomes.into_iter().collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{process::Group, session::BotSession, telegram::Request};
    use std::time::Duration;
    #[tokio::test]
    async fn preview_apply_and_send() -> Result<()> {
        let root = tempfile::tempdir()?;
        let mut cmd = tokio::process::Command::new("ffmpeg");
        cmd.args([
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=160x96:rate=24",
            "-t",
            "1",
            "-threads",
            "1",
            "-c:v",
            "libx264",
            "-f",
            "mp4",
        ])
        .arg(root.path().join("input"));
        ensure!(
            Group::spawn(&mut cmd, Duration::from_secs(10))?
                .finish(false)
                .await?
                .success()
        );
        let meta = json!({"trim_from":0,"trim_to":1,"studio":{"height":64,"crf":27}});
        let draft = Render::run(root.path(), &meta, None, true).await?;
        let draft_file = draft.output();
        ensure!(draft_file.is_file());
        drop(draft);
        ensure!(!draft_file.exists());
        let final_media = Render::run(root.path(), &meta, None, false).await?;
        struct Capture;
        impl Transport for Capture {
            async fn call(&self, r: Request) -> Result<i32> {
                let Request::File(_, path) = r else {
                    anyhow::bail!("wrong target")
                };
                ensure!(path.metadata()?.len() > 0);
                Ok(25)
            }
        }
        let store = BotSession::open(&root.path().join("session")).await?;
        let coordinator = Coordinator {
            store: &store,
            transport: &Capture,
        };
        let target = Destination::Telegram(
            grammers_session::types::PeerId::user(100)
                .unwrap()
                .to_ambient_ref(),
        );
        let receipts = final_media
            .deliver(&coordinator, "job", &[target], &CancellationToken::new())
            .await?;
        assert_eq!(receipts, [Receipt::Telegram { message: 25 }]);
        Ok(())
    }
}
