//! MCP `tools/call` dispatch for the stdio server (dry-run core).
//! Zero dependencies: request lines are parsed with a tiny strict JSON parser
//! (strings, numbers, booleans, null, arrays, objects with a depth cap) so
//! methods, ids and tool arguments are read from the real JSON structure, not
//! from substring matches. Every reply is a single JSON-RPC line. No tool
//! executes an action here.

use std::cell::RefCell;

use crate::decider::RulesDecider;
use crate::mcp_session::{self, now_secs, ApprovalSession, APPROVAL_TTL_S};
use crate::gate::{classify, Action};

const MAX_JSON_DEPTH: usize = 64;

/// Minimal JSON value used by the MCP request parser. Object members keep
/// source order; duplicate keys resolve last-wins, matching common parsers.
#[derive(Debug, Clone, PartialEq)]
enum Json {
    Null,
    Bool(bool),
    Number(String),
    String(String),
    Array(Vec<Json>),
    Object(Vec<(String, Json)>),
}

impl Json {
    fn parse(input: &str) -> Result<Json, String> {
        let mut parser = JsonParser { s: input, b: input.as_bytes(), i: 0 };
        parser.skip_ws();
        let value = parser.value(0)?;
        parser.skip_ws();
        if parser.i != parser.b.len() {
            return Err("trailing characters after JSON value".into());
        }
        Ok(value)
    }
}

struct JsonParser<'a> {
    s: &'a str,
    b: &'a [u8],
    i: usize,
}

impl<'a> JsonParser<'a> {
    fn skip_ws(&mut self) {
        while let Some(&c) = self.b.get(self.i) {
            if matches!(c, b' ' | b'\t' | b'\n' | b'\r') {
                self.i += 1;
            } else {
                break;
            }
        }
    }

    fn value(&mut self, depth: usize) -> Result<Json, String> {
        if depth > MAX_JSON_DEPTH {
            return Err("nesting too deep".into());
        }
        self.skip_ws();
        match self.b.get(self.i).copied() {
            Some(b'{') => self.object(depth),
            Some(b'[') => self.array(depth),
            Some(b'"') => Ok(Json::String(self.string()?)),
            Some(b't') => {
                self.literal("true")?;
                Ok(Json::Bool(true))
            }
            Some(b'f') => {
                self.literal("false")?;
                Ok(Json::Bool(false))
            }
            Some(b'n') => {
                self.literal("null")?;
                Ok(Json::Null)
            }
            Some(b'-') | Some(b'0'..=b'9') => Ok(Json::Number(self.number()?)),
            Some(_) => Err("unexpected character".into()),
            None => Err("unexpected end of input".into()),
        }
    }

    fn object(&mut self, depth: usize) -> Result<Json, String> {
        self.i += 1; // '{'
        let mut members = Vec::new();
        self.skip_ws();
        if self.b.get(self.i) == Some(&b'}') {
            self.i += 1;
            return Ok(Json::Object(members));
        }
        loop {
            self.skip_ws();
            if self.b.get(self.i) != Some(&b'"') {
                return Err("expected object key string".into());
            }
            let key = self.string()?;
            self.skip_ws();
            if self.b.get(self.i) != Some(&b':') {
                return Err("expected ':' after object key".into());
            }
            self.i += 1;
            let value = self.value(depth + 1)?;
            members.push((key, value));
            self.skip_ws();
            match self.b.get(self.i).copied() {
                Some(b',') => self.i += 1,
                Some(b'}') => {
                    self.i += 1;
                    break;
                }
                _ => return Err("expected ',' or '}' in object".into()),
            }
        }
        Ok(Json::Object(members))
    }

    fn array(&mut self, depth: usize) -> Result<Json, String> {
        self.i += 1; // '['
        let mut items = Vec::new();
        self.skip_ws();
        if self.b.get(self.i) == Some(&b']') {
            self.i += 1;
            return Ok(Json::Array(items));
        }
        loop {
            items.push(self.value(depth + 1)?);
            self.skip_ws();
            match self.b.get(self.i).copied() {
                Some(b',') => self.i += 1,
                Some(b']') => {
                    self.i += 1;
                    break;
                }
                _ => return Err("expected ',' or ']' in array".into()),
            }
        }
        Ok(Json::Array(items))
    }

    fn literal(&mut self, word: &str) -> Result<(), String> {
        if self.b.get(self.i..).is_some_and(|rest| rest.starts_with(word.as_bytes())) {
            self.i += word.len();
            Ok(())
        } else {
            Err("invalid literal".into())
        }
    }

    fn number(&mut self) -> Result<String, String> {
        let start = self.i;
        if self.b.get(self.i) == Some(&b'-') {
            self.i += 1;
        }
        match self.b.get(self.i).copied() {
            Some(b'0') => self.i += 1,
            Some(c) if c.is_ascii_digit() => {
                while matches!(self.b.get(self.i), Some(c) if c.is_ascii_digit()) {
                    self.i += 1;
                }
            }
            _ => return Err("invalid number".into()),
        }
        if self.b.get(self.i) == Some(&b'.') {
            self.i += 1;
            if !matches!(self.b.get(self.i), Some(c) if c.is_ascii_digit()) {
                return Err("invalid fraction".into());
            }
            while matches!(self.b.get(self.i), Some(c) if c.is_ascii_digit()) {
                self.i += 1;
            }
        }
        if matches!(self.b.get(self.i), Some(b'e') | Some(b'E')) {
            self.i += 1;
            if matches!(self.b.get(self.i), Some(b'+') | Some(b'-')) {
                self.i += 1;
            }
            if !matches!(self.b.get(self.i), Some(c) if c.is_ascii_digit()) {
                return Err("invalid exponent".into());
            }
            while matches!(self.b.get(self.i), Some(c) if c.is_ascii_digit()) {
                self.i += 1;
            }
        }
        Ok(self.s[start..self.i].to_string())
    }

    fn string(&mut self) -> Result<String, String> {
        if self.b.get(self.i) != Some(&b'"') {
            return Err("expected string".into());
        }
        self.i += 1;
        let mut out = String::new();
        loop {
            let Some(&c) = self.b.get(self.i) else {
                return Err("unterminated string".into());
            };
            match c {
                b'"' => {
                    self.i += 1;
                    return Ok(out);
                }
                b'\\' => {
                    self.i += 1;
                    let Some(&e) = self.b.get(self.i) else {
                        return Err("unterminated escape".into());
                    };
                    self.i += 1;
                    match e {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{8}'),
                        b'f' => out.push('\u{c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let hi = self.hex4()?;
                            let code = if (0xD800..=0xDBFF).contains(&hi) {
                                if self.b.get(self.i) != Some(&b'\\')
                                    || self.b.get(self.i + 1) != Some(&b'u')
                                {
                                    return Err("lone high surrogate".into());
                                }
                                self.i += 2;
                                let lo = self.hex4()?;
                                if !(0xDC00..=0xDFFF).contains(&lo) {
                                    return Err("invalid low surrogate".into());
                                }
                                0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
                            } else if (0xDC00..=0xDFFF).contains(&hi) {
                                return Err("lone low surrogate".into());
                            } else {
                                hi
                            };
                            let Some(ch) = char::from_u32(code) else {
                                return Err("invalid unicode escape".into());
                            };
                            out.push(ch);
                        }
                        _ => return Err("bad escape".into()),
                    }
                }
                0x00..=0x1f => return Err("unescaped control character in string".into()),
                _ if c < 0x80 => {
                    out.push(c as char);
                    self.i += 1;
                }
                _ => {
                    let Some(ch) = self.s[self.i..].chars().next() else {
                        return Err("invalid UTF-8".into());
                    };
                    out.push(ch);
                    self.i += ch.len_utf8();
                }
            }
        }
    }

    fn hex4(&mut self) -> Result<u32, String> {
        let Some(slice) = self.b.get(self.i..self.i + 4) else {
            return Err("short unicode escape".into());
        };
        let mut value = 0u32;
        for &b in slice {
            let digit = match b {
                b'0'..=b'9' => (b - b'0') as u32,
                b'a'..=b'f' => (b - b'a' + 10) as u32,
                b'A'..=b'F' => (b - b'A' + 10) as u32,
                _ => return Err("bad unicode escape".into()),
            };
            value = (value << 4) | digit;
        }
        self.i += 4;
        Ok(value)
    }
}

fn member<'a>(obj: &'a [(String, Json)], key: &str) -> Option<&'a Json> {
    obj.iter().rev().find(|(k, _)| k == key).map(|(_, v)| v)
}

fn str_member<'a>(obj: &'a [(String, Json)], key: &str) -> Option<&'a str> {
    match member(obj, key) {
        Some(Json::String(value)) => Some(value.as_str()),
        _ => None,
    }
}

fn bool_member(obj: &[(String, Json)], key: &str) -> Option<bool> {
    match member(obj, key) {
        Some(Json::Bool(value)) => Some(*value),
        _ => None,
    }
}

/// Echo only a valid JSON-RPC id token (string with proper escaping, number,
/// or null); anything else (bool, array, object) degrades to `null`.
fn encode_id(value: &Json) -> String {
    match value {
        Json::String(s) => format!("\"{}\"", escape(s)),
        Json::Number(raw) => raw.clone(),
        Json::Null | Json::Bool(_) | Json::Array(_) | Json::Object(_) => "null".to_string(),
    }
}

thread_local! {
    /// One stdio server serves one session (the Python `default_session`).
    /// Tests call `handle_request_with` with their own session and clock, so
    /// nothing depends on this default.
    static DEFAULT_SESSION: RefCell<Option<ApprovalSession>> = const { RefCell::new(None) };
}

fn with_session<T>(f: impl FnOnce(&mut ApprovalSession, f64) -> T) -> T {
    DEFAULT_SESSION.with(|cell| {
        let mut slot = cell.borrow_mut();
        let session = slot.get_or_insert_with(|| {
            ApprovalSession::new(APPROVAL_TTL_S).expect("the default approval ttl is positive")
        });
        f(session, now_secs())
    })
}

/// Handle one request line against the per-thread default session.
pub fn handle_request(line: &str) -> Option<String> {
    with_session(|session, now| handle_request_with(line, session, now))
}

/// Handle one newline-delimited JSON-RPC request line and return the response
/// line (no trailing newline). Empty/whitespace-only lines return `None`.
/// Invalid JSON gets -32700, non-object/invalid requests -32600, unknown
/// methods -32601, and tool parameter problems -32602.
///
/// Takes the approval session and clock explicitly so tests and embedders
/// never share hidden state; `handle_request` is the stdio edge.
pub fn handle_request_with(
    line: &str,
    session: &mut ApprovalSession,
    now: f64,
) -> Option<String> {
    if line.trim().is_empty() {
        return None;
    }
    let request = match Json::parse(line) {
        Ok(Json::Object(obj)) => obj,
        Ok(_) => {
            return Some(rpc_error("null", -32600, "Invalid Request: expected a JSON object"))
        }
        Err(e) => return Some(rpc_error("null", -32700, &format!("Parse error: {e}"))),
    };
    let id = member(&request, "id").map(encode_id).unwrap_or_else(|| "null".to_string());
    match member(&request, "jsonrpc") {
        Some(Json::String(v)) if v == "2.0" => {}
        Some(_) => {
            return Some(rpc_error(&id, -32600, "Invalid Request: jsonrpc must be \"2.0\""))
        }
        None => return Some(rpc_error(&id, -32600, "Invalid Request: missing jsonrpc")),
    }
    let method = match member(&request, "method") {
        Some(Json::String(m)) => m.as_str(),
        Some(_) => {
            return Some(rpc_error(&id, -32600, "Invalid Request: method must be a string"))
        }
        None => return Some(rpc_error(&id, -32600, "Invalid Request: missing method")),
    };
    if method.starts_with("notifications/") {
        return None;
    }
    Some(match method {
        "initialize" => initialize_response(&id),
        "tools/list" => tools_list_response(&id),
        "tools/call" => dispatch_call(&request, &id, session, now),
        _ => rpc_error(&id, -32601, "Method not found"),
    })
}

/// Dispatch one `tools/call` request line and return the full JSON-RPC
/// response line (no trailing newline). `id` is the raw JSON token from the
/// request, echoed verbatim by callers that already validated it.
pub fn dispatch(line: &str, id: &str) -> String {
    with_session(|session, now| dispatch_with(line, id, session, now))
}

/// Dispatch one `tools/call` line against an explicit session and clock.
pub fn dispatch_with(line: &str, id: &str, session: &mut ApprovalSession, now: f64) -> String {
    match Json::parse(line) {
        Ok(Json::Object(request)) => match member(&request, "method") {
            Some(Json::String(m)) if m == "tools/call" => dispatch_call(&request, id, session, now),
            _ => rpc_error(id, -32601, "Method not found"),
        },
        Ok(_) => rpc_error(id, -32600, "Invalid Request: expected a JSON object"),
        Err(e) => rpc_error(id, -32700, &format!("Parse error: {e}")),
    }
}

fn dispatch_call(
    request: &[(String, Json)],
    id: &str,
    session: &mut ApprovalSession,
    now: f64,
) -> String {
    let params = match member(request, "params") {
        Some(Json::Object(params)) => params.as_slice(),
        _ => return err(id, "params must be an object"),
    };
    let name = match member(params, "name") {
        Some(Json::String(name)) => name.as_str(),
        _ => return err(id, "tool name required"),
    };
    let args: &[(String, Json)] = match member(params, "arguments") {
        Some(Json::Object(args)) => args.as_slice(),
        Some(Json::Null) | None => &[],
        Some(_) => return err(id, "arguments must be an object"),
    };
    match name {
        "savvy_observe" => {
            let scope = str_member(args, "scope").unwrap_or("screen");
            ok(id, &format!("dry-run observe: scope={scope}; no capture in core"))
        }
        "savvy_plan" => match str_member(args, "intent") {
            Some(intent) => ok(id, &format!("dry-run plan for: {intent}")),
            None => err(id, "intent required"),
        },
        "savvy_act" => match act_reply(args, session, now) {
            Ok(reply) => ok(id, &reply),
            Err(message) => err(id, &message),
        },
        "savvy_decide" => match str_member(args, "question") {
            Some(question) => {
                let decider = RulesDecider::default();
                let speech = decider.speech_for_me(question, false);
                let risky = decider.is_risky(&Action::new("script", question));
                ok(
                    id,
                    &format!(
                        "dry-run decide: {question}; speech_for_me={} is_risky={}",
                        speech.value, risky.value
                    ),
                )
            }
            None => err(id, "question required"),
        },
        "savvy_stop" => ok(id, "dry-run stop: no active task"),
        "savvy_replay" => match str_member(args, "workflow_id") {
            Some(workflow) => ok(id, &format!("dry-run replay: {workflow} (0 steps executed)")),
            None => err(id, "workflow_id required"),
        },
        "savvy_approval" => match approval_reply(args, session, now) {
            Ok(payload) => ok(id, &payload),
            Err(message) => err(id, &message),
        },
        "savvy_screenshot" => {
            let scope = str_member(args, "scope").unwrap_or("screen");
            ok(id, &format!("dry-run screenshot: scope={scope}; no capture in core"))
        }
        "savvy_read_screen" => {
            let scope = str_member(args, "scope").unwrap_or("screen");
            ok(id, &format!("dry-run read_screen: scope={scope}; no capture in core"))
        }
        "savvy_click" => match str_member(args, "target") {
            Some(target) if !target.trim().is_empty() => {
                let action = Action {
                    kind: "click".to_string(),
                    text: str_member(args, "text").unwrap_or("").to_string(),
                    target: target.to_string(),
                };
                ok(id, &action_reply("click", &action, args, session, now))
            }
            _ => err(id, "target required"),
        },
        "savvy_type" => match str_member(args, "text") {
            Some(text) => {
                let action = Action {
                    kind: "type".to_string(),
                    text: text.to_string(),
                    target: str_member(args, "target").unwrap_or("").to_string(),
                };
                ok(id, &action_reply("type", &action, args, session, now))
            }
            None => err(id, "text required"),
        },
        "savvy_policy_check" => {
            if member(args, "action").is_none() {
                return err(id, "action required");
            }
            let action = match read_action(args) {
                Ok(action) => action,
                Err(message) => return err(id, &message),
            };
            let (risk, decision, reason) = classify(&action);
            let digest = crate::approval::action_hash(&action.kind, &action.text, &action.target);
            let payload = format!(
                "{{\"action_hash\":\"{}\",\"decision\":\"{decision:?}\",\"mutating\":{},\"reason\":\"{}\",\"risk\":\"{risk:?}\"}}",
                escape(&digest),
                mcp_session::mutating(risk, decision),
                escape(&reason),
            );
            ok(id, &payload)
        }
        other => err(id, &format!("unknown tool {other}")),
    }
}

/// Read a tool `action` argument, fail-closed on malformed input.
///
/// `action` must be an object with a non-empty string `kind`; absent `text`
/// and `target` default to empty, but a wrong type is an error, not an empty
/// click whose hash and gate verdict say nothing about the caller's command.
fn read_action(args: &[(String, Json)]) -> Result<Action, String> {
    let members: &[(String, Json)] = match member(args, "action") {
        Some(Json::Object(obj)) => obj.as_slice(),
        _ => return Err("action must be an object".to_string()),
    };
    let kind = match str_member(members, "kind") {
        Some(kind) if !kind.trim().is_empty() => kind.trim().to_string(),
        _ => return Err("action kind must be a non-empty string".to_string()),
    };
    let text = match member(members, "text") {
        Some(Json::String(text)) => text.clone(),
        Some(Json::Null) | None => String::new(),
        Some(_) => return Err("action text must be a string".to_string()),
    };
    let target = match member(members, "target") {
        Some(Json::String(target)) => target.clone(),
        Some(Json::Null) | None => String::new(),
        Some(_) => return Err("action target must be a string".to_string()),
    };
    Ok(Action { kind, text, target })
}

/// Reply suffix a mutating `savvy_act` appends: the ticket id and hash a
/// decision must name. Byte-identical to the Python `approval_suffix`.
fn approval_suffix(ticket: &mcp_session::ApprovalTicket, ttl_s: f64) -> String {
    format!(
        "; approval required: id={} action_hash={} expires_in_s={} summary=\"{}\"\
         ; not executed pending a decision bound to this hash",
        ticket.approval_id,
        ticket.action_hash,
        ttl_s as i64,
        ticket.summary
    )
}

/// Reply text for `savvy_act`.
///
/// Read-only and hard-blocked actions keep the plain dry-run line. A mutating
/// action gets a ticket and is never reported as executed until a decision
/// bound to its hash arrives; a caller-supplied `approved` boolean only draws
/// a note. `wait_ms` is accepted but cannot block here: the core has a single
/// stream and no out-of-band decision channel, so a wait is a "no decision"
/// and therefore a refusal to execute - fail closed.
fn act_reply(
    args: &[(String, Json)],
    session: &mut ApprovalSession,
    now: f64,
) -> Result<String, String> {
    if member(args, "action").is_none() {
        return Err("action required".to_string());
    }
    let action = read_action(args)?;
    Ok(action_reply("act", &action, args, session, now))
}

/// Reply text for one mutating-capable action tool (`act`, `click`, `type`).
fn action_reply(
    label: &str,
    action: &Action,
    args: &[(String, Json)],
    session: &mut ApprovalSession,
    now: f64,
) -> String {
    let (risk, decision, reason) = classify(action);
    let mut msg = format!(
        "dry-run {label}: kind={} risk={risk:?} decision={decision:?} ({reason})",
        action.kind
    );
    let flagged = bool_member(args, "approved") == Some(true);
    if !mcp_session::mutating(risk, decision) {
        if flagged {
            msg.push_str("; caller-supplied approved flag grants nothing");
        }
        return msg;
    }
    if let Some(approval_id) = str_member(args, "approval_id") {
        if !approval_id.is_empty() {
            let expected = str_member(args, "action_hash").unwrap_or("");
            let outcome = session.consume(approval_id, expected, Some(action), now);
            let hash = outcome
                .ticket
                .as_ref()
                .map(|t| t.action_hash.clone())
                .unwrap_or_default();
            if outcome.ok && outcome.replay {
                msg.push_str(&format!(
                    "; approval replay: id={approval_id} action_hash={hash} (already executed once; not executed again)"
                ));
            } else if outcome.ok {
                msg.push_str(&format!(
                    "; approval accepted: id={approval_id} action_hash={hash} (dry-run executed once; no live actuation in this core)"
                ));
            } else {
                msg.push_str(&format!(
                    "; approval refused: id={approval_id} reason={}; not executed",
                    outcome.reason
                ));
            }
            return msg;
        }
    }
    let requested = session.request(action, now);
    let Some(ticket) = requested.ticket else {
        msg.push_str(&format!("; approval refused: {}; not executed", requested.reason));
        return msg;
    };
    msg.push_str(&approval_suffix(&ticket, session.ttl_s()));
    if flagged {
        msg.push_str("; caller-supplied approved flag grants nothing");
    }
    msg
}

/// Reply text for `savvy_approval`: request / decide / status / events.
fn approval_reply(
    args: &[(String, Json)],
    session: &mut ApprovalSession,
    now: f64,
) -> Result<String, String> {
    let verb = str_member(args, "verb").ok_or_else(|| "verb required".to_string())?;
    let need = |key: &str| -> Result<String, String> {
        str_member(args, key)
            .filter(|value| !value.is_empty())
            .map(str::to_string)
            .ok_or_else(|| format!("{key} required"))
    };
    match verb {
        "request" => {
            if member(args, "action").is_none() {
                return Err("action required".into());
            }
            let action = read_action(args)?;
            let outcome = session.request(&action, now);
            Ok(mcp_session::ticket_payload_json(&outcome, session.ttl_s()))
        }
        "decide" => {
            let approval_id = need("approval_id")?;
            let action_hash = need("action_hash")?;
            let choice = match str_member(args, "decision") {
                Some(value @ ("approve" | "deny")) => value.to_string(),
                _ => return Err("decision must be approve or deny".into()),
            };
            let outcome = session.decide(&approval_id, &action_hash, &choice, now)?;
            Ok(mcp_session::ticket_payload_json(&outcome, session.ttl_s()))
        }
        "status" => {
            let approval_id = need("approval_id")?;
            let outcome = session.status(&approval_id, now);
            Ok(mcp_session::ticket_payload_json(&outcome, session.ttl_s()))
        }
        "events" => Ok(mcp_session::events_payload_json(session.events())),
        other => Err(format!("unknown approval verb {other}")),
    }
}

const TOOLS_JSON: &str = r#"[{"name":"savvy_observe","description":"Latest screen state summary (dry-run core)","inputSchema":{"type":"object","properties":{"scope":{"type":"string","enum":["screen","browser","phone","terminal"]}}}},{"name":"savvy_plan","description":"Plan commands for an intent (streamed lines)","inputSchema":{"type":"object","required":["intent"],"properties":{"intent":{"type":"string"},"provider":{"type":"string"}}}},{"name":"savvy_act","description":"Execute one command after gate approval (dry-run default)","inputSchema":{"type":"object","required":["action"],"properties":{"action":{"type":"object","required":["kind"],"properties":{"kind":{"type":"string","minLength":1},"text":{"type":"string"},"target":{"type":"string"}}},"approved":{"type":"boolean"}}}},{"name":"savvy_decide","description":"Bounded judgment via decider plug","inputSchema":{"type":"object","required":["question"],"properties":{"question":{"type":"string"},"options":{"type":"array","items":{"type":"string"}}}}},{"name":"savvy_stop","description":"Stop current task","inputSchema":{"type":"object","properties":{}}},{"name":"savvy_replay","description":"Replay a compiled workflow deterministically","inputSchema":{"type":"object","required":["workflow_id"],"properties":{"workflow_id":{"type":"string"}}}},{"name":"savvy_approval","description":"Approval-over-MCP: request, decide, inspect (action-hash bound)","inputSchema":{"type":"object","required":["verb"],"properties":{"verb":{"type":"string","enum":["request","decide","status","events"]},"action":{"type":"object","required":["kind"],"properties":{"kind":{"type":"string","minLength":1},"text":{"type":"string"},"target":{"type":"string"}}},"approval_id":{"type":"string"},"action_hash":{"type":"string"},"decision":{"type":"string","enum":["approve","deny"]}}}},{"name":"savvy_screenshot","description":"Capture the screen (dry-run core; descriptor only, no capture)","inputSchema":{"type":"object","properties":{"scope":{"type":"string","enum":["screen","browser","phone","terminal"]},"target":{"type":"string"}}}},{"name":"savvy_read_screen","description":"Read the current screen state summary (dry-run core)","inputSchema":{"type":"object","properties":{"scope":{"type":"string","enum":["screen","browser","phone","terminal"]}}}},{"name":"savvy_click","description":"Click a target after gate approval (dry-run default)","inputSchema":{"type":"object","required":["target"],"properties":{"target":{"type":"string"},"text":{"type":"string"},"approval_id":{"type":"string"},"action_hash":{"type":"string"},"approved":{"type":"boolean"},"wait_ms":{"type":"integer"}}}},{"name":"savvy_type","description":"Type text after gate approval (dry-run default)","inputSchema":{"type":"object","required":["text"],"properties":{"text":{"type":"string"},"target":{"type":"string"},"approval_id":{"type":"string"},"action_hash":{"type":"string"},"approved":{"type":"boolean"},"wait_ms":{"type":"integer"}}}},{"name":"savvy_policy_check","description":"Classify one action against the policy gate without executing it","inputSchema":{"type":"object","required":["action"],"properties":{"action":{"type":"object","required":["kind"],"properties":{"kind":{"type":"string","minLength":1},"text":{"type":"string"},"target":{"type":"string"}}}}}}]"#;

fn initialize_response(id: &str) -> String {
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id},\"result\":{{\"protocolVersion\":\"2024-11-05\",\"capabilities\":{{\"tools\":{{}}}},\"serverInfo\":{{\"name\":\"savvy\",\"version\":\"0.2.2\"}}}}}}"
    )
}

fn tools_list_response(id: &str) -> String {
    format!("{{\"jsonrpc\":\"2.0\",\"id\":{id},\"result\":{{\"tools\":{TOOLS_JSON}}}}}")
}

fn ok(id: &str, text: &str) -> String {
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id},\"result\":{{\"content\":[{{\"type\":\"text\",\"text\":\"{}\"}}]}}}}",
        escape(text)
    )
}

fn err(id: &str, message: &str) -> String {
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id},\"error\":{{\"code\":-32602,\"message\":\"{}\"}}}}",
        escape(message)
    )
}

fn rpc_error(id: &str, code: i32, message: &str) -> String {
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id},\"error\":{{\"code\":{code},\"message\":\"{}\"}}}}",
        escape(message)
    )
}

/// Minimal JSON string escape for the reply text.
pub fn escape(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

/// Optional string tool argument by key, read from `params.arguments`.
pub fn arg_str(line: &str, key: &str) -> Option<String> {
    let args = arguments_object(line)?;
    str_member(&args, key).map(str::to_string)
}

/// Optional boolean tool argument by key, read from `params.arguments`.
pub fn arg_bool(line: &str, key: &str) -> Option<bool> {
    let args = arguments_object(line)?;
    bool_member(&args, key)
}

fn arguments_object(line: &str) -> Option<Vec<(String, Json)>> {
    let Ok(Json::Object(request)) = Json::parse(line) else {
        return None;
    };
    let Some(Json::Object(params)) = member(&request, "params") else {
        return None;
    };
    match member(params, "arguments") {
        Some(Json::Object(args)) => Some(args.clone()),
        _ => None,
    }
}
