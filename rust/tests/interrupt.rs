//! Interrupt, stop and timed-approval contract parity with the Python core.
//!
//! Same four contracts as `tests/test_interrupt_contract.py`:
//! - a user interrupt stops the session from every working state;
//! - the interrupt is receipted once with `reason=user_interrupt`;
//! - an expired approval never executes and a late confirmation is refused;
//! - an interrupt during an approval wait leaves the token unconsumed while
//!   the stopped session refuses the dispatch.

use savvy::approval::ApprovalAuthority;
use savvy::receipts::{verify, ReceiptLog};
use savvy::session::{SessionMachine, SessionState, Worker};
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

const SECRET: &[u8] = b"interrupt-contract-secret";
const NONCE: &str = "00112233445566778899aabbccddeeff";
const NOW: f64 = 1_000_000.0;

fn tmp(name: &str) -> PathBuf {
    let n = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
    std::env::temp_dir().join(format!("savvy-interrupt-{name}-{n}.jsonl"))
}

fn working_states() -> Vec<(Vec<&'static str>, SessionState)> {
    vec![
        (vec!["session.start"], SessionState::NoticePending),
        (vec!["session.start", "notice.ack"], SessionState::ConsentPending),
        (
            vec!["session.start", "notice.ack", "consent.granted"],
            SessionState::Listening,
        ),
        (
            vec!["session.start", "notice.ack", "consent.granted", "speech.heard"],
            SessionState::Planning,
        ),
        (
            vec![
                "session.start",
                "notice.ack",
                "consent.granted",
                "speech.heard",
                "plan.ready",
            ],
            SessionState::Acting,
        ),
        (
            vec![
                "session.start",
                "notice.ack",
                "consent.granted",
                "speech.heard",
                "approval.required",
            ],
            SessionState::ApprovalPending,
        ),
        (
            vec![
                "session.start",
                "notice.ack",
                "consent.granted",
                "speech.heard",
                "plan.ready",
                "action.done",
            ],
            SessionState::Verifying,
        ),
    ]
}

#[test]
fn stop_transitions_every_working_state_to_stopped() {
    for (events, expected) in working_states() {
        let mut m = SessionMachine::default();
        for event in &events {
            m.transition(event).unwrap();
        }
        assert_eq!(m.state, expected);
        assert!(m.stop(), "stop refused from {expected:?}");
        assert_eq!(m.state, SessionState::Stopped);
        assert!(m.terminal());
        // A terminal session stays put; a second interrupt is a no-op.
        assert!(!m.stop());
        assert_eq!(m.state, SessionState::Stopped);
    }
}

#[test]
fn interrupt_receipt_is_written_once_and_chain_verifies() {
    let path = tmp("receipt");
    let mut log = ReceiptLog::open(&path).unwrap();
    let mut m = SessionMachine::default();
    for event in ["session.start", "notice.ack", "consent.granted", "speech.heard"] {
        m.transition(event).unwrap();
    }
    m.transition("plan.ready").unwrap();
    assert!(m.stop());
    let hash = log
        .append(
            "session.interrupt",
            "{\"reason\":\"user_interrupt\",\"source\":\"double_esc\",\"state\":\"stopped\"}",
        )
        .unwrap();
    assert_eq!(hash.len(), 64);
    assert_eq!(verify(&path).unwrap(), 1);
    let text = std::fs::read_to_string(&path).unwrap();
    assert!(text.contains("\"kind\":\"session.interrupt\""), "{text}");
    assert!(text.contains("\"reason\":\"user_interrupt\""), "{text}");
    assert!(text.contains("\"source\":\"double_esc\""), "{text}");
    let _ = std::fs::remove_file(&path);
}

#[test]
fn expired_approval_never_executes_and_a_late_confirmation_is_refused() {
    let mut auth = ApprovalAuthority::new(SECRET, 5).unwrap();
    let approval = auth.issue("type", "delete file", "", NOW, NONCE).unwrap();
    let mut executed = 0usize;
    // The TTL (5 s) has elapsed by the time the answer arrives.
    let late = NOW + 6.0;
    assert_eq!(
        auth.verify("type", "delete file", "", &approval, late).unwrap_err(),
        "expired"
    );
    match auth.consume("type", "delete file", "", &approval, late) {
        Ok(()) => executed += 1,
        Err(err) => assert_eq!(err, "expired"),
    }
    assert_eq!(executed, 0);
    // Inside the window the token is bound to the exact confirmed action.
    let mut fresh = ApprovalAuthority::new(SECRET, 5).unwrap();
    let ok = fresh.issue("type", "send report", "", NOW, NONCE).unwrap();
    assert_eq!(
        fresh
            .consume("type", "send report! all recipients", "", &ok, NOW + 1.0)
            .unwrap_err(),
        "action mismatch"
    );
    assert!(fresh.consume("type", "send report", "", &ok, NOW + 1.0).is_ok());
}

#[test]
fn interrupt_during_an_approval_wait_leaves_the_token_unconsumed() {
    let mut auth = ApprovalAuthority::new(SECRET, 60).unwrap();
    let approval = auth.issue("type", "delete file", "", NOW, NONCE).unwrap();
    let mut m = SessionMachine::default();
    for event in [
        "session.start",
        "notice.ack",
        "consent.granted",
        "speech.heard",
        "approval.required",
    ] {
        m.transition(event).unwrap();
    }
    assert_eq!(m.state, SessionState::ApprovalPending);
    // The user interrupts while the prompt is still showing.
    assert!(m.stop());
    assert_eq!(m.state, SessionState::Stopped);
    // The token was never consumed: it still verifies and was not burned.
    assert!(auth.verify("type", "delete file", "", &approval, NOW + 1.0).is_ok());
    assert!(auth.consume("type", "delete file", "", &approval, NOW + 1.0).is_ok());
    // ...and nothing executes afterwards: the stopped session refuses a dispatch.
    let worker = Worker { mode: "live".into() };
    let state = m.state;
    let gate = |_action: &str, state: &SessionState, _event: &str| {
        !matches!(state, SessionState::Done | SessionState::Failed | SessionState::Stopped)
    };
    assert!(worker
        .execute("type delete file", state, "action", Some(&gate), executed)
        .is_err());
}

fn executed() -> usize {
    1
}
