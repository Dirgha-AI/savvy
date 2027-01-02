//! Approval session behaviour: hash-bound decisions, replay, expiry, refusals.
//!
//! Store-level tests pass a fixed `now`; handler-level tests drive the real
//! `savvy_act` / `savvy_approval` tools through an in-memory session, matching
//! the Python `tests/test_mcp_approval.py` contract.

use savvy::gate::Action;
use savvy::mcp_session::{self, ApprovalSession, APPROVAL_TTL_S};
use savvy::mcp_tools::handle_request_with;

const NOW: f64 = 1_700_000_000.0;

fn session() -> ApprovalSession {
    ApprovalSession::new(APPROVAL_TTL_S).expect("positive ttl")
}

fn action(kind: &str, text: &str, target: &str) -> Action {
    Action { kind: kind.into(), text: text.into(), target: target.into() }
}

fn request(tool: &str, args: &str) -> String {
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{{\"name\":\"{tool}\",\"arguments\":{{{args}}}}}}}"
    )
}

fn reply(session: &mut ApprovalSession, tool: &str, args: &str) -> String {
    handle_request_with(&request(tool, args), session, NOW).expect("one reply line")
}

/// Reply text with the JSON string escapes undone, so tests can compare the
/// payload the way a client sees it.
fn text_of(line: &str) -> String {
    let marker = "{\"type\":\"text\",\"text\":";
    let start = line.find(marker).expect("content text") + marker.len();
    let rest = &line[start..];
    let end = rest.rfind("\"}]}}").expect("reply tail");
    // `rest` opens with the string's own quote; the value runs to the last one.
    unescape(&rest[1..end])
}

fn unescape(raw: &str) -> String {
    let mut out = String::new();
    let mut chars = raw.chars();
    while let Some(ch) = chars.next() {
        if ch != '\\' {
            out.push(ch);
            continue;
        }
        match chars.next() {
            Some('"') => out.push('"'),
            Some('\\') => out.push('\\'),
            Some('n') => out.push('\n'),
            Some('t') => out.push('\t'),
            Some(other) => out.push(other),
            None => out.push('\\'),
        }
    }
    out
}

fn error_of(line: &str) -> String {
    let marker = "\"message\":\"";
    let start = line.find(marker).expect("error reply") + marker.len();
    let rest = &line[start..];
    let end = rest.find("\"}}").expect("error tail");
    unescape(&rest[..end])
}

fn ticket_id(reply: &str) -> String {
    let marker = "approval required: id=";
    let rest = &reply[reply.find(marker).expect("ticket id") + marker.len()..];
    rest.split(' ').next().expect("id token").to_string()
}

fn ticket_hash(reply: &str) -> String {
    let marker = "action_hash=";
    let rest = &reply[reply.find(marker).expect("action hash") + marker.len()..];
    rest.split(' ').next().expect("hash token").trim_end_matches(';').to_string()
}

fn decide_args(id: &str, hash: &str, choice: &str) -> String {
    format!(
        "\"verb\":\"decide\",\"approval_id\":\"{id}\",\"action_hash\":\"{hash}\",\"decision\":\"{choice}\""
    )
}

// -- request ---------------------------------------------------------------

#[test]
fn write_requires_approval() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Save\",\"target\":\"Save\"}");
    assert!(raw.contains("risk=Write"), "{raw}");
    assert!(raw.contains("; approval required: id=ap-"), "{raw}");
    assert!(raw.contains("not executed pending a decision bound to this hash"), "{raw}");
    let id = ticket_id(&raw);
    let hash = ticket_hash(&raw);
    assert!(id.starts_with("ap-"), "{raw}");
    assert_eq!(hash.len(), 64, "{raw}");
    assert!(hash.chars().all(|c| c.is_ascii_hexdigit()), "{raw}");
    assert_eq!(session.pending().len(), 1);
}

#[test]
fn read_action_needs_no_approval() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"observe\"}");
    assert!(raw.contains("risk=Read"), "{raw}");
    assert!(!raw.contains("approval required"), "{raw}");
    assert!(session.pending().is_empty());
}

#[test]
fn blocked_action_never_gets_a_ticket() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"script\",\"text\":\"sudo rm -rf /\"}");
    assert!(raw.contains("decision=Block"), "{raw}");
    assert!(!raw.contains("approval required"), "{raw}");
    assert!(session.events().is_empty());
}

#[test]
fn flag_grants_nothing() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\"},\"approved\":true");
    assert!(raw.contains("approval required"), "{raw}");
    assert!(raw.contains("caller-supplied approved flag grants nothing"), "{raw}");
    assert!(!raw.contains("executed once"), "{raw}");
}

#[test]
fn non_object_action_is_invalid_params() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":null");
    assert!(raw.contains("\"code\":-32602"), "{raw}");
    assert!(raw.contains("action must be an object"), "{raw}");
    assert!(!raw.contains("approval required"), "{raw}");
}

#[test]
fn repeat_request_reuses_the_ticket() {
    let mut session = session();
    let first = session.request(&action("click", "Save", ""), NOW);
    let second = session.request(&action("click", "Save", ""), NOW);
    assert_eq!(first.ticket.unwrap().approval_id, second.ticket.unwrap().approval_id);
    assert_eq!(session.events().len(), 1);
}

// -- decisions -------------------------------------------------------------

#[test]
fn approved_executes_once_then_replay_is_idempotent() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Save\"}");
    let id = ticket_id(&raw);
    let hash = ticket_hash(&raw);

    let decided = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve")));
    assert!(decided.contains("\"status\":\"approved\""), "{decided}");
    assert!(decided.contains("\"replay\":false"), "{decided}");

    let act = format!("\"action\":{{\"kind\":\"click\",\"text\":\"Save\"}},\"approval_id\":\"{id}\",\"action_hash\":\"{hash}\"");
    let first = reply(&mut session, "savvy_act", &act);
    assert!(first.contains("; approval accepted:"), "{first}");
    assert!(first.contains("dry-run executed once"), "{first}");
    assert!(first.contains("no live actuation in this core"), "{first}");

    let again = reply(&mut session, "savvy_act", &act);
    assert!(again.contains("; approval replay:"), "{again}");
    assert!(again.contains("already executed once; not executed again"), "{again}");
    assert_eq!(session.tickets()[0].executions, 1);
}

#[test]
fn denied_never_executes() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Delete\"}");
    let id = ticket_id(&raw);
    let hash = ticket_hash(&raw);
    let denied = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "deny")));
    assert!(denied.contains("\"status\":\"denied\""), "{denied}");

    let act = format!("\"action\":{{\"kind\":\"click\",\"text\":\"Delete\"}},\"approval_id\":\"{id}\",\"action_hash\":\"{hash}\"");
    let refused = reply(&mut session, "savvy_act", &act);
    assert!(refused.contains("; approval refused:"), "{refused}");
    assert!(refused.contains("reason=human denied"), "{refused}");
    assert!(refused.contains("not executed"), "{refused}");
    assert_eq!(session.tickets()[0].executions, 0);
}

#[test]
fn repeated_decision_is_a_replay_with_one_recorded_answer() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Buy\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));
    let first = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve")));
    let second = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve")));
    assert!(first.contains("\"replay\":false"), "{first}");
    assert!(second.contains("\"replay\":true"), "{second}");
    assert!(second.contains("\"status\":\"approved\""), "{second}");
    assert!(second.contains("\"decisions\":1"), "{second}");
}

#[test]
fn conflicting_decision_is_refused() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Buy\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));
    reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve"));
    let flipped = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "deny")));
    assert!(flipped.contains("\"status\":\"refused\""), "{flipped}");
    assert!(flipped.contains("already approved"), "{flipped}");
}

#[test]
fn mismatched_hash_is_refused_and_ticket_stays_pending() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Save\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));
    let wrong = "0".repeat(64);
    let refused = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &wrong, "approve")));
    assert!(refused.contains("\"status\":\"refused\""), "{refused}");
    assert!(refused.contains("action_hash does not match this approval"), "{refused}");
    assert_eq!(session.tickets()[0].status, mcp_session::STATUS_PENDING);

    let ok = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve")));
    assert!(ok.contains("\"status\":\"approved\""), "{ok}");
}

#[test]
fn changed_action_invalidates_the_decision() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Save\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));
    reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve"));
    let act = format!("\"action\":{{\"kind\":\"click\",\"text\":\"Delete\"}},\"approval_id\":\"{id}\",\"action_hash\":\"{hash}\"");
    let refused = reply(&mut session, "savvy_act", &act);
    assert!(refused.contains("action does not match this approval"), "{refused}");
    assert_eq!(session.tickets()[0].executions, 0);
}

#[test]
fn unknown_approval_id_is_refused() {
    let mut session = session();
    let act = format!("\"action\":{{\"kind\":\"click\"}},\"approval_id\":\"ap-nope\",\"action_hash\":\"{}\"", "1".repeat(64));
    let refused = reply(&mut session, "savvy_act", &act);
    assert!(refused.contains("; approval refused:"), "{refused}");
    assert!(refused.contains("unknown approval id"), "{refused}");
}

#[test]
fn unknown_choice_is_refused_loudly() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));
    let error = session.decide(&id, &hash, "maybe", NOW).unwrap_err();
    assert!(error.contains("unknown approval choice"), "{error}");
}

#[test]
fn ttl_must_be_positive() {
    assert!(ApprovalSession::new(0.0).is_err());
    assert!(ApprovalSession::new(-1.0).is_err());
}

// -- expiry ----------------------------------------------------------------

#[test]
fn pending_ticket_expires_into_a_deny() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Save\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));

    // Past the ttl: the human never answered.
    let late = session.decide(&id, &hash, "approve", NOW + APPROVAL_TTL_S + 1.0).unwrap();
    assert!(!late.ok);
    assert_eq!(late.status, mcp_session::STATUS_EXPIRED);
    assert!(late.reason.contains("timed out"), "{:?}", late.reason);

    let executed = session.consume(&id, &hash, None, NOW + APPROVAL_TTL_S + 2.0);
    assert!(!executed.ok);
    assert_eq!(session.tickets()[0].executions, 0);
}

#[test]
fn expired_ticket_is_reissued_on_a_new_request() {
    let mut session = session();
    let first = session.request(&action("click", "Save", ""), NOW);
    let expired = session.status(&first.ticket.unwrap().approval_id, NOW + APPROVAL_TTL_S + 1.0);
    assert_eq!(expired.status, mcp_session::STATUS_EXPIRED);

    let again = session.request(&action("click", "Save", ""), NOW + APPROVAL_TTL_S + 2.0);
    assert_eq!(again.status, mcp_session::STATUS_PENDING);
    assert_eq!(session.pending().len(), 1);
}

// -- events ----------------------------------------------------------------

#[test]
fn events_are_ordered() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Save\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));
    reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve"));
    let act = format!("\"action\":{{\"kind\":\"click\",\"text\":\"Save\"}},\"approval_id\":\"{id}\",\"action_hash\":\"{hash}\"");
    reply(&mut session, "savvy_act", &act);

    let kinds: Vec<&str> = session.events().iter().map(|e| e.kind.as_str()).collect();
    assert_eq!(kinds, ["request", "decide", "execute"]);
    let seqs: Vec<usize> = session.events().iter().map(|e| e.seq).collect();
    assert_eq!(seqs, [1, 2, 3]);
    for event in session.events() {
        assert_eq!(event.approval_id.as_deref(), Some(id.as_str()));
        assert_eq!(event.action_hash.as_deref(), Some(hash.as_str()));
    }

    let payload = text_of(&reply(&mut session, "savvy_approval", "\"verb\":\"events\""));
    assert!(payload.starts_with("{\"events\":[{\"approval_id\":"), "{payload}");
    assert!(payload.contains("\"kind\":\"request\""), "{payload}");
    assert!(payload.contains("\"decision\":\"approve\""), "{payload}");
    assert!(payload.contains("\"seq\":3"), "{payload}");
}

#[test]
fn refusals_are_events_too() {
    let mut session = session();
    reply(&mut session, "savvy_approval", &decide_args("ap-missing", &"2".repeat(64), "approve"));
    let kinds: Vec<&str> = session.events().iter().map(|e| e.kind.as_str()).collect();
    assert_eq!(kinds, ["refuse_unknown_id"]);
}

// -- parameters ------------------------------------------------------------

#[test]
fn unknown_verb_and_missing_fields_are_invalid_params() {
    let mut session = session();
    let unknown = reply(&mut session, "savvy_approval", "\"verb\":\"levitate\"");
    assert!(unknown.contains("\"code\":-32602"), "{unknown}");
    assert_eq!(error_of(&unknown), "unknown approval verb levitate");

    for (args, message) in [
        ("", "verb required"),
        ("\"verb\":\"request\"", "action required"),
        ("\"verb\":\"decide\",\"action_hash\":\"x\"", "approval_id required"),
        ("\"verb\":\"decide\",\"approval_id\":\"ap-1\"", "action_hash required"),
        (
            "\"verb\":\"decide\",\"approval_id\":\"ap-1\",\"action_hash\":\"x\",\"decision\":\"maybe\"",
            "decision must be approve or deny",
        ),
        ("\"verb\":\"status\"", "approval_id required"),
    ] {
        let line = reply(&mut session, "savvy_approval", args);
        assert_eq!(error_of(&line), message, "{line}");
    }
}

#[test]
fn act_still_requires_an_action() {
    let mut session = session();
    let line = reply(&mut session, "savvy_act", "");
    assert_eq!(error_of(&line), "action required");
}

// -- wire format -----------------------------------------------------------

#[test]
fn decide_payload_matches_the_python_wire_format() {
    let mut session = session();
    let raw = reply(&mut session, "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"Save\",\"target\":\"Save\"}");
    let (id, hash) = (ticket_id(&raw), ticket_hash(&raw));
    let payload = text_of(&reply(&mut session, "savvy_approval", &decide_args(&id, &hash, "approve")));
    let expected = format!(
        "{{\"approval_id\":\"{id}\",\"action_hash\":\"{hash}\",\"decisions\":1,\"executions\":0,\
         \"expires_in_s\":120,\"kind\":\"click\",\"reason\":\"human approved\",\"replay\":false,\
         \"status\":\"approved\",\"summary\":\"click on Save text=\\\"Save\\\"\"}}"
    );
    assert_eq!(payload, expected);
}

#[test]
fn unknown_ticket_status_payload_has_no_ticket_fields() {
    let mut session = session();
    let payload = text_of(&reply(&mut session, "savvy_approval", "\"verb\":\"status\",\"approval_id\":\"ap-none\""));
    assert_eq!(payload, "{\"reason\":\"unknown approval id\",\"status\":\"unknown\"}");
}

// -- summaries -------------------------------------------------------------

#[test]
fn summaries_omit_typed_text_and_redact_secrets() {
    use savvy::approval_summary::summarize;

    assert_eq!(summarize("type", "hunter2", "password field"), "type on password field (text omitted)");
    assert_eq!(summarize("key", "Enter", ""), "key on the current screen (text omitted)");
    let redacted = summarize("api", "Bearer abcdefghijklmnopqrstuvwxyz", "gateway");
    assert!(redacted.contains("[redacted]"), "{redacted}");
    assert!(!redacted.contains("abcdefghijklmnop"), "{redacted}");
    assert!(summarize("api", "sk-live-abcdefghijkl", "gateway").contains("[redacted]"));

    let flat = summarize("script", "line one\nline two", "terminal");
    assert!(!flat.contains('\n'), "{flat}");
    let long = summarize("script", &"x".repeat(500), "terminal");
    assert!(long.contains(&format!("{}...", "x".repeat(80))), "{long}");
    assert!(!long.contains(&"x".repeat(81)), "{long}");
    assert_eq!(summarize("click", "not a secret", "Save"), "click on Save text=\"not a secret\"");
}
