//! Owner-only, reply-scoped media operations. No supplied string names a local input.
use crate::interactions::{Item, Source, Tracks, Transfers};
use crate::{
    bot_actions::Actions,
    lifecycle::Render,
    process::Group,
    telegram::{Request, Transport},
};
use anyhow::{Context, Result, ensure};
use grammers_session::types::PeerRef;
use serde_json::{Value, json};
use std::{io::Read, path::Path, time::Duration};
use tokio::process::Command;
static MEDIA: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(1);
const LIMIT: usize = 2_000_000_000;
pub struct Transfer<'a, T> {
    pub registry: &'a Transfers,
    pub transport: &'a T,
    pub peer: PeerRef,
    pub reply: Option<i32>,
}
fn basename(raw: &str) -> Result<&str> {
    ensure!(
        (1..=200).contains(&raw.len())
            && !raw.starts_with(['.', '-'])
            && !raw.contains(['/', char::from(92), ':'])
            && !raw.chars().any(char::is_control)
    );
    Ok(raw)
}
async fn transform(dir: &Path, args: &[&str]) -> Result<()> {
    let mut cmd = Command::new("ffmpeg");
    cmd.current_dir(dir)
        .args([
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,flv,mpegts,mpeg",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-i",
            "input",
        ])
        .args(args);
    ensure!(
        Group::spawn(&mut cmd, Duration::from_secs(300))?
            .finish(false)
            .await?
            .success(),
        "media operation failed"
    );
    Ok(())
}
fn backup(bytes: Vec<u8>) -> Result<Value> {
    if bytes.starts_with(&[31, 139]) {
        let mut decoded = Vec::new();
        flate2::read::GzDecoder::new(bytes.as_slice())
            .take((16 << 20) + 1)
            .read_to_end(&mut decoded)?;
        ensure!(decoded.len() <= 16 << 20);
        Ok(serde_json::from_slice(&decoded)?)
    } else {
        Ok(serde_json::from_slice(&bytes)?)
    }
}
impl<T: Transport> Transfer<'_, T> {
    async fn send(&self, path: &Path) -> Result<i32> {
        let md = path.symlink_metadata()?;
        ensure!(md.is_file() && md.len() > 0 && md.len() <= LIMIT as u64);
        self.transport
            .call(Request::File(self.peer, path.into()))
            .await
    }
    async fn source(&self, path: &Path, limit: usize) -> Result<()> {
        let ticket = self.registry.enter()?;
        self.transport
            .call(Request::Panel(
                self.peer,
                "Downloading".into(),
                vec![("Cancel".into(), format!("cancel_download:{}", ticket.token))],
            ))
            .await?;
        self.transport
            .call(Request::Download {
                stop: ticket.stop.clone(),
                peer: self.peer,
                message: self.reply.context("reply to a document")?,
                destination: path.into(),
                limit,
            })
            .await?;
        ensure!(path.symlink_metadata()?.is_file() && path.metadata()?.len() <= limit as u64);
        Ok(())
    }
    pub async fn remux(&self, tracks: &Tracks) -> Result<()> {
        let _permit = MEDIA.try_acquire()?;
        let tmp = tempfile::tempdir()?;
        self.source(&tmp.path().join("input"), LIMIT).await?;
        let mapping = tracks.mapping()?;
        let mut argv = mapping.split_whitespace().collect::<Vec<_>>();
        argv.extend(["-c", "copy", "remux.mkv"]);
        transform(tmp.path(), &argv).await?;
        self.send(&tmp.path().join("remux.mkv")).await?;
        Ok(())
    }
    pub async fn handle(&self, a: &mut Actions<'_>, h: &str, args: &str) -> Result<bool> {
        if h == "tracks_cmd" && self.reply.is_none() {
            return Ok(false);
        }
        if !matches!(
            h,
            "tracks_cmd"
                | "qexport_cmd"
                | "qimport_cmd"
                | "sample_cmd"
                | "en_download"
                | "en_upload"
                | "en_mux"
                | "norm_cmd"
                | "sheet_cmd"
                | "crftest_cmd"
                | "abtest_cmd"
                | "split_cmd"
                | "compare_cmd"
                | "diff_cmd"
                | "getthumb"
                | "fc_forward"
        ) && !(h == "en_rename" && self.reply.is_some())
        {
            return Ok(false);
        }
        let _permit = match MEDIA.try_acquire() {
            Ok(p) => p,
            Err(_) => {
                let t = self.registry.enter()?;
                self.transport
                    .call(Request::Panel(
                        self.peer,
                        "Waiting for media slot".into(),
                        vec![("Cancel".into(), format!("cancel_turn {}", t.token))],
                    ))
                    .await?;
                tokio::select! {biased; _=t.stop.cancelled()=>return Ok(true),p=MEDIA.acquire()=>p?}
            }
        };
        let tmp = tempfile::tempdir()?;
        let root = tmp.path();
        let input = root.join("input");
        match h {
            "qexport_cmd" => {
                ensure!(
                    self.peer.id.bot_api_dialog_id() == Some(a.owner),
                    "private export only"
                );
                let data = a.api("/api/backup/download", json!({})).await?;
                let path = root.join("queue.json.gz");
                tokio::fs::write(
                    &path,
                    crate::backup::gzip(&data).map_err(|_| anyhow::anyhow!("backup limit"))?,
                )
                .await?;
                self.send(&path).await?;
            }
            "qimport_cmd" => {
                self.source(&input, 8 << 20).await?;
                let bytes = tokio::fs::read(input).await?;
                let file = tokio::task::spawn_blocking(move || backup(bytes)).await??;
                let confirm = args.split_whitespace().any(|t| matches!(t, "-y" | "--yes"));
                let mode = if args.split_whitespace().any(|s| s == "replace") {
                    "replace"
                } else {
                    "merge"
                };
                let result=a.api("/api/backup/restore",json!({"file":file,"mode":mode,"confirm":confirm.to_string(),"dry_run":(!confirm).to_string()})).await?;
                self.transport
                    .call(Request::Text(
                        self.peer,
                        result.to_string().chars().take(1000).collect(),
                    ))
                    .await?;
            }
            "fc_forward" => {
                let target = a
                    .web
                    .lock()
                    .unwrap()
                    .forward_peer
                    .context("missing forward destination")?;
                self.transport
                    .call(Request::Forward {
                        from: self.peer,
                        to: target,
                        message: self.reply.context("reply required")?,
                    })
                    .await?;
            }
            "getthumb" => {
                let value =
                    crate::queue_admin::logical_value(a.db, &a.db.local.current().await?, "thumb")
                        .await
                        .map_err(|_| anyhow::anyhow!("thumbnail unavailable"))?;
                let msg = value["message"]
                    .as_i64()
                    .context("thumbnail not configured")?;
                ensure!(value["chat"] == self.peer.id.bot_api_dialog_id().context("chat")?);
                self.transport
                    .call(Request::Forward {
                        from: self.peer,
                        to: self.peer,
                        message: i32::try_from(msg)?,
                    })
                    .await?;
            }
            "en_upload" | "en_download" if self.reply.is_none() => {
                let url = crate::ingress::parse(args)?;
                let dest = root.join(
                    basename(url.path().rsplit('/').next().unwrap_or_default())
                        .unwrap_or("media.bin"),
                );
                let t = self.registry.enter()?;
                self.transport
                    .call(Request::Panel(
                        self.peer,
                        "Downloading".into(),
                        vec![("Cancel".into(), format!("cancel_download:{}", t.token))],
                    ))
                    .await?;
                tokio::select! {biased; _=t.stop.cancelled()=>return Ok(true),r=crate::ingress::fetch(url.as_str(), &[], &dest, LIMIT as u64)=>{r?;}}
                self.send(&dest).await?;
            }
            _ => {
                self.source(&input, LIMIT).await?;
                let src = Source {
                    chat: self.peer.id.bot_api_dialog_id().context("chat")?,
                    message: self.reply.context("reply")?,
                };
                match h {
                    "tracks_cmd" => {
                        let streams = crate::encode::streams(root).await?;
                        let tracks = Tracks {
                            src,
                            chosen: streams.iter().map(|s| s.0).take(16).collect(),
                            streams,
                            page: 0,
                        };
                        let t = a.admin.ui.add(Item::Tracks(tracks.clone()));
                        self.transport
                            .call(Request::Panel(
                                self.peer,
                                "Select tracks".into(),
                                tracks.buttons(&t),
                            ))
                            .await?;
                    }
                    "crftest_cmd" if args == "est" => {
                        let duration = crate::encode::duration(root).await?;
                        let bytes = input.metadata()?.len();
                        let t = a.admin.ui.add(Item::Estimate(src));
                        let choices = ["fast", "10bit", "skip"]
                            .into_iter()
                            .map(|k| (k.into(), format!("crfe_{t}_{k}")))
                            .collect();
                        self.transport
                            .call(Request::Panel(
                                self.peer,
                                format!(
                                    "{duration:.1}s • {:.0} kbps source",
                                    bytes as f64 * 0.008 / duration
                                ),
                                choices,
                            ))
                            .await?;
                    }
                    "abtest_cmd" if args.is_empty() || args.starts_with("preset ") => {
                        let names = if args.is_empty() {
                            vec!["hevc720_fast", "hevc720_10bit"]
                        } else {
                            args.split_whitespace().skip(1).collect()
                        };
                        ensure!(
                            (2..=4).contains(&names.len())
                                && names.iter().all(|n| a.web.lock().unwrap().has_preset(n))
                        );
                        let mut rows = Vec::new();
                        let mut buttons = Vec::new();
                        for name in names {
                            let start = std::time::Instant::now();
                            let sample =
                                Render::run(root, &json!({"preset":name}), None, true).await?;
                            rows.push(format!(
                                "{name} • {} bytes in {:.2}s",
                                sample.output().metadata()?.len(),
                                start.elapsed().as_secs_f64()
                            ));
                            self.send(&sample.output()).await?;
                            let t = a.admin.ui.add(Item::Compare(name.into()));
                            buttons.push((format!("Use {name}"), format!("flex_ab_{t}")));
                        }
                        self.transport
                            .call(Request::Panel(self.peer, rows.join("\n"), buttons))
                            .await?;
                    }
                    "en_download" | "en_upload" | "en_rename" => {
                        let dest = root.join(if args.is_empty() {
                            "media.mkv"
                        } else {
                            basename(args)?
                        });
                        tokio::fs::rename(input, &dest).await?;
                        self.send(&dest).await?;
                    }
                    "split_cmd" => {
                        let seconds = args.parse::<u32>()?;
                        ensure!((1..=86400).contains(&seconds));
                        let dur = crate::encode::duration(root).await?;
                        ensure!((dur / f64::from(seconds)).ceil() <= 32., "too many parts");
                        transform(
                            root,
                            &[
                                "-map",
                                "0",
                                "-c",
                                "copy",
                                "-f",
                                "segment",
                                "-segment_time",
                                &seconds.to_string(),
                                "-reset_timestamps",
                                "1",
                                "part-%02d.mkv",
                            ],
                        )
                        .await?;
                        for i in 0..32 {
                            let path = root.join(format!("part-{i:02}.mkv"));
                            if !path.exists() {
                                ensure!(i > 0);
                                break;
                            }
                            self.send(&path).await?;
                        }
                    }
                    "en_mux" => {
                        let mut mux = vec!["-c", "copy"];
                        if !args.is_empty() {
                            crate::bot_preferences::mux(args)?;
                            mux.extend(args.split_whitespace())
                        }
                        mux.push("merged.mkv");
                        transform(root, &mux).await?;
                        self.send(&root.join("merged.mkv")).await?;
                    }
                    "sheet_cmd" => {
                        transform(
                            root,
                            &[
                                "-an",
                                "-frames:v",
                                "1",
                                "-vf",
                                "fps=1,scale=240:-2,tile=3x3,format=yuvj420p",
                                "sheet.jpg",
                            ],
                        )
                        .await?;
                        self.send(&root.join("sheet.jpg")).await?;
                    }
                    "compare_cmd" | "diff_cmd" => {
                        let render = Render::run(root, &json!({}), None, true).await?;
                        std::fs::hard_link(render.output(), root.join("encoded.mp4"))?;
                        let effect = if h == "diff_cmd" {
                            "blend=all_mode=difference"
                        } else {
                            "hstack"
                        };
                        let graph =
                            format!("[0:v]scale=480:270[a];[1:v]scale=480:270[b];[a][b]{effect}");
                        transform(
                            root,
                            &[
                                "-protocol_whitelist",
                                "file",
                                "-f",
                                "mov",
                                "-i",
                                "encoded.mp4",
                                "-filter_complex_threads",
                                "1",
                                "-filter_complex",
                                &graph,
                                "-frames:v",
                                "1",
                                "compare.jpg",
                            ],
                        )
                        .await?;
                        self.send(&root.join("compare.jpg")).await?;
                    }
                    _ => {
                        let tests = matches!(h, "crftest_cmd" | "abtest_cmd");
                        let crfs = if tests {
                            if args.is_empty() {
                                vec![22, 26]
                            } else {
                                args.split([',', ' '])
                                    .map(str::parse::<u8>)
                                    .collect::<Result<Vec<_>, _>>()?
                            }
                        } else {
                            vec![24]
                        };
                        ensure!((1..=4).contains(&crfs.len()) && crfs.iter().all(|q| *q <= 51));
                        for crf in crfs {
                            let mut meta = json!({"studio":{"crf":crf}});
                            if h == "norm_cmd" {
                                meta["studio"]["loudness_profile"] =
                                    json!(if args.is_empty() { "streaming" } else { args })
                            }
                            crate::bot_preferences::merge(a.db, &mut meta).await?;
                            let rendered = Render::run(root, &meta, None, h != "norm_cmd").await?;
                            self.send(&rendered.output()).await?;
                        }
                    }
                }
            }
        }
        Ok(true)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reject_paths_and_metadata() {
        for s in ["../x", "file:/data", "-flag", ".env", "/tmp/x"] {
            assert!(basename(s).is_err())
        }
        assert!(backup(b"not JSON".to_vec()).is_err());
        let data = json!({"queue":[]});
        assert_eq!(backup(crate::backup::gzip(&data).unwrap()).unwrap(), data);
    }
    #[tokio::test]
    async fn receive_then_send() -> Result<()> {
        struct Replay;
        impl Transport for Replay {
            async fn call(&self, r: Request) -> Result<i32> {
                match r {
                    Request::Panel(_, _, buttons) => ensure!(!buttons.is_empty()),
                    Request::Download {
                        destination,
                        message,
                        ..
                    } => {
                        ensure!(message == 21);
                        std::fs::write(destination, b"test")?;
                    }
                    Request::File(_, p) => ensure!(std::fs::read(p)? == b"test"),
                    _ => anyhow::bail!("unexpected RPC"),
                }
                Ok(21)
            }
        }
        let x = Transfer {
            registry: &Transfers::default(),
            transport: &Replay,
            peer: grammers_session::types::PeerId::user(1)
                .unwrap()
                .to_ambient_ref(),
            reply: Some(21),
        };
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("item");
        x.source(&path, 4).await?;
        assert_eq!(x.send(&path).await?, 21);
        Ok(())
    }
}
