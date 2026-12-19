//! Integration tests for the durable session log (public API only).

use savvy::session_log::{latest_state, replay, LogKind, SessionLog};
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

fn tmp() -> PathBuf {
    let n = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
    std::env::temp_dir().join(format!("savvy-session-log-it-{n}.jsonl"))
}

#[test]
fn append_three_and_replay() {
    let path = tmp();
    let mut log = SessionLog::open(&path).unwrap();
    log.append(LogKind::Event, "session.start", "notice_pending").unwrap();
    log.append(LogKind::State, "notice.ack", "consent_pending").unwrap();
    log.append(LogKind::Supersede, "correction", "listening").unwrap();
    assert_eq!(
        replay(&path).unwrap(),
        vec![
            ("session.start".into(), "notice_pending".into()),
            ("notice.ack".into(), "consent_pending".into()),
            ("correction".into(), "listening".into()),
        ]
    );
    let _ = std::fs::remove_file(&path);
}

#[test]
fn tampered_field_is_err() {
    let path = tmp();
    let mut log = SessionLog::open(&path).unwrap();
    log.append(LogKind::Event, "session.start", "notice_pending").unwrap();
    log.append(LogKind::State, "notice.ack", "consent_pending").unwrap();
    let text = std::fs::read_to_string(&path).unwrap();
    std::fs::write(&path, text.replace("\"notice.ack\"", "\"notice.forged\"")).unwrap();
    let err = replay(&path).unwrap_err();
    assert!(err.contains("seq 1"), "{err}");
    let _ = std::fs::remove_file(&path);
}

#[test]
fn resume_continues_seq() {
    let path = tmp();
    {
        let mut log = SessionLog::open(&path).unwrap();
        log.append(LogKind::Event, "one", "s1").unwrap();
    }
    let mut log = SessionLog::open(&path).unwrap();
    log.append(LogKind::Event, "two", "s2").unwrap();
    let text = std::fs::read_to_string(&path).unwrap();
    let lines: Vec<_> = text.lines().collect();
    assert_eq!(lines.len(), 2);
    assert!(lines[1].contains("\"seq\":1"), "{}", lines[1]);
    assert_eq!(replay(&path).unwrap().len(), 2);
    let _ = std::fs::remove_file(&path);
}

#[test]
fn escaping_quotes_newlines_unicode() {
    let path = tmp();
    let mut log = SessionLog::open(&path).unwrap();
    let event = "quote \" backslash \\ newline\n tab\t";
    let state = "unicode → ✓ हिन्दी";
    log.append(LogKind::Event, event, state).unwrap();
    assert_eq!(replay(&path).unwrap(), vec![(event.into(), state.into())]);
    let _ = std::fs::remove_file(&path);
}

#[test]
fn latest_state_tracks_last_record() {
    let path = tmp();
    let mut log = SessionLog::open(&path).unwrap();
    log.append(LogKind::State, "a", "first").unwrap();
    log.append(LogKind::State, "b", "second").unwrap();
    assert_eq!(latest_state(&path).unwrap(), Some("second".to_string()));
    let _ = std::fs::remove_file(&path);
}

#[test]
fn empty_file_replays_empty() {
    let path = tmp();
    std::fs::write(&path, "").unwrap();
    assert_eq!(replay(&path).unwrap(), Vec::new());
    assert_eq!(latest_state(&path).unwrap(), None);
    let _ = std::fs::remove_file(&path);
}
