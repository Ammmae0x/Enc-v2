//! Disposable bot feasibility probe. No persisted session or external input files.
use grammers_client::{
    Client,
    media::{Document, InputMedia, InputVideo, Media, Uploaded},
};
use grammers_mtsender::{AutoSleep, ConnectionParams, InvocationError, SenderPool};
use grammers_session::{
    storages::MemorySession,
    types::{PeerId, PeerRef},
};
use grammers_tl_types as tl;
use sha2::{Digest, Sha256};
use std::{
    io,
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncRead, ReadBuf},
    time::{sleep, timeout},
};
#[cfg(replay)]
mod replay;

const PART: usize = 512 * 1024;
const MOVIE: &[u8] = include_bytes!("../fixtures/test.mp4");
const IMAGE: &[u8] = include_bytes!("../fixtures/test.jpg");
const MIB: usize = 1 << 20;
type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

struct Fixture {
    offset: usize,
    size: usize,
}
// Fill a valid trailing MP4 free box without materializing the large file.
fn fill(out: &mut [u8], offset: usize, size: usize) {
    let header = ((size - MOVIE.len()) as u32).to_be_bytes();
    out.fill((offset / PART) as u8);
    for (start, data) in [
        (0, MOVIE),
        (MOVIE.len(), header.as_slice()),
        (MOVIE.len() + 4, b"free".as_slice()),
    ] {
        let a = offset.max(start);
        let b = (offset + out.len()).min(start + data.len());
        if b > a {
            out[a - offset..b - offset].copy_from_slice(&data[a - start..b - start]);
        }
    }
}
impl AsyncRead for Fixture {
    fn poll_read(
        mut self: Pin<&mut Self>,
        _: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let n = buf
            .remaining()
            .min(self.size - self.offset)
            .min(PART - self.offset % PART);
        fill(buf.initialize_unfilled_to(n), self.offset, self.size);
        self.offset += n;
        buf.advance(n);
        Poll::Ready(Ok(()))
    }
}
fn expected(size: usize) -> [u8; 32] {
    let mut h = Sha256::new();
    let mut buf = vec![0; PART];
    for offset in (0..size).step_by(PART) {
        let chunk = &mut buf[..PART.min(size - offset)];
        fill(chunk, offset, size);
        h.update(chunk);
    }
    h.finalize().into()
}
fn memory() -> Result<(usize, usize)> {
    let stat = std::fs::read_to_string("/proc/self/status")?;
    let read = |name: &str| -> Result<usize> {
        Ok(stat
            .lines()
            .find_map(|x| x.strip_prefix(name))
            .and_then(|x| x.split_whitespace().next())
            .ok_or("no RSS")?
            .parse()?)
    };
    Ok((read("VmRSS:")?, read("VmHWM:")?))
}
async fn idle(seconds: u64) -> Result<()> {
    let mut peak = memory()?.0;
    for _ in 0..seconds {
        sleep(Duration::from_secs(1)).await;
        peak = peak.max(memory()?.0);
    }
    println!("idle_seconds={seconds} idle_max_kib={peak}");
    if peak > 35 * 1024 {
        return Err("idle RSS gate".into());
    }
    Ok(())
}
fn rate(label: &str, size: usize, start: Instant) -> Result<()> {
    let elapsed = start.elapsed().as_secs_f64();
    let (rss, hwm) = memory()?;
    println!(
        "phase={label} bytes={size} seconds={elapsed:.4} MiB_s={:.3} rss_kib={rss} hwm_kib={hwm}",
        size as f64 / MIB as f64 / elapsed
    );
    Ok(())
}
fn expired(e: &InvocationError) -> bool {
    matches!(e,InvocationError::Rpc(r) if r.code==400 && matches!(r.name.as_str(),"FILE_REFERENCE_EXPIRED"|"FILE_REFERENCE_INVALID"|"FILEREF_UPGRADE_NEEDED"))
}
async fn download(
    c: &Client,
    peer: PeerRef,
    id: i32,
    mut doc: Document,
    size: usize,
) -> Result<()> {
    let start = Instant::now();
    let mut digest = Sha256::new();
    let mut got = 0;
    let mut refreshed = false;
    let mut stream = c.iter_download(&doc);
    loop {
        match stream.next().await {
            Ok(Some(bytes)) => {
                if bytes.is_empty() || bytes.len() > PART || got + bytes.len() > size {
                    return Err("bad part".into());
                }
                got += bytes.len();
                digest.update(bytes);
            }
            Ok(None) => break,
            Err(e) if expired(&e) && !refreshed && got.is_multiple_of(PART) => {
                let msg = c
                    .get_messages_by_id(peer, &[id])
                    .await?
                    .pop()
                    .flatten()
                    .ok_or("missing original")?;
                let Some(Media::Document(new)) = msg.media() else {
                    return Err("missing media".into());
                };
                if msg.peer_id() != peer.id
                    || msg.id() != id
                    || new.id() != doc.id()
                    || new.size() != Some(size)
                {
                    return Err("changed source".into());
                }
                doc = new;
                refreshed = true;
                stream = c.iter_download(&doc).skip_chunks((got / PART) as i32);
            }
            Err(e) => return Err(e.into()),
        }
    }
    rate("download", got, start)?;
    if got != size || <[u8; 32]>::from(digest.finalize()) != expected(size) {
        return Err("integrity".into());
    }
    println!("sha256_match=true reference_refreshed={refreshed}");
    Ok(())
}
async fn jpeg(c: &Client) -> Result<Uploaded> {
    let mut image = IMAGE;
    Ok(c.upload_stream(&mut image, IMAGE.len(), "test.jpg".into())
        .await?)
}
async fn transfers(c: &Client, peer: PeerRef, size: usize) -> Result<()> {
    let start = Instant::now();
    let file = c
        .upload_stream(
            &mut Fixture { offset: 0, size },
            size,
            "synthetic.mp4".into(),
        )
        .await?;
    rate("upload", size, start)?;
    if !matches!(&file.raw,tl::enums::InputFile::Big(f) if f.parts as usize==size.div_ceil(PART)) {
        return Err("bad file".into());
    }
    let Some(Media::Photo(photo)) = c
        .upload_media(
            peer,
            tl::types::InputMediaUploadedPhoto {
                spoiler: false,
                live_photo: false,
                file: jpeg(c).await?.raw,
                stickers: None,
                ttl_seconds: None,
                video: None,
            },
        )
        .await?
    else {
        return Err("no cover".into());
    };
    let cover = photo.to_raw_input_photo();
    let video = InputVideo::new(file)
        .mime_type("video/mp4")
        .size(320, 180)
        .duration(Duration::from_secs(1))
        .supports_streaming(true)
        .thumb(Some(jpeg(c).await?))
        .video_cover(Some(cover.clone()));
    let Some(Media::Document(doc)) = c.upload_media(peer, video).await? else {
        return Err("not uploaded".into());
    };
    // send_album would otherwise discard the cover in Document::to_raw_input_media.
    let mut media = doc.to_raw_input_media();
    media.video_cover = Some(cover);
    let album = c
        .send_album(
            peer,
            vec![
                InputMedia::new()
                    .media(media)
                    .caption("Synthetic transport test"),
                InputMedia::new().photo(jpeg(c).await?),
            ],
        )
        .await?;
    let [Some(first), Some(second)] = album.as_slice() else {
        return Err("incomplete album".into());
    };
    if first.grouped_id().is_none()
        || first.grouped_id() != second.grouped_id()
        || first.id() == second.id()
        || first.peer_id() != peer.id
        || second.peer_id() != peer.id
        || second.photo().is_none()
    {
        return Err("bad grouping".into());
    }
    let Some(Media::Document(sent)) = first.media() else {
        return Err("no video".into());
    };
    let thumb = !sent.thumbs().is_empty();
    let covered = matches!(sent.raw.video_cover, Some(tl::enums::Photo::Photo(_)));
    println!("album_count=2 thumbnail_present={thumb} cover_present={covered}");
    if sent.size() != Some(size) || !thumb || !covered {
        return Err("incomplete video".into());
    }
    download(c, peer, first.id(), sent, size).await
}
struct Config {
    api: i32,
    hash: String,
    token: String,
    chat: i64,
    size: usize,
    seconds: u64,
}
#[cfg(not(replay))]
fn config(arg: &str) -> Result<Config> {
    if arg != "live"
        || std::env::var("ENC_TEST_ALLOW_SEND").as_deref() != Ok("synthetic-album-only")
    {
        return Err("live disabled".into());
    }
    let var = std::env::var;
    Ok(Config {
        api: var("ENC_TEST_API_ID")?.parse()?,
        hash: var("ENC_TEST_API_HASH")?,
        token: var("ENC_TEST_BOT_TOKEN")?,
        chat: var("ENC_TEST_CHAT_ID")?.parse()?,
        size: 32 * MIB + 17,
        seconds: 600,
    })
}
#[cfg(replay)]
fn config(arg: &str) -> Result<Config> {
    let size = match arg {
        "replay" => 32 * MIB + 17,
        "large" => 1900 * MIB + 17,
        _ => return Err("expected replay or large".into()),
    };
    Ok(Config {
        api: 1,
        hash: "fixture".into(),
        token: "123:fixture".into(),
        chat: 456,
        size,
        seconds: 3,
    })
}
fn retry_policy() -> AutoSleep {
    AutoSleep {
        tries: std::num::NonZeroU32::MIN,
        threshold: Duration::from_secs(5),
        io_errors_as_flood_of: None,
    }
}
fn pool(api: i32) -> SenderPool {
    let params = ConnectionParams {
        retry_policy: Box::new(retry_policy()),
        ..Default::default()
    };
    SenderPool::with_configuration(Arc::new(MemorySession::default()), api, params)
}
async fn run() -> Result<()> {
    let arg = std::env::args().nth(1).unwrap_or_default();
    if arg == "idle" {
        let SenderPool {
            runner,
            handle,
            updates: _updates,
        } = pool(1);
        let c = Client::new(handle.clone());
        let task = tokio::spawn(runner.run());
        println!("mode=disconnected");
        idle(10).await?;
        drop(c);
        handle.quit();
        task.await?;
        return Ok(());
    }
    let cfg = config(&arg)?;
    let peer = PeerId::user(cfg.chat)
        .ok_or("private chat required")?
        .to_ambient_ref();
    let SenderPool {
        runner,
        handle,
        updates: _updates,
    } = pool(cfg.api);
    let c = Client::new(handle.clone());
    #[cfg(replay)]
    let task = tokio::spawn(replay::serve(runner, cfg.size));
    #[cfg(not(replay))]
    let task = tokio::spawn(runner.run());
    println!("mode={arg}");
    let result = timeout(Duration::from_secs(1200), async {
        let bot = c.bot_sign_in(&cfg.token, &cfg.hash).await?;
        if !bot.is_bot() || !c.is_authorized().await? {
            return Err("auth failed".into());
        }
        println!("bot_authorized=true");
        idle(cfg.seconds).await?;
        if !c.is_authorized().await? {
            return Err("session lost during idle".into());
        }
        transfers(&c, peer, cfg.size).await
    })
    .await;
    #[cfg(not(replay))]
    let logout = timeout(Duration::from_secs(10), c.sign_out()).await;
    handle.quit();
    timeout(Duration::from_secs(5), task).await??;
    #[cfg(not(replay))]
    logout??;
    result??;
    Ok(())
}
#[tokio::main(flavor = "current_thread")]
async fn main() -> std::process::ExitCode {
    #[cfg(not(replay))]
    std::panic::set_hook(Box::new(|_| eprintln!("probe panic (details withheld)")));
    match run().await {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            if let Some(InvocationError::Rpc(rpc)) = error.downcast_ref::<InvocationError>() {
                eprintln!("probe failed with RPC code {} (details withheld)", rpc.code);
            } else {
                eprintln!("probe failed or live mode disabled (details withheld)");
            }
            std::process::ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use grammers_mtsender::{RetryContext, RetryPolicy};
    use std::{num::NonZeroU32, ops::ControlFlow};

    fn error(code: i32, name: &str) -> InvocationError {
        InvocationError::Rpc(
            tl::types::RpcError {
                error_code: code,
                error_message: name.into(),
            }
            .into(),
        )
    }
    #[test]
    fn only_refresh_reference_errors() {
        for name in [
            "FILE_REFERENCE_EXPIRED",
            "FILE_REFERENCE_1_EXPIRED",
            "FILEREF_UPGRADE_NEEDED",
        ] {
            assert!(expired(&error(400, name)));
        }
        assert!(!expired(&error(400, "CHAT_FORBIDDEN")));
        assert!(!expired(&error(401, "FILE_REFERENCE_EXPIRED")));
    }
    #[test]
    fn flood_backoff_is_bounded() {
        let policy = retry_policy();
        let decision = |attempt, name| {
            policy.should_retry(&RetryContext {
                fail_count: NonZeroU32::new(attempt).unwrap(),
                slept_so_far: Duration::ZERO,
                error: error(420, name),
            })
        };
        assert_eq!(
            decision(1, "FLOOD_WAIT_5"),
            ControlFlow::Continue(Duration::from_secs(5))
        );
        assert_eq!(decision(1, "FLOOD_WAIT_6"), ControlFlow::Break(()));
        assert_eq!(decision(2, "FLOOD_WAIT_1"), ControlFlow::Break(()));
    }
    #[tokio::test]
    async fn generated_stream_is_independent_of_reader_size() {
        use tokio::io::AsyncReadExt;
        let size = 3 * PART + 17;
        let mut file = Fixture { offset: 0, size };
        let mut buf = [0; 1777];
        let mut h = Sha256::new();
        loop {
            let n = file.read(&mut buf).await.unwrap();
            if n == 0 {
                break;
            }
            h.update(&buf[..n]);
        }
        assert_eq!(<[u8; 32]>::from(h.finalize()), expected(size));
    }
    #[test]
    fn no_group_or_channel_destination() {
        assert!(PeerId::user(0).is_none());
        assert!(PeerId::user(-1001234567890).is_none());
    }
}
