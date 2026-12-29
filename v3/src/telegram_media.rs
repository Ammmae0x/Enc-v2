use anyhow::{Context, Result, bail, ensure};
use grammers_client::{
    Client,
    media::{Document, InputMedia, InputVideo, Media, Uploaded},
};
use grammers_mtsender::InvocationError;
use grammers_session::types::PeerRef;
use grammers_tl_types::{
    enums::InputPhoto,
    types::{InputMediaDocument, InputMediaUploadedPhoto},
};
use tokio::io::{AsyncWrite, AsyncWriteExt};

const PART: usize = 512 * 1024;

pub fn album_document(doc: &Document, cover: InputPhoto) -> InputMediaDocument {
    let mut media = doc.to_raw_input_media();
    media.video_cover = Some(cover);
    media
}

pub async fn upload_cover(
    client: &Client,
    peer: PeerRef,
    uploaded: Uploaded,
) -> Result<InputPhoto> {
    let photo = client
        .upload_media(
            peer,
            InputMediaUploadedPhoto {
                spoiler: false,
                live_photo: false,
                file: uploaded.raw,
                stickers: None,
                ttl_seconds: None,
                video: None,
            },
        )
        .await
        .map_err(|_| anyhow::anyhow!("cover upload failed"))?;
    match photo {
        Some(Media::Photo(photo)) => Ok(photo.to_raw_input_photo()),
        _ => bail!("missing cover receipt"),
    }
}

pub async fn send_video_album(
    client: &Client,
    peer: PeerRef,
    video: InputVideo,
    cover: InputPhoto,
    photo: Uploaded,
    caption: &str,
) -> Result<(i32, Document)> {
    let video = video.video_cover(Some(cover.clone()));
    let upload = client
        .upload_media(peer, video)
        .await
        .map_err(|_| anyhow::anyhow!("video upload failed"))?;
    let Some(Media::Document(document)) = upload else {
        bail!("missing video receipt")
    };
    let album = client
        .send_album(
            peer,
            vec![
                InputMedia::new()
                    .media(album_document(&document, cover))
                    .caption(caption),
                InputMedia::new().photo(photo),
            ],
        )
        .await
        .map_err(|_| anyhow::anyhow!("album send failed or receipt uncertain"))?;
    let [Some(video), Some(photo)] = album.as_slice() else {
        bail!("incomplete album receipt")
    };
    ensure!(video.peer_id() == peer.id && photo.peer_id() == peer.id && video.id() != photo.id());
    ensure!(
        video.grouped_id().is_some()
            && video.grouped_id() == photo.grouped_id()
            && photo.photo().is_some()
    );
    let Some(Media::Document(sent)) = video.media() else {
        bail!("missing sent video")
    };
    ensure!(
        sent.id() == document.id()
            && sent.size() == document.size()
            && matches!(
                sent.raw.video_cover,
                Some(grammers_tl_types::enums::Photo::Photo(_))
            )
    );
    Ok((video.id(), sent))
}

fn expired(error: &InvocationError) -> bool {
    matches!(error, InvocationError::Rpc(r) if r.code == 400 &&
        matches!(r.name.as_str(), "FILE_REFERENCE_EXPIRED" | "FILE_REFERENCE_INVALID" |
            "FILEREF_UPGRADE_NEEDED"))
}

pub async fn download(
    client: &Client,
    peer: PeerRef,
    message_id: i32,
    document: Document,
    limit: usize,
    output: &mut (impl AsyncWrite + Unpin),
) -> Result<usize> {
    let size = document
        .size()
        .filter(|size| *size <= limit)
        .context("size limit")?;
    download_range(client, peer, message_id, document, 0, size, output).await
}

pub async fn download_range(
    client: &Client,
    peer: PeerRef,
    message_id: i32,
    mut document: Document,
    start: usize,
    end: usize,
    output: &mut (impl AsyncWrite + Unpin),
) -> Result<usize> {
    let size = document.size().context("size unavailable")?;
    ensure!(start <= end && end <= size, "invalid range");
    let document_id = document.id();
    let mut position = start / PART * PART;
    let mut stream = client
        .iter_download(&document)
        .chunk_size(PART as i32)
        .skip_chunks(i32::try_from(position / PART)?);
    let mut written = 0;
    let mut refreshed = false;
    while position < end {
        match stream.next().await {
            Ok(Some(bytes)) => {
                ensure!(
                    !bytes.is_empty() && bytes.len() <= PART && bytes.len() <= size - position,
                    "unexpected Telegram part length"
                );
                let first = start.saturating_sub(position);
                let last = (end - position).min(bytes.len());
                ensure!(first <= last, "short document part");
                output.write_all(&bytes[first..last]).await?;
                written += last - first;
                position += bytes.len();
            }
            Ok(None) => break,
            Err(error) if expired(&error) && !refreshed && position.is_multiple_of(PART) => {
                let current = source_document(client, peer, message_id).await?;
                ensure!(
                    current.id() == document_id && current.size() == Some(size),
                    "source changed"
                );
                document = current;
                refreshed = true;
                stream = client
                    .iter_download(&document)
                    .chunk_size(PART as i32)
                    .skip_chunks(i32::try_from(position / PART)?);
            }
            Err(_) => bail!("Telegram download failed"),
        }
    }
    ensure!(written == end - start, "incomplete Telegram document");
    output.flush().await?;
    Ok(written)
}

pub(crate) async fn source_document(
    client: &Client,
    peer: PeerRef,
    message_id: i32,
) -> Result<Document> {
    let message = client
        .get_messages_by_id(peer, &[message_id])
        .await
        .ok()
        .and_then(|mut messages| messages.pop().flatten())
        .context("source message unavailable")?;
    ensure!(message.id() == message_id && message.peer_id() == peer.id);
    match message.media() {
        Some(Media::Document(document)) => Ok(document),
        _ => bail!("source no longer contains a document"),
    }
}

pub(crate) fn range(header: Option<&str>, size: usize) -> Result<(usize, usize, bool)> {
    let Some(raw) = header
        .and_then(|h| h.strip_prefix("bytes="))
        .filter(|h| !h.contains(','))
    else {
        return Ok((0, size, false));
    };
    let (from, to) = raw.split_once('-').context("invalid byte range")?;
    let (begin, end) = if from.is_empty() {
        let suffix = to.parse::<usize>()?;
        (size.saturating_sub(suffix), size)
    } else {
        let from = from.parse::<usize>()?;
        let end = if to.is_empty() {
            size
        } else {
            to.parse::<usize>()?.saturating_add(1).min(size)
        };
        (from, end)
    };
    ensure!(begin < end, "unsatisfiable byte range");
    Ok((begin, end, true))
}

#[test]
fn byte_ranges_bound_offsets() {
    assert_eq!(range(Some("bytes=2-4"), 10).unwrap(), (2, 5, true));
    assert_eq!(range(Some("bytes=-3"), 10).unwrap(), (7, 10, true));
    assert_eq!(range(Some("bytes=8-999"), 10).unwrap(), (8, 10, true));
    assert_eq!(range(Some("bytes=1-2,4-5"), 10).unwrap(), (0, 10, false));
    assert!(range(Some("bytes=-0"), 10).is_err());
}
