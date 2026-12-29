//! Serialized projection cache. Call replace on every atomically published
//! generation or stage, preset, cache-size or metadata change.
use axum::body::Bytes;
use serde::Serialize;
use serde_json::Value as V;
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    time::Instant,
};

pub fn digest(s: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(s))
}
#[derive(Serialize, Default)]
pub struct Row {
    #[serde(skip)]
    pub(crate) duplicate_keys: Vec<String>,
    #[serde(skip)]
    pub(crate) force_duplicate: bool,
    pub position: usize,
    pub source_kind: String,
    pub source_host: Option<String>,
    pub target_size: V,
    pub spoiler: V,
    pub audio_map: V,
    pub sub_map: V,
    pub subtitle_mode: V,
    pub auto_sub_mode: V,
    pub auto_sub_profile: V,
    pub rename: V,
    pub id: String,
    pub name: String,
    pub active: bool,
    pub stage: String,
    pub preset: V,
    pub priority: V,
    pub size_bytes: V,
    pub cached_bytes: V,
    pub media_seconds: V,
    pub category: V,
    pub target_size_label: V,
    pub codec: V,
    pub height: V,
    pub ladder: V,
}
impl Row {
    pub fn from_job(
        position: usize,
        repr: &str,
        entry: &V,
        m: &V,
        stage: &str,
        active: bool,
    ) -> Self {
        let url = entry[2][4][1].as_str().unwrap_or_default();
        let host = enc_state::queue::scheduler::host(url);
        let kind = match entry[2][2][0].as_str() {
            Some("tg" | "telegram") => "telegram",
            _ if !host.is_empty() => "website",
            _ if url.starts_with("magnet:") => "torrent",
            _ => "unknown",
        };
        Self {
            position,
            duplicate_keys: enc_state::queue::dedup::keys(entry, m),
            force_duplicate: enc_state::queue::scheduler::truth(&m["force_dup"]),
            source_kind: kind.into(),
            source_host: (!host.is_empty()).then_some(host),
            target_size: m["target_size"].clone(),
            spoiler: m["spoiler"].clone(),
            audio_map: m["audio_map"].clone(),
            sub_map: m["sub_map"].clone(),
            subtitle_mode: m["subtitle_mode"].clone(),
            auto_sub_mode: m["auto_sub_mode"].clone(),
            auto_sub_profile: m["auto_sub_profile"].clone(),
            rename: m.get("rename").unwrap_or(&entry[2][3]).clone(),
            id: digest(repr)[..24].into(),
            name: entry[0].as_str().unwrap_or_default().into(),
            active,
            stage: stage.into(),
            preset: m["preset"].clone(),
            priority: m.get("priority").cloned().unwrap_or(V::from(1)),
            size_bytes: m["size_bytes"].clone(),
            cached_bytes: m["cached_bytes"].clone(),
            media_seconds: m["media_seconds"].clone(),
            category: m["category"].clone(),
            target_size_label: m["target_size_label"].clone(),
            codec: m.get("vcodec").unwrap_or(&m["codec"]).clone(),
            height: m["height"].clone(),
            ladder: m["ladder"].clone(),
        }
    }
    pub(crate) fn matches(&self, q: &BTreeMap<String, String>) -> bool {
        q.iter().all(|(k, v)| {
            v.is_empty()
                || match k.as_str() {
                    "host" => self.source_host.as_deref() == Some(v.trim_start_matches("www.")),
                    "status" => v == "all" || v == &self.stage || v == "protected" && self.active,
                    "preset" => v == self.preset.as_str().unwrap_or("default"),
                    "priority" => {
                        *v == self
                            .priority
                            .as_str()
                            .map(str::to_owned)
                            .unwrap_or_else(|| self.priority.as_i64().unwrap_or(1).to_string())
                    }
                    "id" => v == &self.id,
                    "q" => format!(
                        "{} {} {}",
                        self.name,
                        self.preset.as_str().unwrap_or(""),
                        self.category.as_str().unwrap_or("")
                    )
                    .to_lowercase()
                    .contains(&v.trim().to_lowercase()),
                    _ => true,
                }
        })
    }
}
struct Cached {
    key: String,
    body: Bytes,
    compressed: bool,
    full: bool,
    revision: u64,
    token: String,
    created: Instant,
}
impl Cached {
    fn weight(&self) -> usize {
        self.body.len() + self.key.len() + self.token.len() + 128
    }
    fn answer(&self, since: Option<&String>) -> (Bytes, bool) {
        if since == Some(&self.token) {
            (
                format!(r#"{{"unchanged":true,"snapshot_token":"{}"}}"#, self.token).into(),
                false,
            )
        } else {
            (self.body.clone(), self.compressed)
        }
    }
}
#[derive(Default)]
pub struct Queue {
    pub revision: u64,
    pub paused: bool,
    pub draining: bool,
    pub armed: bool,
    pub presets: Vec<String>,
    pub rows: Vec<Row>,
    cache: VecDeque<Cached>,
}
impl Queue {
    pub fn fixture() -> Self {
        let rows = (0..2500)
            .map(|i| {
                Row::from_job(
                    i + 1,
                    &format!("(1, {})", i + 1),
                    &serde_json::json!([format!("Fixture episode {i:04}.mkv"), [1, null], []]),
                    &serde_json::json!({"priority":1,"size_bytes":10000000+i}),
                    if i == 0 { "reserved" } else { "queued" },
                    i == 0,
                )
            })
            .collect();
        Self {
            rows,
            presets:
                "anime10 fast720 hevc720_10bit hevc720_fast hevc720_railway mobile_h264 svtav1"
                    .split_whitespace()
                    .map(String::from)
                    .collect(),
            ..Self::default()
        }
    }
    pub(crate) fn prune(&mut self) {
        self.cache.clear();
    }
    pub fn invalidate(&mut self) {
        self.revision += 1;
        self.cache.clear()
    }
    pub fn project(&mut self, role: &str, q: BTreeMap<String, String>) -> Option<Bytes> {
        self.representation(role, q, false).map(|r| r.0)
    }
    pub fn representation(
        &mut self,
        role: &str,
        mut q: BTreeMap<String, String>,
        gzip: bool,
    ) -> Option<(Bytes, bool)> {
        let since = q.remove("since");
        let full = q.is_empty();
        // The unfiltered payload has the same public fields for every queue role.
        let role = if full { "" } else { role };
        let key = format!("{role}:{gzip}:{q:?}");
        self.cache.retain(|r| {
            r.revision == self.revision && (r.full || r.created.elapsed().as_secs() < 30)
        });
        if let Some(i) = self.cache.iter().position(|r| r.key == key) {
            let row = self.cache.remove(i)?;
            let answer = row.answer(since.as_ref());
            self.cache.push_front(row);
            return Some(answer);
        }
        let mut page = q
            .get("page")
            .map_or(Some(1), |v| v.parse::<i32>().ok())?
            .max(1) as usize;
        let size = q
            .get("page_size")
            .map_or(Some(50), |v| v.parse::<i32>().ok())?
            .clamp(1, 250) as usize;
        let paged = q.contains_key("page") || q.contains_key("id");
        let mut hosts = BTreeSet::new();
        let mut movable = 0;
        let mut idle = 0;
        let mut rows = Vec::new();
        for row in &self.rows {
            if paged {
                if row.active {
                    movable = row.position
                } else {
                    idle += 1
                }
                if hosts.len() < 256
                    && let Some(h) = &row.source_host
                {
                    hosts.insert(h);
                }
                if !row.matches(&q) {
                    continue;
                }
                if q.get("anchor") == Some(&row.id) {
                    page = rows.len() / size + 1
                }
            }
            rows.push(row)
        }
        let total = rows.len();
        page = page.min(total.div_ceil(size).max(1));
        let mut data = format!(
            r#"{{"revision":{},"paused":{},"pause_after_current":{},"presets":{},"#,
            self.revision,
            self.paused,
            self.armed,
            serde_json::to_string(&self.presets).ok()?
        );
        let slice = if paged {
            data += &format!(
                r#""page":{page},"page_size":{size},"total":{total},"hosts":{},"idle_count":{idle},"movable_start":{movable},"queue_total":{},"scheduler":"fifo","#,
                serde_json::to_string(&hosts).ok()?,
                self.rows.len()
            );
            &rows[(page - 1) * size..total.min(page * size)]
        } else {
            &rows[..]
        };
        data.push_str("\"items\":");
        let mut bytes = data.into_bytes();
        serde_json::to_writer(&mut bytes, slice).ok()?;
        bytes.push(b'}');
        let token = digest(&bytes);
        bytes.pop();
        bytes.extend_from_slice(format!(r#","snapshot_token":"{token}"}}"#).as_bytes());
        let compressed = gzip && bytes.len() >= 4096;
        if compressed {
            use std::io::Write;
            let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
            enc.write_all(&bytes).ok()?;
            bytes = enc.finish().ok()?;
        }
        let hit = Cached {
            compressed,
            full,
            revision: self.revision,
            key,
            token,
            body: bytes.into(),
            created: Instant::now(),
        };
        let answer = hit.answer(since.as_ref());
        self.cache.push_front(hit);
        while self.cache.len() > 256
            || self.cache.iter().map(Cached::weight).sum::<usize>() > 4 * 1024 * 1024
        {
            let victim = self.cache.iter().rposition(|entry| !entry.full);
            if let Some(victim) = victim {
                self.cache.remove(victim);
            } else {
                self.cache.pop_back();
            }
        }
        Some(answer)
    }
}
#[test]
fn golden() {
    let expected: V =
        serde_json::from_str(include_str!("../../milestone3/projections.json")).unwrap();
    let mut queue = Queue::fixture();
    for size in ["0", "30", "50", "250"] {
        let q = if size == "0" {
            BTreeMap::new()
        } else {
            BTreeMap::from([
                ("page".into(), "1".into()),
                ("page_size".into(), size.into()),
            ])
        };
        let actual: V = serde_json::from_slice(&queue.project("owner", q).unwrap()).unwrap();
        assert_eq!(actual["snapshot_token"], expected[size]["snapshot_token"]);
    }
}
#[test]
fn compressed_snapshot() {
    use std::io::Read;
    let mut q = Queue::fixture();
    let plain = q.project("viewer", BTreeMap::new()).unwrap();
    let (body, compressed) = q.representation("viewer", BTreeMap::new(), true).unwrap();
    assert!(compressed && body.len() < plain.len());
    let mut out = Vec::new();
    flate2::read::GzDecoder::new(&body[..])
        .read_to_end(&mut out)
        .unwrap();
    assert_eq!(&out[..], &plain[..]);
    let token = serde_json::from_slice::<V>(&out).unwrap()["snapshot_token"]
        .as_str()
        .unwrap()
        .to_owned();
    let (body, compressed) = q
        .representation("viewer", [("since".into(), token)].into(), true)
        .unwrap();
    assert!(!compressed && serde_json::from_slice::<V>(&body).unwrap()["unchanged"] == true);
}
#[test]
fn full_projection_survives_page_churn_until_revision_changes() {
    let mut queue = Queue::fixture();
    let original = queue.project("viewer", BTreeMap::new()).unwrap();
    queue.cache.front_mut().unwrap().created -= std::time::Duration::from_secs(31);
    for page in 1..=200 {
        queue
            .project(
                "owner",
                [
                    ("page".into(), page.to_string()),
                    ("page_size".into(), "50".into()),
                ]
                .into(),
            )
            .unwrap();
    }
    let current = queue.project("owner", BTreeMap::new()).unwrap();
    assert_eq!(current.as_ptr(), original.as_ptr());
    assert!(queue.cache.iter().map(Cached::weight).sum::<usize>() <= 4 * 1024 * 1024);
    queue.invalidate();
    let current = queue.project("owner", BTreeMap::new()).unwrap();
    assert_ne!(current, original);
}
