//! Metainfo is never passed to an RPC. Hash only the original bencoded info
//! dictionary and discard all tracker, comment and web seed fields.
use axum::http::StatusCode as S;
use serde_json::{Value, json};
use sha1::{Digest, Sha1};
struct Reader<'a> {
    buf: &'a [u8],
    pos: usize,
    left: usize,
    info: Option<&'a [u8]>,
}
impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Option<&'a [u8]> {
        let end = self.pos.checked_add(n)?;
        let value = self.buf.get(self.pos..end)?;
        self.pos = end;
        Some(value)
    }
    fn token(&mut self, end: u8, max: usize) -> Option<&'a str> {
        let len = self
            .buf
            .get(self.pos..)?
            .iter()
            .take(max)
            .position(|b| *b == end)?;
        let raw = self.take(len + 1)?;
        std::str::from_utf8(&raw[..len]).ok()
    }
    fn value(&mut self, depth: usize) -> Option<Option<&'a [u8]>> {
        self.left = self.left.checked_sub(1)?;
        if depth > 40 {
            return None;
        }
        let tag = *self.buf.get(self.pos)?;
        match tag {
            b'd' | b'l' => {
                self.pos += 1;
                while *self.buf.get(self.pos)? != b'e' {
                    if tag == b'd' {
                        let key = self.value(depth + 1)??;
                        if depth == 0 && key == b"info" {
                            if self.info.is_some() || *self.buf.get(self.pos)? != b'd' {
                                return None;
                            }
                            let start = self.pos;
                            self.value(depth + 1)?;
                            if self.pos - start <= 2 {
                                return None;
                            }
                            self.info = self.buf.get(start..self.pos);
                            continue;
                        }
                    }
                    self.value(depth + 1)?;
                }
                self.pos += 1;
            }
            b'i' => {
                self.pos += 1;
                self.token(b'e', 31)?.parse::<i128>().ok()?;
            }
            b'0'..=b'9' => {
                let n = self.token(b':', 10)?.parse().ok()?;
                return Some(Some(self.take(n)?));
            }
            _ => return None,
        }
        Some(None)
    }
}
fn magnet(buf: &[u8]) -> Option<String> {
    if buf.first() != Some(&b'd') || buf.len() > crate::subtitle_upload::LIMIT {
        return None;
    }
    let mut r = Reader {
        buf,
        pos: 0,
        left: 100000,
        info: None,
    };
    r.value(0)?;
    if r.pos != buf.len() {
        return None;
    }
    use std::fmt::Write;
    let mut s = String::from("magnet:?xt=urn:btih:");
    for byte in Sha1::digest(r.info?) {
        write!(s, "{byte:02x}").ok()?
    }
    Some(s)
}
pub fn parse(filename: &str, bytes: &[u8]) -> Result<Value, S> {
    let name = filename.rsplit_once('.').ok_or(S::BAD_REQUEST)?.0.trim();
    if name.len() > 240
        || name.contains(['/', char::from(92)])
        || name.chars().any(char::is_control)
        || name.starts_with('.')
    {
        return Err(S::BAD_REQUEST);
    }
    let uri = magnet(bytes).ok_or(S::BAD_REQUEST)?;
    Ok(json!({"extension":"torrent","name":if name.is_empty(){"torrent"}else{name},"uri":uri}))
}
#[test]
fn bounded_tracker_free() {
    let a = magnet(b"d4:infod4:name1:xee").unwrap();
    assert_eq!(
        a,
        magnet(b"d8:announce9:localhost4:infod4:name1:xee").unwrap()
    );
    assert!(!a.contains("localhost"));
    for bad in [
        b"d4:infodee".as_slice(),
        b"d4:infod1:a1:be4:infod1:c1:dee",
        b"d4:infod4:name1:xeejunk",
        b"d4:info999999999:x",
    ] {
        assert!(magnet(bad).is_none())
    }
    assert!(parse("../x.torrent", b"d4:infod4:name1:xee").is_err());
}
