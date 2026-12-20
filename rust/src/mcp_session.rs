//! Approval session state for the MCP core: tickets + hash-bound decisions.
//!
//! Mirrors `src/savvy/mcp_approval.py`, which is the behavioural reference.
//! The clock is a parameter on every method rather than read inside: every
//! deadline here is policy, and tests pass a fixed `now` so nothing depends on
//! wall time. `now_secs()` exists only for the stdio edge.
//!
//! Invariants (each closes a real failure mode):
//!
//! - a decision must name the ticket's action hash; a changed action is
//!   refused and the ticket stays `pending`, so consent cannot be retargeted;
//! - an approved ticket executes exactly once, and a replay returns the
//!   recorded outcome instead of executing again;
//! - a pending ticket past its ttl becomes `expired`, which is a deny;
//! - repeating a decision is idempotent, but a conflicting one cannot
//!   re-label an answered ticket;
//! - an unknown id, hash or verb is refused, never silently accepted.

use std::time::{SystemTime, UNIX_EPOCH};

use crate::approval::action_hash;
use crate::approval_summary::summarize;
use crate::gate::{classify, Action, GateDecision, Risk};

pub const STATUS_PENDING: &str = "pending";
pub const STATUS_APPROVED: &str = "approved";
pub const STATUS_DENIED: &str = "denied";
pub const STATUS_EXPIRED: &str = "expired";
pub const STATUS_EXECUTED: &str = "executed";
pub const STATUS_REFUSED: &str = "refused";
pub const STATUS_UNKNOWN: &str = "unknown";
pub const STATUS_BLOCKED: &str = "blocked";
pub const STATUS_NOT_MUTATING: &str = "not_mutating";

/// Ticket lifetime reported by the act suffix; must match the Python core.
pub const APPROVAL_TTL_S: f64 = 120.0;

/// One approval request: the hash it is bound to and how it ended.
#[derive(Debug, Clone, PartialEq)]
pub struct ApprovalTicket {
    pub approval_id: String,
    pub action_hash: String,
    pub summary: String,
    pub kind: String,
    pub expires_at: f64,
    pub status: String,
    pub reason: String,
    pub decisions: u32,
    pub executions: u32,
}

impl ApprovalTicket {
    pub fn decided(&self) -> bool {
        matches!(
            self.status.as_str(),
            STATUS_APPROVED | STATUS_DENIED | STATUS_EXPIRED
        )
    }
}

/// What a decision or an execution attempt resolved to.
#[derive(Debug, Clone, PartialEq)]
pub struct ApprovalOutcome {
    pub ok: bool,
    pub status: String,
    pub reason: String,
    pub ticket: Option<ApprovalTicket>,
    pub replay: bool,
}

impl ApprovalOutcome {
    fn refused(status: &str, reason: &str) -> Self {
        Self {
            ok: false,
            status: status.into(),
            reason: reason.into(),
            ticket: None,
            replay: false,
        }
    }

    fn from_ticket(ticket: &ApprovalTicket, ok: bool) -> Self {
        Self {
            ok,
            status: ticket.status.clone(),
            reason: ticket.reason.clone(),
            ticket: Some(ticket.clone()),
            replay: false,
        }
    }
}

/// One ordered event; `seq` is the only ordering guarantee.
#[derive(Debug, Clone, PartialEq)]
pub struct Event {
    pub seq: usize,
    pub kind: String,
    pub approval_id: Option<String>,
    pub action_hash: Option<String>,
    pub status: Option<String>,
    pub decision: Option<String>,
    pub reason: Option<String>,
}

/// Session-scoped ticket store. One MCP server process holds one session.
pub struct ApprovalSession {
    ttl_s: f64,
    tickets: Vec<ApprovalTicket>,
    events: Vec<Event>,
}

impl ApprovalSession {
    /// Fail closed: a non-positive ttl would mean "never expires".
    pub fn new(ttl_s: f64) -> Result<Self, String> {
        // Explicit partial_cmp keeps the fail-closed rule for NaN: anything that
        // is not strictly greater than zero (negative, zero, NaN) is rejected.
        if ttl_s.partial_cmp(&0.0) != Some(std::cmp::Ordering::Greater) {
            return Err("approval ttl must be positive".into());
        }
        Ok(Self { ttl_s, tickets: Vec::new(), events: Vec::new() })
    }

    pub fn ttl_s(&self) -> f64 {
        self.ttl_s
    }

    fn find(&self, approval_id: &str) -> Option<usize> {
        self.tickets.iter().position(|t| t.approval_id == approval_id)
    }

    #[allow(clippy::too_many_arguments)]
    fn push_event(
        &mut self,
        kind: &str,
        ticket: Option<&ApprovalTicket>,
        status: Option<&str>,
        decision: Option<&str>,
        reason: Option<&str>,
    ) {
        let seq = self.events.len() + 1;
        self.events.push(Event {
            seq,
            kind: kind.into(),
            approval_id: ticket.map(|t| t.approval_id.clone()),
            action_hash: ticket.map(|t| t.action_hash.clone()),
            status: status.map(str::to_string),
            decision: decision.map(str::to_string),
            reason: reason.map(str::to_string),
        });
    }

    /// Move a pending ticket past its deadline to `expired` (a deny).
    fn expire_if_due(&mut self, index: usize, now: f64) -> bool {
        let due = self.tickets[index].status == STATUS_PENDING && now > self.tickets[index].expires_at;
        if !due {
            return false;
        }
        self.tickets[index].status = STATUS_EXPIRED.into();
        self.tickets[index].reason = "approval timed out".into();
        let ticket = self.tickets[index].clone();
        self.push_event("expire", Some(&ticket), Some(STATUS_EXPIRED), None, Some("approval timed out"));
        true
    }

    /// Deterministic ticket id: a retried action reuses its prompt, and both
    /// cores derive the same id from the same hash.
    fn ticket_id(digest: &str) -> String {
        format!("ap-{}", digest.chars().take(16).collect::<String>())
    }

    /// Open (or return the existing) ticket for a mutating action.
    pub fn request(&mut self, action: &Action, now: f64) -> ApprovalOutcome {
        let (risk, decision, reason) = classify(action);
        if decision == GateDecision::Block {
            self.push_event("refuse_blocked", None, None, None, Some(&reason));
            return ApprovalOutcome::refused(STATUS_BLOCKED, &reason);
        }
        if !mutating(risk, decision) {
            self.push_event("refuse_not_mutating", None, None, None, None);
            return ApprovalOutcome::refused(STATUS_NOT_MUTATING, &reason);
        }
        let digest = action_hash(&action.kind, &action.text, &action.target);
        let approval_id = Self::ticket_id(&digest);
        if let Some(index) = self.find(&approval_id) {
            if self.tickets[index].status != STATUS_EXPIRED {
                self.expire_if_due(index, now);
                let ticket = &self.tickets[index];
                let ok = matches!(ticket.status.as_str(), STATUS_APPROVED | STATUS_EXECUTED);
                return ApprovalOutcome::from_ticket(ticket, ok);
            }
            self.tickets.remove(index);
        }
        let ticket = ApprovalTicket {
            approval_id,
            action_hash: digest,
            summary: summarize(&action.kind, &action.text, &action.target),
            kind: action.kind.clone(),
            expires_at: now + self.ttl_s,
            status: STATUS_PENDING.into(),
            reason: String::new(),
            decisions: 0,
            executions: 0,
        };
        self.tickets.push(ticket.clone());
        self.push_event("request", Some(&ticket), Some(STATUS_PENDING), None, None);
        ApprovalOutcome::from_ticket(&ticket, true)
    }

    /// Deliver a decision bound to `expected_hash`.
    pub fn decide(
        &mut self,
        approval_id: &str,
        expected_hash: &str,
        choice: &str,
        now: f64,
    ) -> Result<ApprovalOutcome, String> {
        if choice != "approve" && choice != "deny" {
            return Err(format!("unknown approval choice {choice:?}"));
        }
        let Some(index) = self.find(approval_id) else {
            self.push_event("refuse_unknown_id", None, None, None, None);
            return Ok(ApprovalOutcome::refused(STATUS_REFUSED, "unknown approval id"));
        };
        if expected_hash != self.tickets[index].action_hash {
            // A changed action must invalidate consent: the ticket stays
            // pending so the human can still answer the real action.
            let ticket = self.tickets[index].clone();
            self.push_event("refuse_hash_mismatch", Some(&ticket), None, None, Some("action changed"));
            return Ok(ApprovalOutcome {
                ok: false,
                status: STATUS_REFUSED.into(),
                reason: "action_hash does not match this approval".into(),
                ticket: Some(ticket),
                replay: false,
            });
        }
        if self.expire_if_due(index, now) {
            return Ok(ApprovalOutcome::from_ticket(&self.tickets[index].clone(), false));
        }
        let status = self.tickets[index].status.clone();
        if status == STATUS_APPROVED || status == STATUS_DENIED {
            let recorded = if choice == "approve" { STATUS_APPROVED } else { STATUS_DENIED };
            let ticket = self.tickets[index].clone();
            if status == recorded {
                self.push_event("decide_replay", Some(&ticket), Some(&status), None, None);
                return Ok(ApprovalOutcome {
                    ok: true,
                    status,
                    reason: ticket.reason.clone(),
                    ticket: Some(ticket),
                    replay: true,
                });
            }
            self.push_event("refuse_conflicting_decision", Some(&ticket), Some(&status), None, None);
            return Ok(ApprovalOutcome {
                ok: false,
                status: STATUS_REFUSED.into(),
                reason: format!("already {status}"),
                ticket: Some(ticket),
                replay: false,
            });
        }
        let ticket = &mut self.tickets[index];
        ticket.status = if choice == "approve" { STATUS_APPROVED } else { STATUS_DENIED }.into();
        ticket.reason = if choice == "approve" { "human approved" } else { "human denied" }.into();
        ticket.decisions += 1;
        let ticket = ticket.clone();
        self.push_event("decide", Some(&ticket), Some(&ticket.status), Some(choice), None);
        Ok(ApprovalOutcome::from_ticket(&ticket, true))
    }

    /// Burn an approved ticket for exactly one execution.
    ///
    /// `action` (when given) must still hash to the ticket's hash, so a
    /// decision cannot be retargeted by editing the action between the
    /// decision and the execution.
    pub fn consume(
        &mut self,
        approval_id: &str,
        expected_hash: &str,
        action: Option<&Action>,
        now: f64,
    ) -> ApprovalOutcome {
        let Some(index) = self.find(approval_id) else {
            self.push_event("refuse_unknown_id", None, None, None, None);
            return ApprovalOutcome::refused(STATUS_REFUSED, "unknown approval id");
        };
        let changed = expected_hash != self.tickets[index].action_hash
            || action.is_some_and(|a| {
                action_hash(&a.kind, &a.text, &a.target) != self.tickets[index].action_hash
            });
        if changed {
            let ticket = self.tickets[index].clone();
            self.push_event("refuse_hash_mismatch", Some(&ticket), None, None, Some("action changed"));
            return ApprovalOutcome {
                ok: false,
                status: STATUS_REFUSED.into(),
                reason: if expected_hash != ticket.action_hash {
                    "action_hash does not match this approval".into()
                } else {
                    "action does not match this approval".into()
                },
                ticket: Some(ticket),
                replay: false,
            };
        }
        if self.expire_if_due(index, now) {
            return ApprovalOutcome::from_ticket(&self.tickets[index].clone(), false);
        }
        if self.tickets[index].status == STATUS_EXECUTED {
            let ticket = self.tickets[index].clone();
            self.push_event("execute_replay", Some(&ticket), None, None, None);
            return ApprovalOutcome {
                ok: true,
                status: STATUS_EXECUTED.into(),
                reason: ticket.reason.clone(),
                ticket: Some(ticket),
                replay: true,
            };
        }
        if self.tickets[index].status != STATUS_APPROVED {
            let ticket = self.tickets[index].clone();
            let reason = if ticket.reason.is_empty() { "no approval".to_string() } else { ticket.reason.clone() };
            self.push_event("refuse_not_approved", Some(&ticket), Some(&ticket.status), None, None);
            return ApprovalOutcome {
                ok: false,
                status: ticket.status.clone(),
                reason,
                ticket: Some(ticket),
                replay: false,
            };
        }
        self.tickets[index].status = STATUS_EXECUTED.into();
        self.tickets[index].executions += 1;
        let ticket = self.tickets[index].clone();
        self.push_event("execute", Some(&ticket), None, None, None);
        ApprovalOutcome::from_ticket(&ticket, true)
    }

    /// Read one ticket, expiring it first when it is due.
    pub fn status(&mut self, approval_id: &str, now: f64) -> ApprovalOutcome {
        let Some(index) = self.find(approval_id) else {
            return ApprovalOutcome::refused(STATUS_UNKNOWN, "unknown approval id");
        };
        if self.tickets[index].status == STATUS_PENDING {
            self.expire_if_due(index, now);
        }
        let ok = self.tickets[index].status != STATUS_EXPIRED
            || self.tickets[index].reason == "approval timed out";
        ApprovalOutcome::from_ticket(&self.tickets[index].clone(), ok)
    }

    pub fn events(&self) -> &[Event] {
        &self.events
    }

    pub fn pending(&self) -> Vec<&ApprovalTicket> {
        self.tickets.iter().filter(|t| t.status == STATUS_PENDING).collect()
    }

    pub fn tickets(&self) -> &[ApprovalTicket] {
        &self.tickets
    }
}

/// True when an action changes state and is not already hard-blocked.
pub fn mutating(risk: Risk, decision: GateDecision) -> bool {
    decision != GateDecision::Block && risk != Risk::Read
}

/// Wall clock for the stdio edge only; the store takes `now` explicitly.
pub fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Stable wire payload for a ticket, byte-identical to Python
/// `json.dumps(payload, sort_keys=True, separators=(",", ":"))`.
///
/// A refused outcome reports the refusal, not the ticket's status: "refused"
/// with a reason is what the host needs to see, while the ticket keeps its real
/// state (usually still `pending`) so the prompt is not burnt.
pub fn ticket_payload_json(outcome: &ApprovalOutcome, ttl_s: f64) -> String {
    let Some(ticket) = &outcome.ticket else {
        return format!(
            "{{\"reason\":{},\"status\":{}}}",
            json_string(&outcome.reason),
            json_string(&outcome.status)
        );
    };
    let (status, reason) = if outcome.ok {
        (ticket.status.as_str(), ticket.reason.as_str())
    } else {
        (outcome.status.as_str(), outcome.reason.as_str())
    };
    format!(
        "{{\"approval_id\":{},\"action_hash\":{},\"decisions\":{},\"executions\":{},\
         \"expires_in_s\":{},\"kind\":{},\"reason\":{},\"replay\":{},\"status\":{},\"summary\":{}}}",
        json_string(&ticket.approval_id),
        json_string(&ticket.action_hash),
        ticket.decisions,
        ticket.executions,
        ttl_s as i64,
        json_string(&ticket.kind),
        json_string(reason),
        outcome.replay,
        json_string(status),
        json_string(&ticket.summary),
    )
}

/// `{"events":[...]}` with each event key-sorted, matching the Python payload.
pub fn events_payload_json(events: &[Event]) -> String {
    let mut body = String::new();
    for (index, event) in events.iter().enumerate() {
        if index > 0 {
            body.push(',');
        }
        body.push('{');
        let mut first = true;
        let mut push = |key: &str, value: String| {
            if !first {
                body.push(',');
            }
            first = false;
            body.push_str(&format!("\"{key}\":{value}"));
        };
        if let Some(id) = &event.approval_id {
            push("approval_id", json_string(id));
        }
        if let Some(hash) = &event.action_hash {
            push("action_hash", json_string(hash));
        }
        if let Some(decision) = &event.decision {
            push("decision", json_string(decision));
        }
        push("kind", json_string(&event.kind));
        if let Some(reason) = &event.reason {
            push("reason", json_string(reason));
        }
        push("seq", event.seq.to_string());
        if let Some(status) = &event.status {
            push("status", json_string(status));
        }
        body.push('}');
    }
    format!("{{\"events\":[{body}]}}")
}

/// Minimal JSON string literal, matching Python `json.dumps` for our content.
pub fn json_string(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}
