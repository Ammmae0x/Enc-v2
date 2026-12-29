//! Replay-only Telegram endpoint. This module cannot be built into the stock client.
use super::*;
use grammers_mtsender::SenderPoolRunner;
use tl::{Deserializable, Identifiable, Serializable, enums as e, functions as f, types as t};

fn err(code: i32, name: &str) -> InvocationError {
    InvocationError::Rpc(
        t::RpcError {
            error_code: code,
            error_message: name.into(),
        }
        .into(),
    )
}
fn authorization() -> Vec<u8> {
    // Minimal layer-specific self bot, with access hash and bot info version.
    let mut raw = t::User::CONSTRUCTOR_ID.to_bytes();
    raw.extend((1u32 | 1 << 10 | 1 << 14).to_bytes());
    raw.extend(0u32.to_bytes());
    raw.extend(123i64.to_bytes());
    raw.extend(10i64.to_bytes());
    raw.extend(1i32.to_bytes());
    let user = e::User::from_bytes(&raw).unwrap();
    e::auth::Authorization::from(t::auth::Authorization {
        setup_password_required: false,
        otherwise_relogin_days: None,
        tmp_sessions: None,
        future_auth_token: None,
        user,
    })
    .to_bytes()
}
fn photo() -> e::Photo {
    t::Photo {
        has_stickers: false,
        id: 55,
        access_hash: 12,
        file_reference: vec![1],
        date: 1,
        sizes: vec![],
        video_sizes: None,
        dc_id: 4,
    }
    .into()
}
fn image() -> e::MessageMedia {
    t::MessageMediaPhoto {
        spoiler: false,
        live_photo: false,
        photo: Some(photo()),
        ttl_seconds: None,
        video: None,
    }
    .into()
}
fn movie(size: usize, fresh: bool) -> e::MessageMedia {
    let doc = t::Document {
        id: 99,
        access_hash: 10,
        file_reference: vec![u8::from(fresh)],
        date: 1,
        mime_type: "video/mp4".into(),
        size: size as i64,
        thumbs: Some(vec![
            t::PhotoSize {
                r#type: "m".into(),
                w: 320,
                h: 180,
                size: IMAGE.len() as i32,
            }
            .into(),
        ]),
        video_thumbs: None,
        dc_id: if fresh { 5 } else { 4 },
        attributes: vec![],
    };
    t::MessageMediaDocument {
        nopremium: false,
        spoiler: false,
        video: true,
        round: false,
        voice: false,
        document: Some(doc.into()),
        alt_documents: None,
        video_cover: Some(photo()),
        video_timestamp: None,
        ttl_seconds: None,
    }
    .into()
}
fn message(id: i32, media: e::MessageMedia) -> e::Message {
    let mut raw = t::Message::CONSTRUCTOR_ID.to_bytes();
    raw.extend(((1u32 << 1) | (1 << 9) | (1 << 17)).to_bytes()); // outgoing, media, grouped
    raw.extend(0u32.to_bytes());
    raw.extend(id.to_bytes());
    raw.extend(e::Peer::from(t::PeerUser { user_id: 456 }).to_bytes());
    raw.extend(1i32.to_bytes());
    raw.extend(String::new().to_bytes());
    raw.extend(media.to_bytes());
    raw.extend(72i64.to_bytes());
    e::Message::from_bytes(&raw).unwrap()
}
fn album(req: f::messages::SendMultiMedia, size: usize) -> Vec<u8> {
    assert_eq!(req.multi_media.len(), 2);
    let mut updates = vec![];
    for (i, e::InputSingleMedia::Media(item)) in req.multi_media.into_iter().enumerate() {
        let id = 10 + i as i32;
        let media = match item.media {
            e::InputMedia::Document(d) if i == 0 => {
                assert!(matches!(d.video_cover,Some(e::InputPhoto::Photo(p)) if p.id==55));
                movie(size, false)
            }
            e::InputMedia::Photo(_) if i == 1 => image(),
            _ => panic!("unexpected album"),
        };
        updates.push(
            t::UpdateMessageId {
                id,
                random_id: item.random_id,
            }
            .into(),
        );
        updates.push(
            t::UpdateNewMessage {
                message: message(id, media),
                pts: id,
                pts_count: 1,
            }
            .into(),
        );
    }
    updates.reverse(); // Require matching by random ID, never arrival order.
    e::Updates::from(t::Updates {
        updates,
        users: vec![],
        chats: vec![],
        date: 1,
        seq: 1,
    })
    .to_bytes()
}
pub async fn serve(runner: SenderPoolRunner, size: usize) {
    let mut signed = false;
    let mut wait = None;
    let mut uploaded = vec![false; size.div_ceil(PART)];
    let mut migrated = false;
    let mut refreshed = false;
    let mut pos = 0;
    let mut photos = 0;
    runner
        .run_fixture(|dc, raw| {
            let ctor = u32::from_le_bytes(raw[..4].try_into().unwrap());
            let b = &raw[4..];
            if ctor != f::auth::ImportBotAuthorization::CONSTRUCTOR_ID {
                assert!(signed)
            }
            match ctor {
                f::auth::ImportBotAuthorization::CONSTRUCTOR_ID => {
                    let auth = f::auth::ImportBotAuthorization::from_bytes(b).unwrap();
                    assert_eq!(auth.bot_auth_token, "123:fixture");
                    if dc == 2 {
                        return Err(err(303, "USER_MIGRATE_4"));
                    }
                    assert_eq!(dc, 4);
                    signed = true;
                    Ok(authorization())
                }
                f::updates::GetState::CONSTRUCTOR_ID => {
                    assert_eq!(dc, 4);
                    Ok(e::updates::State::from(t::updates::State {
                        pts: 1,
                        qts: 1,
                        date: 1,
                        seq: 1,
                        unread_count: 0,
                    })
                    .to_bytes())
                }
                f::upload::SaveBigFilePart::CONSTRUCTOR_ID => {
                    let p = f::upload::SaveBigFilePart::from_bytes(b).unwrap();
                    assert_eq!(p.file_total_parts as usize, uploaded.len());
                    let idx = p.file_part as usize;
                    assert!(!uploaded[idx]);
                    let mut check = vec![0; PART.min(size - idx * PART)];
                    fill(&mut check, idx * PART, size);
                    assert!(check == p.bytes);
                    uploaded[idx] = true;
                    Ok(true.to_bytes())
                }
                f::upload::SaveFilePart::CONSTRUCTOR_ID => {
                    let p = f::upload::SaveFilePart::from_bytes(b).unwrap();
                    assert!(p.bytes == IMAGE);
                    if let Some(t) = wait {
                        assert!(Instant::now().duration_since(t) >= Duration::from_secs(1))
                    } else {
                        wait = Some(Instant::now());
                        return Err(err(420, "FLOOD_WAIT_1"));
                    }
                    photos += 1;
                    Ok(true.to_bytes())
                }
                f::messages::UploadMedia::CONSTRUCTOR_ID => {
                    let req = f::messages::UploadMedia::from_bytes(b).unwrap();
                    match req.media {
                        e::InputMedia::UploadedPhoto(_) => Ok(image().to_bytes()),
                        e::InputMedia::UploadedDocument(doc) => {
                            assert!(
                                doc.thumb.is_some()
                                    && doc.video_cover.is_some()
                                    && uploaded.iter().all(|v| *v)
                            );
                            Ok(movie(size, false).to_bytes())
                        }
                        _ => panic!("unexpected media"),
                    }
                }
                f::messages::SendMultiMedia::CONSTRUCTOR_ID => Ok(album(
                    f::messages::SendMultiMedia::from_bytes(b).unwrap(),
                    size,
                )),
                f::upload::GetFile::CONSTRUCTOR_ID => {
                    let req = f::upload::GetFile::from_bytes(b).unwrap();
                    let e::InputFileLocation::InputDocumentFileLocation(loc) = req.location else {
                        panic!("bad location")
                    };
                    assert_eq!(loc.id, 99);
                    assert_eq!(req.offset as usize, pos);
                    if dc == 4 && !migrated {
                        migrated = true;
                        return Err(err(303, "FILE_MIGRATE_5"));
                    }
                    if pos == PART && !refreshed {
                        return Err(err(400, "FILE_REFERENCE_EXPIRED"));
                    }
                    assert_eq!(dc, 5);
                    assert_eq!(loc.file_reference, vec![u8::from(refreshed)]);
                    let mut bytes = vec![0; PART.min(size - pos)];
                    fill(&mut bytes, pos, size);
                    pos += bytes.len();
                    Ok(e::upload::File::from(t::upload::File {
                        r#type: e::storage::FileType::FileUnknown,
                        mtime: 1,
                        bytes,
                    })
                    .to_bytes())
                }
                f::messages::GetMessages::CONSTRUCTOR_ID => {
                    assert_eq!(dc, 4);
                    assert_eq!(pos, PART);
                    assert!(!refreshed);
                    let req = f::messages::GetMessages::from_bytes(b).unwrap();
                    assert!(matches!(req.id.as_slice(),[e::InputMessage::Id(i)] if i.id==10));
                    refreshed = true;
                    Ok(e::messages::Messages::from(t::messages::Messages {
                        messages: vec![message(10, movie(size, true))],
                        topics: vec![],
                        chats: vec![],
                        users: vec![],
                    })
                    .to_bytes())
                }
                _ => panic!("unplanned request"),
            }
        })
        .await;
    assert!(signed && migrated && refreshed && photos == 3 && pos == size);
    println!(
        "fixture_verified=true auth_dc=2->4 file_dc=4->5 flood_wait_s=1 chunks={}",
        uploaded.len()
    );
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn reject_invalid_bot_without_retry() {
        let SenderPool { runner, handle, .. } = pool(1);
        let client = Client::new(handle.clone());
        let task = tokio::spawn(async move {
            let mut calls = 0;
            runner
                .run_fixture(|_, _| {
                    calls += 1;
                    Err(err(401, "ACCESS_TOKEN_INVALID"))
                })
                .await;
            assert_eq!(calls, 1);
        });
        assert!(
            matches!(client.bot_sign_in("fixture","fixture").await,Err(InvocationError::Rpc(e)) if e.code==401)
        );
        handle.quit();
        task.await.unwrap();
    }
    #[tokio::test]
    async fn cancel_inflight_request_and_reuse_pool() {
        let SenderPool { runner, handle, .. } = pool(1);
        let client = Client::new(handle.clone());
        let task = tokio::spawn(runner.run_fixture(|_, _| Err(err(401, "AUTH_KEY_UNREGISTERED"))));
        assert!(
            timeout(Duration::from_millis(1), client.is_authorized())
                .await
                .is_err()
        );
        assert!(!client.is_authorized().await.unwrap());
        handle.quit();
        task.await.unwrap();
    }
    #[tokio::test]
    async fn secondary_dc_imports_authorization() {
        let SenderPool { runner, handle, .. } = pool(1);
        let client = Client::new(handle.clone());
        let task = tokio::spawn(async move {
            let mut stage = 0;
            runner
                .run_fixture(|dc, body| {
                    let id = u32::from_le_bytes(body[..4].try_into().unwrap());
                    stage += 1;
                    match (stage, dc, id) {
                        (1, 4, f::upload::GetFile::CONSTRUCTOR_ID) => {
                            Err(err(401, "AUTH_KEY_UNREGISTERED"))
                        }
                        (2, 2, f::auth::ExportAuthorization::CONSTRUCTOR_ID) => Ok(
                            e::auth::ExportedAuthorization::from(t::auth::ExportedAuthorization {
                                id: 1,
                                bytes: vec![9],
                            })
                            .to_bytes(),
                        ),
                        (3, 4, f::auth::ImportAuthorization::CONSTRUCTOR_ID) => Ok(authorization()),
                        (4, 4, f::upload::GetFile::CONSTRUCTOR_ID) => {
                            Ok(e::upload::File::from(t::upload::File {
                                r#type: e::storage::FileType::FileUnknown,
                                mtime: 1,
                                bytes: vec![7],
                            })
                            .to_bytes())
                        }
                        _ => panic!("wrong DC order"),
                    }
                })
                .await;
            assert_eq!(stage, 4);
        });
        let media = Media::from_raw(movie(1, false)).unwrap();
        assert_eq!(
            timeout(Duration::from_secs(3), client.iter_download(&media).next())
                .await
                .unwrap()
                .unwrap(),
            Some(vec![7])
        );
        handle.quit();
        task.await.unwrap();
    }
    #[tokio::test]
    async fn full_album_and_refresh() {
        let SenderPool { runner, handle, .. } = pool(1);
        let client = Client::new(handle.clone());
        let size = 11 * MIB + 17;
        let task = tokio::spawn(serve(runner, size));
        assert!(
            client
                .bot_sign_in("123:fixture", "fixture")
                .await
                .unwrap()
                .is_bot()
        );
        let peer = PeerId::user(456).unwrap().to_ambient_ref();
        timeout(Duration::from_secs(10), transfers(&client, peer, size))
            .await
            .unwrap()
            .unwrap();
        handle.quit();
        task.await.unwrap();
    }
}

#[cfg(test)]
mod continuity {
    use super::*;
    #[tokio::test]
    async fn restart_runner_and_preserve_home_dc_for_edit() {
        use grammers_session::Session;
        let state = Arc::new(MemorySession::default());
        let SenderPool { runner, handle, .. } = SenderPool::new(state.clone(), 1);
        let bot = Client::new(handle.clone());
        let first = tokio::spawn(runner.run_fixture(|dc, raw| {
            match u32::from_le_bytes(raw[..4].try_into().unwrap()) {
                f::auth::ImportBotAuthorization::CONSTRUCTOR_ID if dc == 2 => {
                    Err(err(303, "USER_MIGRATE_4"))
                }
                f::auth::ImportBotAuthorization::CONSTRUCTOR_ID if dc == 4 => Ok(authorization()),
                f::updates::GetState::CONSTRUCTOR_ID => {
                    Ok(e::updates::State::from(t::updates::State {
                        pts: 1,
                        qts: 1,
                        date: 1,
                        seq: 1,
                        unread_count: 0,
                    })
                    .to_bytes())
                }
                _ => panic!("unexpected login call"),
            }
        }));
        bot.bot_sign_in("123:fixture", "fixture").await.unwrap();
        handle.quit();
        first.await.unwrap();
        assert_eq!(state.home_dc_id().unwrap(), 4);
        let SenderPool { runner, handle, .. } = SenderPool::new(state, 1);
        let resumed = Client::new(handle.clone());
        let second = tokio::spawn(runner.run_fixture(|dc, raw| {
            assert_eq!(dc, 4);
            assert_eq!(
                u32::from_le_bytes(raw[..4].try_into().unwrap()),
                f::messages::EditMessage::CONSTRUCTOR_ID
            );
            let req = f::messages::EditMessage::from_bytes(&raw[4..]).unwrap();
            assert_eq!(req.id, 10);
            assert_eq!(req.message.as_deref(), Some("progress 50%"));
            Ok(e::Updates::from(t::Updates {
                updates: vec![],
                users: vec![],
                chats: vec![],
                date: 1,
                seq: 2,
            })
            .to_bytes())
        }));
        resumed
            .edit_message(
                PeerId::user(456).unwrap().to_ambient_ref(),
                10,
                "progress 50%",
            )
            .await
            .unwrap();
        handle.quit();
        second.await.unwrap();
    }
}

#[cfg(test)]
#[tokio::test]
async fn stale_reference_cannot_switch_documents() {
    let SenderPool { runner, handle, .. } = pool(1);
    let client = Client::new(handle.clone());
    let task = tokio::spawn(async move {
        let mut count = 0;
        runner
            .run_fixture(|_, body| {
                count += 1;
                match u32::from_le_bytes(body[..4].try_into().unwrap()) {
                    f::upload::GetFile::CONSTRUCTOR_ID => Err(err(400, "FILE_REFERENCE_EXPIRED")),
                    f::messages::GetMessages::CONSTRUCTOR_ID => {
                        let e::MessageMedia::Document(mut changed) = movie(1, true) else {
                            unreachable!()
                        };
                        let Some(e::Document::Document(d)) = &mut changed.document else {
                            unreachable!()
                        };
                        d.id += 1;
                        Ok(e::messages::Messages::from(t::messages::Messages {
                            messages: vec![message(10, changed.into())],
                            topics: vec![],
                            chats: vec![],
                            users: vec![],
                        })
                        .to_bytes())
                    }
                    _ => panic!("unplanned request"),
                }
            })
            .await;
        assert_eq!(count, 2);
    });
    let Some(Media::Document(doc)) = Media::from_raw(movie(1, false)) else {
        unreachable!()
    };
    let peer = PeerId::user(456).unwrap().to_ambient_ref();
    assert_eq!(
        download(&client, peer, 10, doc, 1)
            .await
            .unwrap_err()
            .to_string(),
        "changed source"
    );
    handle.quit();
    task.await.unwrap();
}
