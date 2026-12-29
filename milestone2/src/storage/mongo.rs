//! Only the majority-visible manifest names committed data. Each immutable
//! collection stream is framed independently so a record may cross chunks.
use super::*;
use futures_util::TryStreamExt;
use mongodb::{
    Client, Database,
    bson::{Binary, Document, doc, spec::BinarySubtype},
    options::{DatabaseOptions, ReadConcern, WriteConcern},
};
use sqlx::SqlitePool;
const CHUNK: usize = 1024 * 1024;
const MAX_CHUNKS: i64 = 4096;

#[tokio::test]
async fn production_uri_rejects_insecure_inputs_without_disclosing_credentials() {
    for uri in [
        "mongodb://secret:password@localhost/test",
        "mongodb+srv://secret:password@example.test/?tls=false",
        "mongodb+srv://secret:password@example.test/?%74lsInsecure=true",
        "mongodb+srv://secret:password@example.test/?TLSAllowInvalidCertificates=true",
    ] {
        let error = Mongo::connect_tls(uri, "test", "bot")
            .await
            .err()
            .unwrap()
            .to_string();
        assert!(!error.contains("password") && !error.contains("secret"));
    }
}

pub struct Mongo {
    db: Database,
    pub bot: String,
}
impl Mongo {
    pub async fn connect(port: u16, bot: &str) -> Result<Self> {
        ensure!(
            !bot.is_empty()
                && bot.len() <= 80
                && bot.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'),
            "bad sandbox ID"
        );
        let uri = format!(
            "mongodb://127.0.0.1:{port}/?directConnection=true&replicaSet=m2&maxPoolSize=2&serverSelectionTimeoutMS=2000&connectTimeoutMS=2000&retryWrites=false"
        );
        Self::connect_inner(&uri, "enc_m2_shadow", bot, false).await
    }

    /// Connect to an explicitly configured TLS-enabled MongoDB deployment.
    /// Never include driver error details here since they may contain credentials.
    pub async fn connect_tls(uri: &str, database: &str, bot: &str) -> Result<Self> {
        ensure!(
            uri.starts_with("mongodb+srv://") || uri.starts_with("mongodb://"),
            "MongoDB with TLS required"
        );
        let parsed = url::Url::parse(uri).map_err(|_| anyhow::anyhow!("invalid MongoDB URI"))?;
        ensure!(
            (uri.starts_with("mongodb+srv://")
                || parsed
                    .query_pairs()
                    .any(|(k, v)| k.eq_ignore_ascii_case("tls") && v == "true"))
                && parsed
                    .query_pairs()
                    .all(
                        |(key, value)| (key.eq_ignore_ascii_case("tls") && value == "true")
                            || !matches!(
                                key.to_ascii_lowercase().as_str(),
                                "tls"
                                    | "ssl"
                                    | "tlsinsecure"
                                    | "tlsallowinvalidcertificates"
                                    | "tlsallowinvalidhostnames"
                                    | "tlscafile"
                                    | "tlscertificatekeyfile"
                                    | "tlscertificatekeyfilepassword"
                            )
                    ),
            "insecure MongoDB TLS option"
        );
        ensure!(
            !database.is_empty()
                && database.len() <= 63
                && database
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b)),
            "invalid database name"
        );
        ensure!(
            !bot.is_empty()
                && bot.len() <= 80
                && bot.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'),
            "invalid bot namespace"
        );
        Self::connect_inner(uri, database, bot, true).await
    }

    async fn connect_inner(uri: &str, database: &str, bot: &str, tls: bool) -> Result<Self> {
        let mut options = mongodb::options::ClientOptions::parse(uri)
            .await
            .map_err(|_| anyhow::anyhow!("invalid database configuration"))?;
        if tls {
            options.tls = Some(mongodb::options::Tls::Enabled(Default::default()));
            options.max_pool_size = Some(3);
            options.server_selection_timeout = Some(std::time::Duration::from_secs(10));
        }
        let client = Client::with_options(options)
            .map_err(|_| anyhow::anyhow!("MongoDB connection configuration failed"))?;
        let mut w = WriteConcern::majority();
        w.journal = Some(true);
        w.w_timeout = Some(std::time::Duration::from_secs(5));
        let opts = DatabaseOptions::builder()
            .read_concern(ReadConcern::majority())
            .write_concern(w)
            .build();
        Ok(Self {
            db: client.database_with_options(database, opts),
            bot: bot.into(),
        })
    }
    pub async fn export_legacy(&self, dir: &std::path::Path) -> Result<usize> {
        let id = self
            .bot
            .strip_prefix("v3-")
            .ok_or_else(|| anyhow::anyhow!("missing legacy identity"))?;
        ensure!(!id.is_empty() && id.bytes().all(|b| b.is_ascii_digit()));
        let mut count = 0;
        for name in COLLECTIONS {
            if let Some(row) = self
                .db
                .collection::<Document>(name)
                .find_one(doc! {"_id":id})
                .await?
            {
                for (field, value) in row {
                    if field == "_id" {
                        continue;
                    }
                    ensure!(
                        field.len() <= 80
                            && field
                                .bytes()
                                .all(|b| b.is_ascii_alphanumeric() || b == b'_'),
                        "invalid legacy key"
                    );
                    let mongodb::bson::Bson::Binary(raw) = value else {
                        anyhow::bail!("invalid legacy data")
                    };
                    ensure!(count < 128);
                    std::fs::write(dir.join(format!("{name}.{field}")), raw.bytes)?;
                    count += 1;
                }
            }
        }
        Ok(count)
    }
    pub async fn sweep(&self, h: &Manifest) -> Result<()> {
        if h.generation < 2 {
            return Ok(());
        }
        for (bucket, part) in COLLECTIONS.into_iter().zip(&h.parts) {
            let live = if part.epoch.is_empty() {
                &h.epoch
            } else {
                &part.epoch
            };
            self.db
                .collection::<Document>(bucket)
                .delete_many(
                    doc! {"bot":&self.bot,"generation":{"$lt":h.generation},"epoch":{"$ne":live}},
                )
                .await?;
        }
        Ok(())
    }
    pub async fn head(&self) -> Result<Option<Manifest>> {
        let Some(doc) = self
            .db
            .collection::<Document>("queue")
            .find_one(doc! {"_id":&self.bot})
            .await?
        else {
            return Ok(None);
        };
        let b = doc.get_binary_generic("body")?;
        ensure!(
            b.len() < 128 * 1024 && hex(b) == doc.get_str("hash")?,
            "invalid manifest"
        );
        let m: Manifest = serde_json::from_slice(b)?;
        ensure!(
            m.generation == doc.get_i64("generation")?
                && m.generation > 0
                && m.bot == self.bot
                && m.operation_id == doc.get_str("operation_id")?
                && m.epoch.len() == 24,
            "invalid manifest identity"
        );
        Ok(Some(m))
    }
    pub async fn cas(&self, base: i64, m: &Manifest, lost: bool) -> Result<()> {
        ensure!(m.generation == base + 1 && m.bot == self.bot, "bad CAS");
        let body = serde_json::to_vec(m)?;
        ensure!(body.len() < 128 * 1024, "manifest limit");
        let doc = doc! {"_id":&self.bot,"generation":m.generation,"operation_id":&m.operation_id,"epoch":&m.epoch,"hash":hex(&body),"body":Binary{subtype:BinarySubtype::Generic,bytes:body}};
        let result = self
            .db
            .collection::<Document>("queue")
            .replace_one(doc! {"_id":&self.bot,"generation":base}, doc)
            .upsert(base == 0)
            .await;
        if !lost && result.is_ok_and(|r| r.matched_count == 1 || r.upserted_id.is_some()) {
            return Ok(());
        }
        ensure!(
            self.head().await?.as_ref() == Some(m),
            "ambiguous or rejected CAS"
        );
        Ok(())
    }
    fn id(&self, h: &Manifest, n: i64) -> String {
        format!("{}:{}:{n}", self.bot, h.epoch)
    }
    async fn put(&self, h: &Manifest, bucket: &str, n: i64, bytes: Vec<u8>) -> Result<()> {
        ensure!(n < MAX_CHUNKS && bytes.len() <= CHUNK, "oversize chunk");
        let doc = doc! {"_id":self.id(h,n),"bot":&self.bot,"epoch":&h.epoch,"seq":n,"generation":h.generation,"operation_id":&h.operation_id,"data":Binary{subtype:BinarySubtype::Generic,bytes}};
        self.db
            .collection::<Document>(bucket)
            .insert_one(doc)
            .await?;
        Ok(())
    }
    pub async fn write(
        &self,
        pool: &SqlitePool,
        h: &Manifest,
        old: &Manifest,
        import: bool,
    ) -> Result<[Part; 5]> {
        let mut parts: [Part; 5] = Default::default();
        let mut tx = pool.begin().await?;
        for ((bucket, p), prior) in COLLECTIONS.iter().zip(&mut parts).zip(&old.parts) {
            // Incremental queue actions can modify only the queue stream.
            if old.generation>0 && *bucket!="queue" && (!import || !sqlx::query_scalar::<_,bool>(
            "SELECT EXISTS(SELECT store,key,pos,value FROM records WHERE epoch=?1 AND bucket=?3 EXCEPT SELECT store,key,pos,value FROM records WHERE epoch=?2 AND bucket=?3)
             OR EXISTS(SELECT store,key,pos,value FROM records WHERE epoch=?2 AND bucket=?3 EXCEPT SELECT store,key,pos,value FROM records WHERE epoch=?1 AND bucket=?3)"
            ).bind(&old.epoch).bind(&h.epoch).bind(*bucket).fetch_one(&mut *tx).await?){
                *p=prior.clone();
                if p.epoch.is_empty(){p.epoch=old.epoch.clone()}
                continue
            }
            p.epoch = h.epoch.clone();
            let mut rows=sqlx::query("SELECT store,key,pos,value FROM records WHERE epoch=? AND bucket=? ORDER BY store,pos").bind(&h.epoch).bind(*bucket).fetch(&mut *tx);
            let mut bytes = Vec::with_capacity(CHUNK);
            let mut hash = Sha256::new();
            while let Some(row) = rows.try_next().await? {
                let mut rec = wal::record(row);
                if rec.store == "users" {
                    rec.store = "t_users".into()
                }
                let mut line = serde_json::to_vec(&rec)?;
                line.push(b'\n');
                ensure!(line.len() <= wal::MAX_ROW, "oversize record");
                hash.update(&line);
                let mut s = line.as_slice();
                while !s.is_empty() {
                    let take = s.len().min(CHUNK - bytes.len());
                    bytes.extend_from_slice(&s[..take]);
                    s = &s[take..];
                    if bytes.len() == CHUNK {
                        self.put(h, bucket, p.count, std::mem::take(&mut bytes))
                            .await?;
                        p.count += 1;
                    }
                }
                p.rows += 1;
            }
            if !bytes.is_empty() {
                self.put(h, bucket, p.count, bytes).await?;
                p.count += 1;
            }
            p.digest = format!("{:x}", hash.finalize());
        }
        Ok(parts)
    }
    pub async fn restore(&self, c: &mut SqliteConnection, h: &Manifest) -> Result<()> {
        for (name, p) in COLLECTIONS.iter().zip(&h.parts) {
            ensure!((0..=MAX_CHUNKS).contains(&p.count), "bad chunk count");
            let mut line = Vec::new();
            let mut hash = Sha256::new();
            let mut count = 0;
            let mut batch = Vec::with_capacity(128);
            let mut len = 0;
            let epoch = if p.epoch.is_empty() {
                &h.epoch
            } else {
                &p.epoch
            };
            ensure!(epoch.len() == 24, "invalid part epoch");
            for n in 0..p.count {
                let chunk = self
                    .db
                    .collection::<Document>(name)
                    .find_one(doc! {"_id":format!("{}:{epoch}:{n}",self.bot),"bot":&self.bot,"epoch":epoch,"seq":n})
                    .await?
                    .ok_or_else(|| anyhow::anyhow!("incomplete generation"))?;
                let data = chunk.get_binary_generic("data")?;
                ensure!(!data.is_empty() && data.len() <= CHUNK, "chunk limit");
                hash.update(data);
                for fragment in data.split_inclusive(|&b| b == b'\n') {
                    ensure!(line.len() + fragment.len() <= wal::MAX_ROW, "row limit");
                    line.extend_from_slice(fragment);
                    if line.ends_with(b"\n") {
                        let mut r: Record = serde_json::from_slice(&line)?;
                        if r.store == "t_users" {
                            r.store = "users".into()
                        }
                        ensure!(collection(&r.store)? == *name, "wrong collection");
                        len += line.len();
                        line.clear();
                        count += 1;
                        batch.push(r);
                        if batch.len() == 128 || len >= CHUNK {
                            wal::insert(c, &h.epoch, &mut batch).await?;
                            len = 0;
                        }
                    }
                }
            }
            ensure!(
                line.is_empty() && count == p.rows && format!("{:x}", hash.finalize()) == p.digest,
                "corrupt generation"
            );
            wal::insert(c, &h.epoch, &mut batch).await?;
        }
        Ok(())
    }
}
