//! Hash-chained JSONL receipts (Dirgha Science discipline) + timing payloads.
//! Receipts record decisions/evidence hashes only — media and secrets are
//! rejected at the boundary, not redacted after.
//!
//! The hash preimage is canonical JSON of the record body, identical to the
//! Python core: `{"kind":…,"payload":…,"prev":…,"seq":…}` with keys in that
//! exact alphabetical order and compact separators. The payload is itself
//! canonicalized (object keys sorted recursively, values preserved verbatim).

use crate::sha256::hex;
use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};

// Substring rule on lowercased text, same list and semantics as Python's
// `_FORBIDDEN_KEYS`: "token_count" is rejected because it contains "token".
const FORBIDDEN: &[&str] = &["screenshot", "audio", "password", "secret", "api_key", "token", "credential"];
const MAX_PAYLOAD_DEPTH: usize = 32;

pub struct ReceiptLog {
    path: PathBuf,
    seq: u64,
    prev: String,
}

impl ReceiptLog {
    pub fn open(path: impl AsRef<Path>) -> std::io::Result<Self> {
        let path = path.as_ref().to_path_buf();
        let (mut seq, mut prev) = (0u64, "GENESIS".to_string());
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

    pub fn append(&mut self, kind: &str, payload_json: &str) -> Result<String, String> {
        check_forbidden_json(payload_json)?;
        let prev_json = quote(&self.prev);
        let kind_json = quote(kind);
        let canonical = canonical_preimage(self.seq, &prev_json, &kind_json, payload_json)?;
        let hash = hex(canonical.as_bytes());
        let rec = format!(
            "{{\"seq\":{},\"prev\":{},\"kind\":{},\"payload\":{},\"hash\":\"{}\"}}\n",
            self.seq, prev_json, kind_json, payload_json, hash
        );
        let mut f = OpenOptions::new().create(true).append(true).open(&self.path).map_err(|e| e.to_string())?;
        f.write_all(rec.as_bytes()).map_err(|e| e.to_string())?;
        self.seq += 1;
        self.prev = hash.clone();
        Ok(hash)
    }
}

/// The shared preimage: canonical JSON of `{kind, payload, prev, seq}`.
fn canonical_preimage(seq: u64, prev_json: &str, kind_json: &str, payload_json: &str) -> Result<String, String> {
    let payload = canonical_json(payload_json)?;
    Ok(format!(
        "{{\"kind\":{kind_json},\"payload\":{payload},\"prev\":{prev_json},\"seq\":{seq}}}"
    ))
}

/// Walk a JSON payload and reject forbidden keys (case-insensitive substring,
/// same list as Python's `_FORBIDDEN_KEYS`) at any nesting depth, including
/// keys inside arrays. Only keys are checked; prose in values is not scanned,
/// matching Python's `_contains_forbidden`. Also validates the payload is a
/// complete JSON value before anything is written.
fn check_forbidden_json(input: &str) -> Result<(), String> {
    let b = input.as_bytes();
    let mut i = 0;
    check_forbidden_value(b, &mut i, 0, "")?;
    skip_ws(b, &mut i);
    if i != b.len() {
        return Err("trailing characters after JSON value".into());
    }
    Ok(())
}

fn check_forbidden_value(b: &[u8], i: &mut usize, depth: usize, path: &str) -> Result<(), String> {
    if depth > MAX_PAYLOAD_DEPTH {
        return Err("payload nesting too deep".into());
    }
    skip_ws(b, i);
    match b.get(*i) {
        Some(&b'{') => {
            *i += 1;
            skip_ws(b, i);
            if b.get(*i) == Some(&b'}') {
                *i += 1;
                return Ok(());
            }
            loop {
                skip_ws(b, i);
                if b.get(*i) != Some(&b'"') {
                    return Err("expected object key".into());
                }
                let start = *i;
                let end = scan_string(b, i)?;
                let raw_key =
                    std::str::from_utf8(&b[start..end]).map_err(|_| "invalid UTF-8 in key")?;
                let key = decode_json_string(raw_key);
                let child = if path.is_empty() { key.clone() } else { format!("{path}.{key}") };
                let lower = key.to_lowercase();
                if FORBIDDEN.iter().any(|bad| lower.contains(bad)) {
                    return Err(format!(
                        "receipt payload key {child:?} forbidden (no media/secrets in receipts)"
                    ));
                }
                skip_ws(b, i);
                if b.get(*i) != Some(&b':') {
                    return Err("expected ':' after object key".into());
                }
                *i += 1;
                check_forbidden_value(b, i, depth + 1, &child)?;
                skip_ws(b, i);
                match b.get(*i) {
                    Some(&b',') => *i += 1,
                    Some(&b'}') => {
                        *i += 1;
                        break;
                    }
                    _ => return Err("expected ',' or '}'".into()),
                }
            }
            Ok(())
        }
        Some(&b'[') => {
            *i += 1;
            skip_ws(b, i);
            if b.get(*i) == Some(&b']') {
                *i += 1;
                return Ok(());
            }
            let mut index = 0usize;
            loop {
                let child = format!("{path}[{index}]");
                check_forbidden_value(b, i, depth + 1, &child)?;
                index += 1;
                skip_ws(b, i);
                match b.get(*i) {
                    Some(&b',') => *i += 1,
                    Some(&b']') => {
                        *i += 1;
                        break;
                    }
                    _ => return Err("expected ',' or ']'".into()),
                }
            }
            Ok(())
        }
        Some(&b'"') => {
            parse_string(b, i)?;
            Ok(())
        }
        Some(&b't') => {
            parse_literal(b, i, "true")?;
            Ok(())
        }
        Some(&b'f') => {
            parse_literal(b, i, "false")?;
            Ok(())
        }
        Some(&b'n') => {
            parse_literal(b, i, "null")?;
            Ok(())
        }
        Some(&b'-') | Some(&(b'0'..=b'9')) => {
            parse_number(b, i)?;
            Ok(())
        }
        _ => Err("invalid JSON value".into()),
    }
}

/// Decode a validated JSON string token (quotes included) so forbidden-key
/// checks match the parsed key, including keys written with `\uXXXX` escapes.
fn decode_json_string(raw: &str) -> String {
    let inner = raw.strip_prefix('"').and_then(|s| s.strip_suffix('"')).unwrap_or(raw);
    let mut out = String::with_capacity(inner.len());
    let mut chars = inner.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next() {
            Some('"') => out.push('"'),
            Some('\\') => out.push('\\'),
            Some('/') => out.push('/'),
            Some('b') => out.push('\u{8}'),
            Some('f') => out.push('\u{c}'),
            Some('n') => out.push('\n'),
            Some('r') => out.push('\r'),
            Some('t') => out.push('\t'),
            Some('u') => {
                let hex: String = chars.by_ref().take(4).collect();
                let code = u32::from_str_radix(&hex, 16).unwrap_or(0xFFFD);
                if (0xD800..=0xDBFF).contains(&code) {
                    let saved: Vec<char> = chars.clone().take(6).collect();
                    if saved.len() == 6 && saved[0] == '\\' && saved[1] == 'u' {
                        let low_hex: String = saved[2..6].iter().collect();
                        if let Ok(low) = u32::from_str_radix(&low_hex, 16) {
                            if (0xDC00..=0xDFFF).contains(&low) {
                                for _ in 0..6 {
                                    chars.next();
                                }
                                let cp = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00);
                                out.push(char::from_u32(cp).unwrap_or('\u{FFFD}'));
                                continue;
                            }
                        }
                    }
                    out.push('\u{FFFD}');
                } else {
                    out.push(char::from_u32(code).unwrap_or('\u{FFFD}'));
                }
            }
            Some(other) => out.push(other),
            None => break,
        }
    }
    out
}

/// Re-serialize JSON with object keys sorted recursively and compact
/// separators; scalar values are preserved verbatim. Invalid JSON or nesting
/// deeper than [`MAX_PAYLOAD_DEPTH`] is an error.
fn canonical_json(input: &str) -> Result<String, String> {
    let bytes = input.as_bytes();
    let mut i = 0;
    let out = parse_value(bytes, &mut i, 0)?;
    skip_ws(bytes, &mut i);
    if i != bytes.len() {
        return Err("trailing characters after JSON value".into());
    }
    Ok(out)
}

fn parse_value(b: &[u8], i: &mut usize, depth: usize) -> Result<String, String> {
    if depth > MAX_PAYLOAD_DEPTH {
        return Err("payload nesting too deep".into());
    }
    skip_ws(b, i);
    match b.get(*i) {
        Some(&b'{') => parse_object(b, i, depth),
        Some(&b'[') => parse_array(b, i, depth),
        Some(&b'"') => parse_string(b, i),
        Some(&b't') => parse_literal(b, i, "true"),
        Some(&b'f') => parse_literal(b, i, "false"),
        Some(&b'n') => parse_literal(b, i, "null"),
        Some(&b'-') | Some(&(b'0'..=b'9')) => parse_number(b, i),
        _ => Err("invalid JSON value".into()),
    }
}

fn parse_object(b: &[u8], i: &mut usize, depth: usize) -> Result<String, String> {
    *i += 1; // '{'
    let mut members: Vec<(String, String, String)> = Vec::new(); // (sort key, key text, value)
    skip_ws(b, i);
    if b.get(*i) == Some(&b'}') {
        *i += 1;
        return Ok("{}".into());
    }
    loop {
        skip_ws(b, i);
        let (key_raw, sort_key) = match b.get(*i) {
            Some(&b'"') => {
                let start = *i;
                let end = scan_string(b, i)?;
                let raw = std::str::from_utf8(&b[start..end]).map_err(|_| "invalid UTF-8 in key")?;
                (raw.to_string(), raw[1..raw.len() - 1].to_string())
            }
            _ => return Err("expected object key".into()),
        };
        skip_ws(b, i);
        if b.get(*i) != Some(&b':') {
            return Err("expected ':' after object key".into());
        }
        *i += 1;
        let value = parse_value(b, i, depth + 1)?;
        members.push((sort_key, key_raw, value));
        skip_ws(b, i);
        match b.get(*i) {
            Some(&b',') => *i += 1,
            Some(&b'}') => {
                *i += 1;
                break;
            }
            _ => return Err("expected ',' or '}'".into()),
        }
    }
    members.sort_by(|a, b| a.0.cmp(&b.0));
    let body: Vec<String> = members.into_iter().map(|(_, k, v)| format!("{k}:{v}")).collect();
    Ok(format!("{{{}}}", body.join(",")))
}

fn parse_array(b: &[u8], i: &mut usize, depth: usize) -> Result<String, String> {
    *i += 1; // '['
    let mut items = Vec::new();
    skip_ws(b, i);
    if b.get(*i) == Some(&b']') {
        *i += 1;
        return Ok("[]".into());
    }
    loop {
        items.push(parse_value(b, i, depth + 1)?);
        skip_ws(b, i);
        match b.get(*i) {
            Some(&b',') => *i += 1,
            Some(&b']') => {
                *i += 1;
                break;
            }
            _ => return Err("expected ',' or ']'".into()),
        }
    }
    Ok(format!("[{}]", items.join(",")))
}

/// Validates a JSON string token and returns it verbatim (quotes included).
fn parse_string(b: &[u8], i: &mut usize) -> Result<String, String> {
    let start = *i;
    let end = scan_string(b, i)?;
    Ok(std::str::from_utf8(&b[start..end])
        .map_err(|_| "invalid UTF-8 in string")?
        .to_string())
}

fn scan_string(b: &[u8], i: &mut usize) -> Result<usize, String> {
    if b.get(*i) != Some(&b'"') {
        return Err("expected string".into());
    }
    *i += 1;
    while let Some(&c) = b.get(*i) {
        match c {
            b'"' => {
                *i += 1;
                return Ok(*i);
            }
            b'\\' => {
                let e = *b.get(*i + 1).ok_or("unfinished escape")?;
                match e {
                    b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => *i += 2,
                    b'u' => {
                        for k in 0..4 {
                            let h = *b.get(*i + 2 + k).ok_or("short unicode escape")?;
                            if !h.is_ascii_hexdigit() {
                                return Err("bad unicode escape".into());
                            }
                        }
                        *i += 6;
                    }
                    _ => return Err("bad escape".into()),
                }
            }
            0x00..=0x1f => return Err("unescaped control character in string".into()),
            _ => *i += 1,
        }
    }
    Err("unterminated string".into())
}

fn parse_number(b: &[u8], i: &mut usize) -> Result<String, String> {
    let start = *i;
    if b.get(*i) == Some(&b'-') {
        *i += 1;
    }
    match b.get(*i) {
        Some(&b'0') => *i += 1,
        Some(c) if c.is_ascii_digit() => {
            while matches!(b.get(*i), Some(c) if c.is_ascii_digit()) {
                *i += 1;
            }
        }
        _ => return Err("invalid number".into()),
    }
    if b.get(*i) == Some(&b'.') {
        *i += 1;
        if !matches!(b.get(*i), Some(c) if c.is_ascii_digit()) {
            return Err("invalid fraction".into());
        }
        while matches!(b.get(*i), Some(c) if c.is_ascii_digit()) {
            *i += 1;
        }
    }
    if matches!(b.get(*i), Some(&b'e') | Some(&b'E')) {
        *i += 1;
        if matches!(b.get(*i), Some(&b'+') | Some(&b'-')) {
            *i += 1;
        }
        if !matches!(b.get(*i), Some(c) if c.is_ascii_digit()) {
            return Err("invalid exponent".into());
        }
        while matches!(b.get(*i), Some(c) if c.is_ascii_digit()) {
            *i += 1;
        }
    }
    std::str::from_utf8(&b[start..*i]).map(|s| s.to_string()).map_err(|_| "invalid number".into())
}

fn parse_literal(b: &[u8], i: &mut usize, word: &str) -> Result<String, String> {
    if b[*i..].starts_with(word.as_bytes()) {
        *i += word.len();
        Ok(word.to_string())
    } else {
        Err("invalid literal".into())
    }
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

/// Minimal JSON string escaper matching Python `json.dumps(ensure_ascii=False)`:
/// quote, backslash, `\n \r \t \b \f`, `\u00XX` for other controls; non-ASCII
/// passes through as UTF-8.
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

/// Raw JSON text of a top-level member of one record line.
fn member<'a>(line: &'a str, key: &str) -> Option<&'a str> {
    let b = line.as_bytes();
    let mut i = 0;
    skip_ws(b, &mut i);
    if b.get(i) != Some(&b'{') {
        return None;
    }
    i += 1;
    loop {
        skip_ws(b, &mut i);
        if b.get(i) == Some(&b'}') {
            return None;
        }
        let start = i;
        let end = scan_string(b, &mut i).ok()?;
        let k = &line[start + 1..end - 1];
        skip_ws(b, &mut i);
        if b.get(i) != Some(&b':') {
            return None;
        }
        i += 1;
        skip_ws(b, &mut i);
        let v_start = i;
        parse_value(b, &mut i, 0).ok()?;
        if k == key {
            return Some(&line[v_start..i]);
        }
        skip_ws(b, &mut i);
        match b.get(i) {
            Some(&b',') => i += 1,
            Some(&b'}') => return None,
            _ => return None,
        }
    }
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

/// Six-phase timing record, receipt-safe: fixed keys, numbers only.
pub const TIMING_PHASES: &[&str] = &["observe", "transport", "inference", "dispatch", "app_response", "feedback"];

pub fn timing_payload(phases: &[(&str, f64)]) -> Result<String, String> {
    let mut parts = Vec::new();
    for (k, v) in phases {
        if !TIMING_PHASES.contains(k) {
            return Err(format!("unknown timing phase {k:?}"));
        }
        parts.push(format!("\"{k}\":{v:.3}"));
    }
    Ok(format!("{{{}}}", parts.join(",")))
}

/// Compile verified trajectory events into a deterministic replay workflow.
/// Only executed+verified steps enter; the rest are dropped and counted.
pub fn compile_workflow(events: &[(&str, &str, bool, bool)]) -> (usize, usize) {
    // (kind, text, executed, verified) -> (steps_kept, dropped)
    let kept = events.iter().filter(|e| e.2 && e.3).count();
    (kept, events.len() - kept)
}

pub fn verify(path: impl AsRef<Path>) -> Result<usize, String> {
    let text = std::fs::read_to_string(path.as_ref()).map_err(|e| e.to_string())?;
    let (mut prev, mut expected) = ("GENESIS".to_string(), 0u64);
    for line in text.lines() {
        if line.trim().is_empty() {
            continue;
        }
        let seq = member(line, "seq").and_then(|v| v.parse::<u64>().ok()).ok_or("missing seq")?;
        let prev_json = member(line, "prev").ok_or("missing prev")?;
        let kind_json = member(line, "kind").ok_or("missing kind")?;
        let payload = member(line, "payload").ok_or("missing payload")?;
        let hash = member(line, "hash").and_then(unquote).ok_or("missing hash")?;
        if seq != expected {
            return Err(format!("seq gap at {expected}"));
        }
        if unquote(prev_json) != Some(prev.as_str()) {
            return Err(format!("prev mismatch at seq {expected}"));
        }
        let canonical = canonical_preimage(seq, prev_json, kind_json, payload)?;
        let mut ok = hex(canonical.as_bytes()) == hash;
        if !ok {
            // Backwards compatibility: chains written before the canonical-JSON
            // fix hashed "{seq}|{prev}|{kind}|{payload_json}".
            let legacy = format!("{seq}|{prev}|{}|{payload}", unquote(kind_json).unwrap_or(""));
            ok = hex(legacy.as_bytes()) == hash;
        }
        if !ok {
            return Err(format!("hash mismatch at seq {expected}"));
        }
        prev = hash.to_string();
        expected += 1;
    }
    Ok(expected as usize)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn tmp() -> PathBuf {
        let n = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
        std::env::temp_dir().join(format!("savvy-receipts-{n}.jsonl"))
    }

    #[test]
    fn chain_and_reject() {
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        log.append("session.start", "{\"mode\":\"dry-run\"}").unwrap();
        log.append("action", "{\"kind\":\"click\",\"verified\":true}").unwrap();
        assert_eq!(verify(&path).unwrap(), 2);
        assert!(log.append("bad", "{\"screenshot\":\"...\"}").is_err());
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn nested_forbidden_keys_rejected() {
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        let err = log.append("decision", "{\"meta\":{\"screenshot\":\"frame.png\"}}").unwrap_err();
        assert!(err.contains("meta.screenshot"), "{err}");
        let err = log.append("decision", "{\"a\":[{\"ok\":1},{\"password\":\"x\"}]}").unwrap_err();
        assert!(err.contains("a[1].password"), "{err}");
        // Unicode-escaped keys are decoded before matching.
        assert!(log.append("decision", "{\"s\\u0063reenshot\":\"frame.png\"}").is_err());
        // Prose in a value is not a key and must not false-positive.
        log.append("decision", "{\"note\":\"the secret is in the vault\"}").unwrap();
        assert!(verify(&path).is_ok());
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn invalid_json_rejected_before_writing() {
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        assert!(log.append("bad", "{not json}").is_err());
        assert!(!path.exists());
        assert!(log.append("bad", "{\"note\":\"ok\"} trailing").is_err());
        assert!(log.append("bad", "{\"note\":\"ok\"").is_err());
        assert!(!path.exists());
    }

    // Pinned from the Python core:
    //   python -c "import json,hashlib; h=lambda b: hashlib.sha256(json.dumps(b,sort_keys=True,separators=(',',':')).encode()).hexdigest(); ..."
    #[test]
    fn canonical_hash_matches_python() {
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        let h0 = log.append("session.start", "{\"mode\":\"dry-run\"}").unwrap();
        assert_eq!(h0, "0a96b2ef49c8b5a0caca8cd779e2e60898017f8a0884f006d85c0d4a69519e67");
        let h1 = log.append("action", "{\"kind\":\"click\",\"verified\":true}").unwrap();
        assert_eq!(h1, "46bdc9298eb75f5bebf98aeb715098fc5478e18299aec773c6a9c42b704214fc");
        assert_eq!(verify(&path).unwrap(), 2);
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn payload_is_canonicalized_before_hashing() {
        // Python: _hash({"seq":0,"prev":"GENESIS","kind":"decision",
        //               "payload":{"b":1,"a":{"d":2,"c":[3,2]}}})
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        let h = log.append("decision", "{\"b\":1,\"a\":{\"d\":2,\"c\":[3,2]}}").unwrap();
        assert_eq!(h, "a6311b3398d26f9986d5eef28a3dca9d5513dce594000f6800735e82fd004a59");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn string_escapes_match_python() {
        // Python: _hash(... payload {"s": "a\nb\t\"q\""})
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        let h = log.append("note", "{\"s\":\"a\\nb\\t\\\"q\\\"\"}").unwrap();
        assert_eq!(h, "86878f588ef3a3cc971dd857dbb40e76e8ac23a36cb42c988b8ec25e1a0e950b");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn invalid_payload_json_rejected() {
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        assert!(log.append("bad", "{not json}").is_err());
        assert!(log.append("bad", "{\"a\":1} trailing").is_err());
        assert!(log.append("bad", "[1,2]").is_ok()); // arrays are valid JSON payloads
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn forbidden_substring_matches_python() {
        let path = tmp();
        let mut log = ReceiptLog::open(&path).unwrap();
        assert!(log.append("stats", "{\"token_count\":5}").is_err());
        assert!(log.append("stats", "{\"usage\":{\"Token_Count\":5}}").is_err());
        assert!(log.append("ok", "{\"note\":\"ok\"}").is_ok());
        let _ = std::fs::remove_file(&path);
    }

    /// Regenerate tests/fixtures/rust-receipt.jsonl:
    ///   $env:SAVVY_RECEIPT_FIXTURE='...\tests\fixtures\rust-receipt.jsonl'
    ///   cargo test --manifest-path rust\Cargo.toml write_fixture -- --ignored --nocapture
    #[test]
    #[ignore]
    fn write_fixture() {
        let path = std::env::var("SAVVY_RECEIPT_FIXTURE").expect("set SAVVY_RECEIPT_FIXTURE");
        let _ = std::fs::remove_file(&path);
        let mut log = ReceiptLog::open(&path).unwrap();
        log.append("session.start", "{\"mode\":\"dry-run\"}").unwrap();
        log.append("action", "{\"b\":1,\"a\":{\"d\":2,\"c\":[3,2]},\"kind\":\"click\",\"verified\":true}").unwrap();
        assert_eq!(verify(&path).unwrap(), 2);
        println!("wrote {path}");
    }

    #[test]
    fn timings_and_workflow() {
        assert!(timing_payload(&[("observe", 1.23456)]).unwrap().contains("1.235"));
        assert!(timing_payload(&[("bogus", 1.0)]).is_err());
        assert_eq!(compile_workflow(&[("click", "", true, true), ("type", "x", true, false)]), (1, 1));
    }
}
