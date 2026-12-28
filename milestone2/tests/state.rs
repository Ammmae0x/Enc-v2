use anyhow::Result;
use enc_state::{
    queue::{
        dedup,
        mutations::{Action, permanent},
        scheduler::*,
    },
    storage::{
        self, Manifest, Record,
        wal::{self, Wal},
    },
};
use serde_json::json;
use tempfile::tempdir;
#[test]
fn projection_and_history() {
    let speed = json!({"fast:720p":0.25,"hevc:any":2,"mbs/h264:1080p":4});
    let mut m = json!({"preset":"fast","height":720,"media_seconds":"100","size_bytes":"1048576","codec":"libx265"});
    assert_eq!(cost(&m, &speed), 25.);
    m["height"] = json!(1080);
    assert_eq!(cost(&m, &speed), 200.);
    m["media_seconds"] = json!(true);
    m["codec"] = json!("avc");
    assert_eq!(cost(&m, &speed), 0.25);
    assert_eq!(cost(&m, &json!({})), 1.048576);
    assert!(cost(&json!({"size_bytes":"NaN"}), &speed).is_infinite());
    assert_eq!(
        plain(&json!(["dict", [["nested", ["tuple", [1, "q"]]]]])),
        json!({"nested":[1,"q"]})
    );
    assert_eq!(host("https://www.Example.COM./a"), "example.com");
}
#[test]
fn failure_class_and_owner() {
    assert!(!permanent(
        &json!({"reason":"Disk Full","category":"CORRUPT_MEDIA"})
    ));
    assert!(permanent(&json!({"reason":"unsupported codec"})));
    let mut control = Control {
        pause_after_current: true,
        uploads: vec!["x".into()],
        ..Default::default()
    };
    control.settle();
    assert!(!control.paused);
    control.uploads.clear();
    control.settle();
    assert!(control.paused && !control.pause_after_current);
}
#[test]
fn logical_stores_and_dedup() {
    let mut seen = std::collections::BTreeSet::new();
    for store in storage::STORES {
        seen.insert(storage::collection(store).unwrap());
    }
    assert_eq!(seen.len(), 5);
    assert!(storage::collection("typo").is_err());
    assert_eq!(
        dedup::url_key("https://example.org/file?utm_source=test&v=1"),
        dedup::url_key("https://EXAMPLE.org/file?v=1")
    );
    assert!(dedup::duplicate(
        "Résumé.MKV",
        101.,
        100.,
        &json!({"name":"résumé.mp4","media_seconds":100,"size_bytes":100}),
        1.,
        1.
    ));
}
#[tokio::test]
async fn durable_projection_and_isolation() -> Result<()> {
    let dir = tempdir()?;
    let path = dir.path().join("state-v3.db");
    let db = Wal::open(&path).await?;
    assert!(Wal::open(&path).await.is_err());
    assert_eq!(db.writer.options().get_max_connections(), 1);
    assert_eq!(db.readers.options().get_max_connections(), 2);
    assert_eq!(
        sqlx::query_scalar::<_, String>("PRAGMA journal_mode")
            .fetch_one(&db.writer)
            .await?,
        "wal"
    );
    assert_eq!(
        sqlx::query_scalar::<_, i32>("PRAGMA synchronous")
            .fetch_one(&db.writer)
            .await?,
        2
    );
    assert!(
        sqlx::query("DELETE FROM head")
            .execute(&db.readers)
            .await
            .is_err()
    );
    let mut read = db.readers.begin().await?;
    assert_eq!(wal::head(&mut read).await?.generation, 0);
    let mut t = db.writer.begin().await?;
    let first = Manifest {
        epoch: "a".into(),
        generation: 1,
        ..Default::default()
    };
    wal::publish(&mut t, &first).await?;
    t.commit().await?;
    assert_eq!(wal::head(&mut read).await?.generation, 0);
    assert_eq!(db.current().await?, first);
    Ok(())
}
fn rec(i: i64, store: &str, v: serde_json::Value) -> Record {
    Record {
        store: store.into(),
        key: json!(["tuple", [1, i]]).to_string(),
        pos: i,
        value: v.to_string(),
    }
}
#[tokio::test]
async fn stable_ranking_and_protected_move() -> Result<()> {
    let dir = tempdir()?;
    let db = Wal::open(&dir.path().join("db")).await?;
    let mut t = db.writer.begin().await?;
    let mut rows = vec![];
    let mut ids = vec![];
    for i in 0..5 {
        let row = rec(i, "queue", json!(["list", ["name"]]));
        ids.push(row.key.clone());
        rows.push(row);
        rows.push(rec(
            i,
            "queue_meta",
            json!([
                "dict",
                [
                    ["priority", if i == 0 { 0 } else { 1 }],
                    ["queue_front", i == 1],
                    ["media_seconds", 1],
                    ["enqueued_at", if i > 1 { 8400 } else { 29000 }]
                ]
            ]),
        ));
    }
    wal::insert(&mut t, "a", &mut rows).await?;
    index(&mut t, "a").await?;
    let mut old = Manifest {
        epoch: "a".into(),
        ..Default::default()
    };
    for (mode, which) in [(Mode::Fifo, 0), (Mode::Sjf, 1), (Mode::SmartHybrid, 2)] {
        let opt = Options {
            mode,
            ..Default::default()
        };
        assert_eq!(
            choose(&mut t, "a", &old.control, &opt, 30000.)
                .await?
                .unwrap()
                .key,
            ids[which]
        );
    }
    old.control.uploads.push(ids[2].clone());
    let mut new = old.clone();
    assert!(
        Action::Move {
            key: ids[2].clone(),
            to: 1
        }
        .stage(&mut t, &old, &mut new)
        .await
        .is_err()
    );
    Action::Move {
        key: ids[4].clone(),
        to: 1,
    }
    .stage(&mut t, &old, &mut new)
    .await?;
    let result = sqlx::query_scalar::<_, String>(
        "SELECT key FROM records WHERE epoch=? AND store='queue' ORDER BY pos",
    )
    .bind(&new.epoch)
    .fetch_all(&mut *t)
    .await?;
    assert_eq!(result, [0, 4, 2, 1, 3].map(|i| ids[i].clone()));
    Ok(())
}
#[tokio::test]
async fn invalid_keys_fail_closed() -> Result<()> {
    let dir = tempdir()?;
    let db = Wal::open(&dir.path().join("db")).await?;
    let mut t = db.writer.begin().await?;
    let mut r = rec(1, "queue", json!(null));
    r.key = "1".into();
    assert!(wal::insert(&mut t, "a", &mut vec![r]).await.is_err());
    Ok(())
}
