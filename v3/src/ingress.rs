//! Fixed-policy public media client. No cookie jar, environment proxies,
//! automatic redirects, cross-host credentials, or ambient DNS after approval.
use anyhow::{Context, Result, anyhow, bail, ensure};
use futures_util::{StreamExt, TryStreamExt, stream};
use reqwest::{Client, Method, Response, header};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, VecDeque},
    net::{IpAddr, SocketAddr},
    sync::{LazyLock, Mutex},
    time::{Duration, Instant},
};
use tokio::{io::AsyncWriteExt, net::lookup_host};
use url::{Host, Url};

#[derive(Deserialize)]
pub struct Policy {
    pub tier: String,
    pub range_connections: usize,
    pub concurrent_fragments: usize,
    pub stall_timeout_s: f64,
}
pub static REGISTRY: LazyLock<BTreeMap<String, Policy>> =
    LazyLock::new(|| serde_json::from_str(include_str!("../../milestone4/policies.json")).unwrap());
pub fn policy(mut name: &str) -> Option<&'static Policy> {
    loop {
        if let Some(p) = REGISTRY.get(name) {
            return Some(p);
        }
        name = name.split_once('.')?.1
    }
}
fn public(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => !matches!(
            v.octets(),
            [0 | 10 | 127 | 224..=255, ..]
                | [100, 64..=127, ..]
                | [169, 254, ..]
                | [172, 16..=31, ..]
                | [192, 0, 0 | 2, ..]
                | [192, 88, 99, ..]
                | [192, 168, ..]
                | [198, 18 | 19, ..]
                | [198, 51, 100, ..]
                | [203, 0, 113, ..]
        ),
        IpAddr::V6(v) => {
            matches!(v.segments()[0], 0x2000..=0x3fff)
                && !matches!(
                    v.segments(),
                    [0x2001, 0..=0x1ff | 0xdb8, ..] | [0x2002, ..] | [0x3fff, ..]
                )
        }
    }
}
pub fn parse(s: &str) -> Result<Url> {
    ensure!(
        s.len() <= 16384 && !s.bytes().any(|b| b <= 32 || b == 92),
        "malformed url"
    );
    let u = Url::parse(s)?;
    ensure!(
        matches!(u.scheme(), "http" | "https")
            && u.port().is_none()
            && u.username().is_empty()
            && u.password().is_none()
            && !s.split_once("://").is_some_and(|(_, r)| r
                .split('/')
                .next()
                .unwrap_or("")
                .contains('@')),
        "unsafe authority"
    );
    let good = match u.host() {
        Some(Host::Ipv4(v)) => public(v.into()),
        Some(Host::Ipv6(v)) => public(v.into()),
        Some(Host::Domain(d)) => {
            d.contains('.')
                && !d.ends_with('.')
                && ![
                    "localhost",
                    "local",
                    "internal",
                    "onion",
                    "home.arpa",
                    "test",
                    "invalid",
                ]
                .iter()
                .any(|x| d == *x || d.ends_with(&format!(".{x}")))
        }
        None => false,
    };
    ensure!(good, "non-public destination");
    Ok(u)
}
fn pins(addrs: Vec<SocketAddr>) -> Result<Vec<SocketAddr>> {
    ensure!(
        !addrs.is_empty() && addrs.len() <= 32 && addrs.iter().all(|a| public(a.ip())),
        "unsafe dns set"
    );
    Ok(addrs)
}
pub async fn resolve(u: &Url) -> Result<Vec<SocketAddr>> {
    let port = u.port_or_known_default().ok_or(anyhow!("port"))?;
    let host = u.host_str().ok_or(anyhow!("host"))?;
    if let Some(Host::Ipv6(ip)) = u.host() {
        return pins(vec![SocketAddr::new(ip.into(), port)]);
    }
    pins(
        tokio::time::timeout(Duration::from_secs(5), lookup_host((host, port)))
            .await??
            .take(33)
            .collect(),
    )
}
#[derive(Default)]
struct Circuit {
    errors: VecDeque<Instant>,
    until: Option<Instant>,
    testing: bool,
}
static HOSTS: LazyLock<Mutex<BTreeMap<String, Circuit>>> = LazyLock::new(Default::default);
pub fn reset_host(raw: &str) -> Option<bool> {
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > 253 {
        return None;
    }
    let host = if raw.contains("://") {
        Url::parse(raw).ok()?.host_str()?.to_owned()
    } else {
        Url::parse(&format!("https://{raw}"))
            .ok()?
            .host_str()?
            .to_owned()
    };
    Some(
        HOSTS
            .lock()
            .unwrap()
            .remove(host.trim_end_matches('.'))
            .is_some(),
    )
}

pub(crate) fn circuits() -> Vec<serde_json::Value> {
    let now = Instant::now();
    let hosts = HOSTS.lock().unwrap();
    hosts.iter().filter_map(|(host,circuit)| {
        let failures=circuit.errors.iter().filter(|time|now.duration_since(**time)<Duration::from_secs(1800)).count();
        let remaining=circuit.until.map_or(Duration::ZERO,|until|until.saturating_duration_since(now));
        let state=if !remaining.is_zero() {"OPEN"}else if circuit.until.is_some() && failures!=0 {"HALF_OPEN"}else if failures!=0 {"DEGRADED"}else{return None};
        Some(serde_json::json!({"host":host,"state":state,"cooldown_s":remaining.as_secs_f64().ceil(),
            "reason":"upstream failure","failures":failures,"attempts":failures}))
    }).collect()
}

struct Attempt(String);
impl Attempt {
    fn start(host: &str) -> Result<Self> {
        let mut hosts = HOSTS.lock().unwrap();
        if hosts.len() >= 256 && !hosts.contains_key(host) {
            hosts.retain(|_, h| {
                h.testing
                    || h.until.is_some_and(|i| i > Instant::now())
                    || h.errors
                        .back()
                        .is_some_and(|t| t.elapsed().as_secs() < 1800)
            });
            ensure!(hosts.len() < 256, "host capacity")
        }
        let h = hosts.entry(host.to_owned()).or_default();
        if let Some(until) = h.until {
            ensure!(Instant::now() >= until && !h.testing, "host cooling");
            h.testing = true
        }
        Ok(Self(host.into()))
    }
    fn finish(mut self, ok: bool, retry: Option<u64>) {
        let mut hosts = HOSTS.lock().unwrap();
        if let Some(h) = hosts.get_mut(&self.0) {
            if ok {
                *h = Circuit::default()
            } else {
                h.testing = false;
                h.errors.retain(|i| i.elapsed().as_secs() < 1800);
                if h.errors.len() >= 20 {
                    h.errors.pop_front();
                }
                h.errors.push_back(Instant::now());
                if h.errors.len() >= 3 || retry.is_some() {
                    h.until = Some(
                        Instant::now() + Duration::from_secs(retry.unwrap_or(60).clamp(1, 1800)),
                    )
                }
            }
        }
        self.0.clear()
    }
}
impl Drop for Attempt {
    fn drop(&mut self) {
        if !self.0.is_empty() {
            let active = Self(std::mem::take(&mut self.0));
            active.finish(false, None)
        }
    }
}
#[derive(Debug)]
struct Retry;
impl std::fmt::Display for Retry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("transient upstream failure")
    }
}
impl std::error::Error for Retry {}
pub async fn request(raw: &str, head: bool, range: Option<(u64, u64, &str)>) -> Result<Response> {
    let mut url = parse(raw)?;
    #[cfg(test)]
    if url.host_str() == Some("fixture.example.org") {
        return tests::reply(url, head, range).await;
    }
    for _ in 0..6 {
        let host = url.host_str().unwrap();
        let addrs = resolve(&url).await?;
        let attempt = Attempt::start(host)?;
        let client = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(10))
            .timeout(Duration::from_secs(300))
            .read_timeout(Duration::from_secs_f64(
                policy(host).map_or(50., |p| p.stall_timeout_s),
            ))
            .resolve_to_addrs(host, &addrs)
            .build()?;
        let mut r = client
            .request(if head { Method::HEAD } else { Method::GET }, url.clone())
            .header(header::ACCEPT_ENCODING, "identity");
        if let Some((a, b, tag)) = range {
            r = r
                .header(header::RANGE, format!("bytes={a}-{b}"))
                .header(header::IF_RANGE, tag)
        }
        let resp = r.send().await.map_err(|e| {
            if e.is_timeout() {
                anyhow!(Retry)
            } else {
                anyhow!("upstream connection refused")
            }
        })?;
        ensure!(
            resp.remote_addr().is_some_and(|addr| addrs.contains(&addr)),
            "peer changed"
        );
        let status = resp.status();
        if status.is_server_error() || status.as_u16() == 429 {
            attempt.finish(
                false,
                resp.headers()
                    .get(header::RETRY_AFTER)
                    .and_then(|v| v.to_str().ok()?.parse().ok()),
            );
            return Err(anyhow!(Retry));
        }
        attempt.finish(true, None);
        if status.is_redirection() {
            let dest = url.join(
                resp.headers()
                    .get(header::LOCATION)
                    .ok_or(anyhow!("missing location"))?
                    .to_str()?,
            )?;
            ensure!(
                url.scheme() != "https" || dest.scheme() == "https",
                "TLS downgrade"
            );
            url = parse(dest.as_str())?;
            continue;
        }
        ensure!(
            status.as_u16() == if range.is_some() { 206 } else { 200 },
            "unexpected status"
        );
        ensure!(
            !resp.headers().contains_key("cf-mitigated")
                && !resp.headers().contains_key(header::WWW_AUTHENTICATE),
            "protected resource"
        );
        return Ok(resp);
    }
    bail!("redirect cap")
}
fn check_body(bytes: &[u8], media: bool) -> Result<()> {
    let text = String::from_utf8_lossy(&bytes[..bytes.len().min(131072)]).to_ascii_lowercase();
    ensure!(
        ![
            "cf-turnstile",
            "bunnyshield",
            "ddos-guard",
            "challenge-platform",
            "just a moment...",
            "paywall",
            "login required",
            "widevine",
            "playready",
            "contentprotection",
            "fairplay"
        ]
        .iter()
        .any(|v| text.contains(v)),
        "protected resource"
    );
    ensure!(!media || !text.trim_start().starts_with('<'), "not media");
    Ok(())
}
pub async fn bounded(mut r: Response, cap: usize, media: bool) -> Result<Vec<u8>> {
    ensure!(
        r.content_length().is_none_or(|n| n <= cap as u64),
        "length limit"
    );
    let mut out = vec![];
    while let Some(chunk) = r.chunk().await.map_err(|_| anyhow!("read failed"))? {
        ensure!(out.len() + chunk.len() <= cap, "response limit");
        out.extend_from_slice(&chunk)
    }
    check_body(&out, media)?;
    Ok(out)
}
pub fn segments(origin: &Url, list: &str) -> Result<Vec<Url>> {
    ensure!(
        list.len() <= 1048576
            && list.starts_with("#EXTM3U")
            && list.lines().any(|s| s.trim() == "#EXT-X-ENDLIST"),
        "finite HLS required"
    );
    let mut urls = vec![];
    for line in list.lines().map(str::trim).filter(|s| !s.is_empty()) {
        if line.starts_with('#') {
            ensure!(
                ![
                    "#EXT-X-KEY",
                    "#EXT-X-SESSION-KEY",
                    "#EXT-X-MAP",
                    "#EXT-X-BYTERANGE",
                    "#EXT-X-STREAM-INF",
                    "#EXT-X-GAP",
                    "#EXT-X-PART"
                ]
                .iter()
                .any(|k| line.starts_with(k))
                    && !line.contains("URI="),
                "unsupported playlist"
            );
            continue;
        }
        ensure!(urls.len() < 4096, "segment cap");
        let u = parse(origin.join(line)?.as_str())?;
        ensure!(
            origin.scheme() != "https" || u.scheme() == "https",
            "TLS downgrade"
        );
        urls.push(u)
    }
    ensure!(!urls.is_empty(), "empty playlist");
    Ok(urls)
}
fn master_variant(origin: &Url, list: &str) -> Result<Option<Url>> {
    if !list
        .lines()
        .any(|line| line.starts_with("#EXT-X-STREAM-INF:"))
    {
        return Ok(None);
    }
    ensure!(list.starts_with("#EXTM3U"), "invalid master playlist");
    let mut pending = None;
    let mut selected = None;
    let mut variants = 0;
    for line in list
        .lines()
        .skip(1)
        .map(str::trim)
        .filter(|line| !line.is_empty())
    {
        if let Some(attributes) = line.strip_prefix("#EXT-X-STREAM-INF:") {
            ensure!(pending.is_none(), "missing variant URI");
            ensure!(
                !attributes.contains("AUDIO=")
                    && !attributes.contains("VIDEO=")
                    && !attributes.contains("SUBTITLES="),
                "external renditions unsupported"
            );
            let bandwidth = attributes
                .split(',')
                .find_map(|field| field.strip_prefix("BANDWIDTH="))
                .context("missing variant bandwidth")?
                .parse::<u64>()?;
            ensure!(bandwidth > 0, "invalid bandwidth");
            pending = Some(bandwidth);
        } else if line.starts_with('#') {
            ensure!(
                !line.starts_with("#EXTINF")
                    && !line.starts_with("#EXT-X-ENDLIST")
                    && !line.starts_with("#EXT-X-KEY")
                    && !line.starts_with("#EXT-X-SESSION-")
                    && !line.starts_with("#EXT-X-MEDIA")
                    && !line.contains("URI="),
                "unsupported master playlist tag"
            );
        } else {
            let bandwidth = pending.take().context("unexpected master URI")?;
            variants += 1;
            ensure!(variants <= 32, "variant limit");
            let url = parse(origin.join(line)?.as_str())?;
            ensure!(
                origin.scheme() != "https" || url.scheme() == "https",
                "TLS downgrade"
            );
            if selected.as_ref().is_none_or(|(best, _)| bandwidth > *best) {
                selected = Some((bandwidth, url));
            }
        }
    }
    ensure!(
        pending.is_none() && selected.is_some(),
        "incomplete master playlist"
    );
    Ok(selected.map(|(_, url)| url))
}

pub fn mirror(a: &Url, b: &Url) -> bool {
    let family = |u: &Url| policy(u.host_str()?).map(|p| p.tier.as_str());
    matches!(
        family(a),
        Some("tier5_bunkr" | "tier5_pixeldrain" | "tier5_filester")
    ) && family(a) == family(b)
        && a.host() != b.host()
        && a.query().is_none()
        && b.query().is_none()
        && a.path() == b.path()
        && a.scheme() == "https"
        && b.scheme() == "https"
}
fn validate_range(start: u64, end: u64, total: u64, actual: &str, bytes: usize) -> Result<()> {
    ensure!(
        actual == format!("bytes {start}-{end}/{total}") && bytes as u64 == end - start + 1,
        "range mismatch"
    );
    Ok(())
}
pub async fn sample_media(raw: &str, output: &mut tokio::fs::File) -> Result<u64> {
    const LIMIT: u64 = 8 << 20;
    let head = request(raw, true, None).await?;
    let size = head
        .content_length()
        .or_else(|| {
            head.headers()
                .get(header::CONTENT_LENGTH)
                .and_then(|s| s.to_str().ok()?.parse().ok())
        })
        .unwrap_or(0);
    let tag = head
        .headers()
        .get(header::ETAG)
        .and_then(|v| v.to_str().ok())
        .filter(|v| v.starts_with('"') && v.ends_with('"'));
    if size > LIMIT
        && size <= (1 << 40)
        && head
            .headers()
            .get(header::ACCEPT_RANGES)
            .is_some_and(|v| v == "bytes")
        && let Some(tag) = tag
    {
        let tail = (size - LIMIT).max(LIMIT);
        for (from, to) in [(0, LIMIT - 1), (tail, size - 1)] {
            let r = request(raw, false, Some((from, to, tag))).await?;
            ensure!(
                r.headers().get(header::ETAG).is_some_and(|v| v == tag),
                "entity changed"
            );
            let range = r
                .headers()
                .get(header::CONTENT_RANGE)
                .context("range response")?
                .to_str()?
                .to_owned();
            let data = bounded(r, LIMIT as usize, from == 0).await?;
            validate_range(from, to, size, &range, data.len())?;
            output.write_all(&data).await?;
        }
    } else {
        let mut response = request(raw, false, None).await?;
        let mut remaining = LIMIT as usize;
        let mut sniff = Vec::new();
        while remaining != 0 {
            let Some(chunk) = response.chunk().await? else {
                break;
            };
            let take = chunk.len().min(remaining);
            let prefix = take.min((131072usize).saturating_sub(sniff.len()));
            sniff.extend_from_slice(&chunk[..prefix]);
            output.write_all(&chunk[..take]).await?;
            remaining -= take;
        }
        ensure!(remaining < LIMIT as usize, "empty sample");
        check_body(&sniff, true)?;
    }
    output.flush().await?;
    Ok(size)
}

const CHUNK: u64 = 1024 * 1024;
async fn download(url: &Url, out: &mut tokio::fs::File, cap: u64) -> Result<u64> {
    let raw = url.as_str();
    let pref = policy(url.host_str().unwrap());
    let mut written = 0;
    if url.path().to_lowercase().ends_with(".m3u8") {
        let r = request(raw, false, None).await?;
        let mut base = r.url().clone();
        let mut playlist = bounded(r, 1048576, false).await?;
        if let Some(variant) = master_variant(&base, std::str::from_utf8(&playlist)?)? {
            let response = request(variant.as_str(), false, None).await?;
            base = response.url().clone();
            playlist = bounded(response, 1048576, false).await?;
        }
        let urls = segments(&base, std::str::from_utf8(&playlist)?)?;
        let mut parts = stream::iter(urls)
            .map(|u| async move {
                bounded(
                    request(u.as_str(), false, None).await?,
                    8 * 1024 * 1024,
                    true,
                )
                .await
            })
            .buffered(pref.map_or(2, |p| p.concurrent_fragments.clamp(1, 3)));
        while let Some(part) = parts.try_next().await? {
            written += part.len() as u64;
            ensure!(written <= cap, "media cap");
            out.write_all(&part).await?
        }
    } else {
        let head = request(raw, true, None).await?;
        let size = head
            .headers()
            .get(header::CONTENT_LENGTH)
            .and_then(|s| s.to_str().ok()?.parse::<u64>().ok())
            .unwrap_or_default();
        let tag = head
            .headers()
            .get(header::ETAG)
            .and_then(|v| v.to_str().ok())
            .filter(|s| s.starts_with('"') && s.ends_with('"'));
        ensure!(size <= cap, "media cap");
        if let Some(tag) = tag.filter(|_| {
            size > CHUNK
                && head
                    .headers()
                    .get("accept-ranges")
                    .is_some_and(|v| v == "bytes")
        }) {
            let mut chunks = stream::iter(0..size.div_ceil(CHUNK))
                .map(|i| async move {
                    let start = i * CHUNK;
                    let end = (start + CHUNK).min(size) - 1;
                    let r = request(raw, false, Some((start, end, tag))).await?;
                    ensure!(
                        r.headers().get(header::ETAG).is_some_and(|t| t == tag),
                        "entity changed"
                    );
                    let range = r
                        .headers()
                        .get("content-range")
                        .ok_or(anyhow!("missing range"))?
                        .to_str()?
                        .to_owned();
                    let bytes = bounded(r, CHUNK as usize, start == 0).await?;
                    validate_range(start, end, size, &range, bytes.len())?;
                    Ok::<_, anyhow::Error>(bytes)
                })
                .buffered(pref.map_or(4, |p| p.range_connections.clamp(1, 4)));
            while let Some(bytes) = chunks.try_next().await? {
                out.write_all(&bytes).await?;
                written += bytes.len() as u64
            }
        } else {
            let mut r = request(raw, false, None)
                .await
                .map_err(|_| anyhow!("download failed"))?;
            let mut prefix = Vec::new();
            while let Some(bytes) = r.chunk().await.map_err(|_| anyhow!("media read failed"))? {
                written += bytes.len() as u64;
                ensure!(written <= cap, "media cap");
                if prefix.len() < 131072 {
                    prefix.extend_from_slice(&bytes[..bytes.len().min(131072 - prefix.len())]);
                }
                out.write_all(&bytes).await?;
            }
            check_body(&prefix, true)?;
        }
        ensure!(size == 0 || size == written, "length mismatch")
    }
    ensure!(written > 0, "empty media");
    out.sync_all().await?;
    Ok(written)
}
pub async fn fetch(
    raw: &str,
    alternatives: &[String],
    dest: &std::path::Path,
    cap: u64,
) -> Result<u64> {
    let primary = parse(raw)?;
    for item in std::iter::once(raw).chain(alternatives.iter().take(3).map(String::as_str)) {
        let u = parse(item)?;
        ensure!(item == raw || mirror(&primary, &u), "untrusted mirror");
        let tmp = tempfile::NamedTempFile::new_in(dest.parent().ok_or(anyhow!("destination"))?)?;
        let mut file = tokio::fs::File::from_std(tmp.reopen()?);
        let started = Instant::now();
        let result = download(&u, &mut file, cap).await;
        let mode = if u.path().to_ascii_lowercase().ends_with(".m3u8") {
            "hls"
        } else {
            "direct"
        };
        let category = if result.as_ref().is_err_and(|e| e.is::<Retry>()) {
            "temporary"
        } else {
            "transfer"
        };
        if let Some(host) = u.host_str() {
            crate::host_health::record(
                host,
                started.elapsed(),
                result.as_ref().ok().copied(),
                mode,
                category,
            );
        }
        match result {
            Ok(size) => {
                tmp.persist_noclobber(dest)?;
                return Ok(size);
            }
            Err(e) if e.is::<Retry>() => continue,
            Err(e) => return Err(e),
        }
    }
    bail!("mirrors unavailable")
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reset_cooldown() {
        let host = "qualification-reset.example.org";
        Attempt::start(host).unwrap().finish(false, Some(60));
        assert!(Attempt::start(host).is_err());
        assert_eq!(
            reset_host("HTTPS://Qualification-Reset.Example.org./path"),
            Some(true)
        );
        assert_eq!(reset_host(host), Some(false));
        Attempt::start(host).unwrap().finish(true, None);
        reset_host(host);
    }
    #[test]
    fn reserved_and_mixed() {
        for raw in [
            "http://127.1/",
            "http://2130706433/",
            "https://169.254.169.254/",
            "https://[::ffff:8.8.8.8]/",
            "https://[::1]/",
            "file:///etc/passwd",
            "https://user@example.com/",
            "https://example.com:444/",
            "https://100.100.100.200/",
        ] {
            assert!(parse(raw).is_err(), "{raw}")
        }
        assert!(
            pins(vec![
                "8.8.8.8:443".parse().unwrap(),
                "10.0.0.1:443".parse().unwrap()
            ])
            .is_err()
        );
    }
    #[test]
    fn master_rejects_protected_and_private_variants() {
        let base = parse("https://example.org/master.m3u8").unwrap();
        for input in [
            "#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nvod.m3u8",
            "#EXT-X-STREAM-INF:BANDWIDTH=1000\nhttps://169.254.169.254/private.m3u8",
            "#EXT-X-STREAM-INF:BANDWIDTH=1000,AUDIO=voice\nvod.m3u8",
            "#EXT-X-STREAM-INF:BANDWIDTH=1000\nhttp://example.org/vod.m3u8",
        ] {
            assert!(master_variant(&base, &format!("#EXTM3U\n{input}")).is_err());
        }
    }
    #[test]
    fn playlist_and_ranges() {
        let u = parse("https://example.org/path/index.m3u8").unwrap();
        for fail in [
            "#EXT-X-KEY:METHOD=AES-128",
            "http://127.0.0.1",
            "#EXT-X-MAP",
            "#EXT-X-BYTERANGE",
        ] {
            assert!(segments(&u, &format!("#EXTM3U\n{fail}\na.ts\n#EXT-X-ENDLIST")).is_err())
        }
        assert_eq!(
            segments(&u, "#EXTM3U\na.ts\n#EXT-X-ENDLIST").unwrap()[0].path(),
            "/path/a.ts"
        );
        assert!(validate_range(0, 2, 9, "bytes 0-2/9", 3).is_ok());
        assert!(validate_range(0, 2, 9, "bytes 0-3/9", 3).is_err());
        for block in [
            "cf-turnstile",
            "BunnyShield",
            "DDoS-Guard",
            "paywall",
            "widevine",
        ] {
            assert!(check_body(block.as_bytes(), false).is_err())
        }
    }
    #[test]
    fn registry_and_breaker() {
        assert_eq!(REGISTRY.len(), 3774);
        for h in REGISTRY.keys() {
            assert!(policy(h).is_some())
        }
        for _ in 0..3 {
            Attempt::start("offline").unwrap().finish(false, None)
        }
        assert!(Attempt::start("offline").is_err());
        let a = parse("https://pixeldrain.com/u/123").unwrap();
        assert!(!mirror(&a, &parse("https://filester.si/u/123").unwrap()));
        assert!(!mirror(
            &a,
            &parse("https://pixeldrain.net/u/123?sig=x").unwrap()
        ));
    }

    pub(super) async fn reply(
        u: Url,
        head: bool,
        range: Option<(u64, u64, &str)>,
    ) -> Result<Response> {
        use reqwest::ResponseBuilderExt;
        let path = u.path().to_owned();
        let builder = axum::http::Response::builder()
            .url(u)
            .header("etag", r#""a""#);
        let n = 8 * CHUNK;
        if head {
            return Ok(builder
                .header("content-length", n)
                .header("accept-ranges", "bytes")
                .body(Vec::<u8>::new())?
                .into());
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
        if path.ends_with("master.m3u8") {
            return Ok(builder.body(
                "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500\nmissing.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nchosen.m3u8\n"
            )?.into());
        }
        ensure!(!path.ends_with("missing.m3u8"));
        if path.ends_with("m3u8") {
            return Ok(builder
                .body(format!(
                    "#EXTM3U\n{}#EXT-X-ENDLIST",
                    (0..8)
                        .map(|i| format!("#EXTINF:1,\n{i}.ts\n"))
                        .collect::<String>()
                ))?
                .into());
        }
        let (start, end) = if let Some((a, b, _)) = range {
            (a, b)
        } else {
            let i = path[1..2].parse::<u64>()?;
            (i * CHUNK, (i + 1) * CHUNK - 1)
        };
        let len = (end + 1 - start) as usize;
        let data = vec![(start / CHUNK) as u8; len];
        Ok(builder
            .status(if range.is_some() { 206 } else { 200 })
            .header("content-range", format!("bytes {start}-{end}/{n}"))
            .body(data)?
            .into())
    }
    #[tokio::test]
    async fn replay_transfer() -> Result<()> {
        let root = tempfile::tempdir()?;
        for kind in ["mp4", "m3u8", "master.m3u8"] {
            let dest = root.path().join(kind);
            let start = Instant::now();
            let size = fetch(
                &format!("https://fixture.example.org/test.{kind}"),
                &[],
                &dest,
                8 * CHUNK,
            )
            .await?;
            let elapsed = start.elapsed();
            assert_eq!(size, 8 * CHUNK);
            let bytes = std::fs::read(&dest)?;
            assert!(
                bytes
                    .chunks(CHUNK as usize)
                    .enumerate()
                    .all(|(i, c)| c.iter().all(|x| *x == i as u8))
            );
            println!(
                "kind={kind} bytes={size} elapsed_us={} sha256={}",
                elapsed.as_micros(),
                crate::projection::digest(bytes)
            );
        }
        Ok(())
    }
}
