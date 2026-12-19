//! Durable, hash-chained session log (JSONL, zero dependencies).
//!
//! Mirrors the agent-loop's `session.v1.jsonl` discipline without serde: each
//! record is one line
//! `{"seq":N,"prev":"<hash>","kind":"…","event":"…","state":"…","hash":"<sha256>"}`
//! where the hash is SHA-256 over the canonical JSON of the record *without*
//! the hash field, keys in alphabetical order: `event, kind, prev, seq, state`.
//! The chain starts at `seq` 0 with `prev` = `GENESIS` (same convention as
//! [`crate::receipts`]).

use crate::sha256::hex;
use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};

const GENESIS: &str = "GENESIS";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LogKind {
    Event,
    State,
    Supersede,
}

impl LogKind {
    pub fn as_str(self) -> &'static str {
        match self {
            LogKind::Event => "event",
            LogKind::State => "state",
            LogKind::Supersede => "supersede",
        }
    }
}

pub struct SessionLog {
    path: PathBuf,
    seq: u64,
    prev: String,
}

impl SessionLog {
    /// Open (or start) a log, continuing `seq`/`prev` from the last record.
    pub fn open(path: impl AsRef<Path>) -> std::io::Result<Self> {
        let path = path.as_ref().to_path_buf();
        let (mut seq, mut prev) = (0u64, GENESIS.to_string());
        if path.exists() {
            for line in std::fs::read_to_string(&path)?.lines() {
                if line.trim().is_empty() {
                    continue;
                }
                if let Some(s) = extract_int(line, "\"seq\":") {
                    seq = s + 1;
                }
                if let Some(h) = extract_str(line, "\"hash\":\"") {
                    prev = h;
                }
            }
        }
        Ok(Self { path, seq, prev })
    }

    /// Append one record and return its hash.
    pub fn append(&mut self, kind: LogKind, event: &str, state: &str) -> Result<String, String> {
        let event_json = quote(event);
        let state_json = quote(state);
        let prev_json = quote(&self.prev);
        let kind_json = quote(kind.as_str());
        let canonical = preimage(self.seq, &prev_json, &kind_json, &event_json, &state_json);
        let hash = hex(canonical.as_bytes());
        let rec = format!(
            "{{\"seq\":{},\"prev\":{},\"kind\":{},\"event\":{},\"state\":{},\"hash\":\"{}\"}}\n",
            self.seq, prev_json, kind_json, event_json, state_json, hash
        );
        let mut f = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)
            .map_err(|e| e.to_string())?;
        f.write_all(rec.as_bytes()).map_err(|e| e.to_string())?;
        self.seq += 1;
        self.prev = hash.clone();
        Ok(hash)
    }
}

/// The canonical preimage: `{event, kind, prev, seq, state}` in alphabetical
/// key order, compact separators, raw JSON values verbatim.
fn preimage(seq: u64, prev_json: &str, kind_json: &str, event_json: &str, state_json: &str) -> String {
    format!(
        "{{\"event\":{event_json},\"kind\":{kind_json},\"prev\":{prev_json},\"seq\":{seq},\"state\":{state_json}}}"
    )
}

/// Verify the whole chain and return `(event, state)` pairs in order.
pub fn replay(path: impl AsRef<Path>) -> Result<Vec<(String, String)>, String> {
    let text = std::fs::read_to_string(path.as_ref()).map_err(|e| e.to_string())?;
    let mut out = Vec::new();
    let mut prev = GENESIS.to_string();
    let mut expected = 0u64;
    for line in text.lines() {
        if line.trim().is_empty() {
            continue;
        }
        let ms = members(line).ok_or_else(|| format!("malformed record at seq {expected}"))?;
        let seq = field(&ms, "seq")
            .and_then(|v| v.parse::<u64>().ok())
            .ok_or_else(|| format!("missing seq at seq {expected}"))?;
        if seq != expected {
            return Err(format!("seq mismatch at seq {expected}: found {seq}"));
        }
        let prev_json = field(&ms, "prev").ok_or_else(|| format!("missing prev at seq {seq}"))?;
        let kind_json = field(&ms, "kind").ok_or_else(|| format!("missing kind at seq {seq}"))?;
        let event_json = field(&ms, "event").ok_or_else(|| format!("missing event at seq {seq}"))?;
        let state_json = field(&ms, "state").ok_or_else(|| format!("missing state at seq {seq}"))?;
        let hash = field(&ms, "hash")
            .and_then(unquote)
            .ok_or_else(|| format!("missing hash at seq {seq}"))?;
        if unquote(prev_json) != Some(prev.as_str()) {
            return Err(format!("prev mismatch at seq {seq}"));
        }
        if hex(preimage(seq, prev_json, kind_json, event_json, state_json).as_bytes()) != hash {
            return Err(format!("hash mismatch at seq {seq}"));
        }
        let event = unquote(event_json)
            .and_then(unescape)
            .ok_or_else(|| format!("bad event string at seq {seq}"))?;
        let state = unquote(state_json)
            .and_then(unescape)
            .ok_or_else(|| format!("bad state string at seq {seq}"))?;
        out.push((event, state));
        prev = hash.to_string();
        expected += 1;
    }
    Ok(out)
}

/// The last logged state, after verifying the chain; `None` for an empty log.
pub fn latest_state(path: impl AsRef<Path>) -> Result<Option<String>, String> {
    Ok(replay(path)?.pop().map(|(_, state)| state))
}

// --- minimal JSON handling for the fixed record shape -----------------------

/// Top-level members of one record line as (key, raw JSON value) pairs.
fn members(line: &str) -> Option<Vec<(&str, &str)>> {
    let b = line.as_bytes();
    let mut i = 0;
    skip_ws(b, &mut i);
    if b.get(i) != Some(&b'{') {
        return None;
    }
    i += 1;
    let mut out = Vec::new();
    loop {
        skip_ws(b, &mut i);
        if b.get(i) == Some(&b'}') {
            return Some(out);
        }
        let key_start = i;
        scan_string(b, &mut i)?;
        let key = &line[key_start + 1..i - 1];
        skip_ws(b, &mut i);
        if b.get(i) != Some(&b':') {
            return None;
        }
        i += 1;
        skip_ws(b, &mut i);
        let v_start = i;
        scan_value(b, &mut i)?;
        out.push((key, &line[v_start..i]));
        skip_ws(b, &mut i);
        match b.get(i) {
            Some(&b',') => i += 1,
            Some(&b'}') => return Some(out),
            _ => return None,
        }
    }
}

fn field<'a>(ms: &[(&'a str, &'a str)], key: &str) -> Option<&'a str> {
    ms.iter().find(|(k, _)| *k == key).map(|(_, v)| *v)
}

fn scan_value(b: &[u8], i: &mut usize) -> Option<()> {
    match *b.get(*i)? {
        b'"' => scan_string(b, i)?,
        b'0'..=b'9' => {
            while matches!(b.get(*i), Some(c) if c.is_ascii_digit()) {
                *i += 1;
            }
        }
        _ => return None,
    }
    Some(())
}

fn scan_string(b: &[u8], i: &mut usize) -> Option<()> {
    if b.get(*i) != Some(&b'"') {
        return None;
    }
    *i += 1;
    while let Some(&c) = b.get(*i) {
        match c {
            b'"' => {
                *i += 1;
                return Some(());
            }
            b'\\' => match *b.get(*i + 1)? {
                b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => *i += 2,
                b'u' => {
                    for k in 0..4 {
                        if !b.get(*i + 2 + k)?.is_ascii_hexdigit() {
                            return None;
                        }
                    }
                    *i += 6;
                }
                _ => return None,
            },
            0x00..=0x1f => return None,
            _ => *i += 1,
        }
    }
    None
}

fn skip_ws(b: &[u8], i: &mut usize) {
    while let Some(&c) = b.get(*i) {
        if c == b' ' || c == b'\n' || c == b'\r' || c == b'\t' {
            *i += 1;
        } else {
            break;
        }
    }
}

/// Quote, backslash, `\n \r \t \b \f`, `\u00XX` for other controls; non-ASCII
/// passes through as UTF-8 (same escaper as the receipt log).
fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

fn quote(s: &str) -> String {
    format!("\"{}\"", json_escape(s))
}

fn unquote(raw: &str) -> Option<&str> {
    raw.strip_prefix('"')?.strip_suffix('"')
}

fn unescape(s: &str) -> Option<String> {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next()? {
            '"' => out.push('"'),
            '\\' => out.push('\\'),
            '/' => out.push('/'),
            'b' => out.push('\u{8}'),
            'f' => out.push('\u{c}'),
            'n' => out.push('\n'),
            'r' => out.push('\r'),
            't' => out.push('\t'),
            'u' => {
                let hex: String = (0..4).map(|_| chars.next()).collect::<Option<String>>()?;
                out.push(char::from_u32(u32::from_str_radix(&hex, 16).ok()?)?);
            }
            _ => return None,
        }
    }
    Some(out)
}

fn extract_int(line: &str, marker: &str) -> Option<u64> {
    let start = line.find(marker)? + marker.len();
    let rest = &line[start..];
    let end = rest.find(|c: char| !c.is_ascii_digit())?;
    rest[..end].parse().ok()
}

fn extract_str(line: &str, marker: &str) -> Option<String> {
    let start = line.find(marker)? + marker.len();
    let rest = &line[start..];
    let end = rest.find('"')?;
    Some(rest[..end].to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn tmp() -> PathBuf {
        let n = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
        std::env::temp_dir().join(format!("savvy-session-log-{n}.jsonl"))
    }

    #[test]
    fn kinds() {
        assert_eq!(LogKind::Event.as_str(), "event");
        assert_eq!(LogKind::State.as_str(), "state");
        assert_eq!(LogKind::Supersede.as_str(), "supersede");
    }

    #[test]
    fn append_three_and_replay() {
        let path = tmp();
        let mut log = SessionLog::open(&path).unwrap();
        log.append(LogKind::Event, "session.start", "notice_pending").unwrap();
        log.append(LogKind::State, "notice.ack", "consent_pending").unwrap();
        log.append(LogKind::Supersede, "correction", "listening").unwrap();
        let pairs = replay(&path).unwrap();
        assert_eq!(
            pairs,
            vec![
                ("session.start".to_string(), "notice_pending".to_string()),
                ("notice.ack".to_string(), "consent_pending".to_string()),
                ("correction".to_string(), "listening".to_string()),
            ]
        );
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn first_hash_matches_python_canonical_json() {
        // python -c 'import json,hashlib; d={"seq":0,"prev":"GENESIS","kind":"event",
        //   "event":"session.start","state":"notice_pending"};
        //   s=json.dumps(d,sort_keys=True,separators=(",",":"));
        //   print(hashlib.sha256(s.encode()).hexdigest())'
        let path = tmp();
        let mut log = SessionLog::open(&path).unwrap();
        let h = log.append(LogKind::Event, "session.start", "notice_pending").unwrap();
        assert_eq!(h, "f731eaa0472f009768d0eaf88fa245527ab68cf9006546317c3984f6d849778b");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn tampered_field_is_err_naming_seq() {
        let path = tmp();
        let mut log = SessionLog::open(&path).unwrap();
        log.append(LogKind::Event, "session.start", "notice_pending").unwrap();
        log.append(LogKind::State, "notice.ack", "consent_pending").unwrap();
        log.append(LogKind::State, "consent.granted", "listening").unwrap();
        let text = std::fs::read_to_string(&path).unwrap();
        std::fs::write(&path, text.replace("\"consent_pending\"", "\"listening\"")).unwrap();
        let err = replay(&path).unwrap_err();
        assert!(err.contains("seq 1"), "{err}");
        assert!(latest_state(&path).is_err());
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn tampered_hash_is_err() {
        let path = tmp();
        let mut log = SessionLog::open(&path).unwrap();
        log.append(LogKind::Event, "a", "b").unwrap();
        let text = std::fs::read_to_string(&path).unwrap();
        let forged = text.replace(&log.prev, &"0".repeat(64));
        std::fs::write(&path, forged).unwrap();
        assert!(replay(&path).unwrap_err().contains("seq 0"));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn resume_continues_seq_and_chain() {
        let path = tmp();
        {
            let mut log = SessionLog::open(&path).unwrap();
            log.append(LogKind::Event, "one", "s1").unwrap();
            log.append(LogKind::Event, "two", "s2").unwrap();
        }
        let mut log = SessionLog::open(&path).unwrap();
        log.append(LogKind::Event, "three", "s3").unwrap();
        let lines: Vec<_> = std::fs::read_to_string(&path).unwrap().lines().map(str::to_string).collect();
        assert_eq!(lines.len(), 3);
        assert!(lines[2].contains("\"seq\":2"), "{}", lines[2]);
        assert_eq!(replay(&path).unwrap().len(), 3);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn escaping_roundtrip() {
        let path = tmp();
        let mut log = SessionLog::open(&path).unwrap();
        let event = "he said \"hi\"\nline2\t\\end";
        let state = "हिन्दी ✓ state";
        log.append(LogKind::Event, event, state).unwrap();
        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(raw.contains("\\\"hi\\\""), "{raw}");
        assert!(raw.contains("\\nline2"), "{raw}");
        assert!(raw.contains("हिन्दी ✓"), "{raw}");
        assert_eq!(replay(&path).unwrap(), vec![(event.to_string(), state.to_string())]);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn latest_state_and_empty() {
        let path = tmp();
        std::fs::write(&path, "").unwrap();
        assert_eq!(replay(&path).unwrap(), Vec::new());
        assert_eq!(latest_state(&path).unwrap(), None);
        let mut log = SessionLog::open(&path).unwrap();
        log.append(LogKind::State, "a", "first").unwrap();
        log.append(LogKind::State, "b", "second").unwrap();
        assert_eq!(latest_state(&path).unwrap(), Some("second".to_string()));
        let _ = std::fs::remove_file(&path);
    }
}
