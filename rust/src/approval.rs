//! Out-of-band approval tokens: the model proposes, the host approves.
//!
//! Parity port of `src/savvy/approval.py`. The host process holds a secret the
//! model cannot read and reveals a per-action token only after a human
//! approves. Each token binds the exact action (canonical hash), an expiry and
//! a single-use nonce, so a model can neither mint, replay nor retarget an
//! approval. Fail closed: no secret or no ttl means no authority at all.
//!
//! Approvals come from the host. There is deliberately no `mint_by_model`
//! path and none should ever be added: the core has no RNG, so the host also
//! supplies the nonce.

use crate::sha256::sha256;
use std::collections::HashSet;

const HMAC_BLOCK: usize = 64;

/// HMAC-SHA256 (RFC 2104) over the crate's own SHA-256.
pub fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k = [0u8; HMAC_BLOCK];
    if key.len() > HMAC_BLOCK {
        k[..32].copy_from_slice(&sha256(key));
    } else {
        k[..key.len()].copy_from_slice(key);
    }
    let mut inner = Vec::with_capacity(HMAC_BLOCK + msg.len());
    inner.extend(k.iter().map(|b| b ^ 0x36));
    inner.extend_from_slice(msg);
    let inner_hash = sha256(&inner);
    let mut outer = Vec::with_capacity(HMAC_BLOCK + 32);
    outer.extend(k.iter().map(|b| b ^ 0x5c));
    outer.extend_from_slice(&inner_hash);
    sha256(&outer)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// JSON string escaping byte-identical to Python
/// `json.dumps(..., ensure_ascii=False)`.
fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    for ch in s.chars() {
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
    out
}

/// Canonical SHA-256 over kind/text/target: sorted keys, tight separators,
/// UTF-8 JSON exactly as Python
/// `json.dumps({...}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
pub fn action_hash(kind: &str, text: &str, target: &str) -> String {
    let canonical = format!(
        "{{\"kind\":\"{}\",\"target\":\"{}\",\"text\":\"{}\"}}",
        json_escape(kind),
        json_escape(target),
        json_escape(text)
    );
    hex(&sha256(canonical.as_bytes()))
}

/// Where an answer came from. Only `Human` may grant.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ApprovalSource {
    Human,
    Injected,
    Default,
    Timeout,
}

impl ApprovalSource {
    pub fn as_str(self) -> &'static str {
        match self {
            ApprovalSource::Human => "human",
            ApprovalSource::Injected => "injected",
            ApprovalSource::Default => "default",
            ApprovalSource::Timeout => "timeout",
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Approval {
    pub action_hash: String,
    pub expires_at: f64,
    pub nonce: String,
    pub signature: String,
    /// Provenance of the answer; `issue` always records `Human`.
    pub source: ApprovalSource,
}

/// One approval outcome with its provenance and reason.
///
/// The module has no persistent receipt file, so the decision itself is the
/// receipt: `source` says who answered and `reason` says why it stuck.
#[derive(Debug, Clone, PartialEq)]
pub struct Decision {
    pub granted: bool,
    pub source: ApprovalSource,
    pub reason: String,
    pub approval: Option<Approval>,
}

/// Python's `repr(float)` for the values a host clock produces: shortest
/// round-trip digits, keeping `.0` on integral values.
fn float_repr(v: f64) -> String {
    if v.is_nan() {
        return "nan".into();
    }
    if v.is_infinite() {
        return if v < 0.0 { "-inf" } else { "inf" }.into();
    }
    let s = format!("{v}");
    if s.contains('.') || s.contains('e') || s.contains('E') {
        s
    } else {
        s + ".0"
    }
}

fn sign(secret: &[u8], action_digest: &str, expires_at: f64, nonce: &str) -> String {
    let message = format!("{action_digest}|{}|{nonce}", float_repr(expires_at));
    hex(&hmac_sha256(secret, message.as_bytes()))
}

/// Constant-time string equality: fold XOR over every byte, length included.
fn ct_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    let mut diff = a.len() ^ b.len();
    for i in 0..a.len().max(b.len()) {
        let x = a.get(i).copied().unwrap_or(0);
        let y = b.get(i).copied().unwrap_or(0);
        diff |= usize::from(x ^ y);
    }
    diff == 0
}

/// Host-side issuer/verifier for per-action approval tokens.
///
/// The secret lives in the host process only. Consumed nonces are remembered
/// so a token is single-use, and `verify` also rejects them so a caller cannot
/// replay by mistake.
pub struct ApprovalAuthority {
    secret: Vec<u8>,
    ttl_s: u64,
    used: HashSet<String>,
}

impl ApprovalAuthority {
    pub fn new(secret: &[u8], ttl_s: u64) -> Result<Self, String> {
        if secret.is_empty() {
            return Err("approval secret must be non-empty".into());
        }
        if ttl_s == 0 {
            return Err("approval ttl must be positive".into());
        }
        Ok(Self { secret: secret.to_vec(), ttl_s, used: HashSet::new() })
    }

    /// Issue a token for one exact action. Approvals come from the host; the
    /// nonce is supplied by the host (the core has no RNG) and must be at
    /// least 16 hex characters.
    pub fn issue(
        &mut self,
        kind: &str,
        text: &str,
        target: &str,
        now: f64,
        nonce: &str,
    ) -> Result<Approval, String> {
        self.issue_from(kind, text, target, now, nonce, ApprovalSource::Human)
    }

    /// Like `issue`, but records where the answer came from. Injected,
    /// default and timeout answers can never approve.
    pub fn issue_from(
        &mut self,
        kind: &str,
        text: &str,
        target: &str,
        now: f64,
        nonce: &str,
        source: ApprovalSource,
    ) -> Result<Approval, String> {
        if source != ApprovalSource::Human {
            return Err(format!("{} input cannot approve", source.as_str()));
        }
        if nonce.len() < 16 || !nonce.chars().all(|c| c.is_ascii_hexdigit()) {
            return Err("approval nonce must be >= 16 hex characters".into());
        }
        let digest = action_hash(kind, text, target);
        let expires_at = now + self.ttl_s as f64;
        let signature = sign(&self.secret, &digest, expires_at, nonce);
        Ok(Approval {
            action_hash: digest,
            expires_at,
            nonce: nonce.to_string(),
            signature,
            source,
        })
    }

    /// Ok only for an unexpired, unused token bound to this exact action.
    pub fn verify(
        &self,
        kind: &str,
        text: &str,
        target: &str,
        approval: &Approval,
        now: f64,
    ) -> Result<(), String> {
        if now > approval.expires_at {
            return Err("expired".into());
        }
        if !ct_eq(&approval.action_hash, &action_hash(kind, text, target)) {
            return Err("action mismatch".into());
        }
        let expected =
            sign(&self.secret, &approval.action_hash, approval.expires_at, &approval.nonce);
        if !ct_eq(&approval.signature, &expected) {
            return Err("bad signature".into());
        }
        if self.used.contains(&approval.nonce) {
            return Err("already used".into());
        }
        Ok(())
    }

    /// Verify, then burn the nonce so the token can never be reused.
    pub fn consume(
        &mut self,
        kind: &str,
        text: &str,
        target: &str,
        approval: &Approval,
        now: f64,
    ) -> Result<(), String> {
        self.verify(kind, text, target, approval, now)?;
        self.used.insert(approval.nonce.clone());
        Ok(())
    }
}

/// The human-in-the-loop prompt, hardened so it cannot approve itself.
///
/// Rules (each one closes a real failure mode):
///
/// - **Grace window (0.5 s).** Input arriving before the human could have
///   seen the prompt is ignored. A Return keypress queued while the overlay
///   was still painting, or a synthetic event racing the first frame, must
///   not count as consent.
/// - **Injected input never approves.** Anything arriving through an
///   injected-input path is tagged `Injected` and denied, whatever it says.
/// - **Default is deny.** Return with nothing focused is `Default` and
///   denies; there is no "yes by accident".
/// - **No always wins.** Once a deny lands in a prompt's window, a racing
///   approve in that same window is denied too.
/// - **Timeout is a deny**, recorded as `Timeout`.
///
/// Every decision is kept in `decisions` (an in-memory receipt: source and
/// reason, never free text from the model).
#[derive(Debug, Default)]
pub struct ApprovalPrompt {
    shown_at: Option<f64>,
    denied: bool,
    decisions: Vec<Decision>,
}

impl ApprovalPrompt {
    pub const GRACE_S: f64 = 0.5;

    pub fn new() -> Self {
        Self::default()
    }

    /// Prompt became visible: start the grace window.
    pub fn show(&mut self, now: f64) {
        self.shown_at = Some(now);
        self.denied = false;
    }

    pub fn decisions(&self) -> &[Decision] {
        &self.decisions
    }

    /// Answer the prompt. `None` means the input was ignored (grace window).
    ///
    /// `choice` is one of `approve`, `deny`, `default` (Return with nothing
    /// focused) or `timeout`.
    pub fn submit(
        &mut self,
        choice: &str,
        source: ApprovalSource,
        now: f64,
    ) -> Option<Decision> {
        if source == ApprovalSource::Injected {
            return Some(self.record(Decision {
                granted: false,
                source: ApprovalSource::Injected,
                reason: "injected input cannot approve".into(),
                approval: None,
            }));
        }
        if choice == "timeout" {
            return Some(self.record(Decision {
                granted: false,
                source: ApprovalSource::Timeout,
                reason: "prompt timed out".into(),
                approval: None,
            }));
        }
        let Some(shown_at) = self.shown_at else {
            return Some(self.record(Decision {
                granted: false,
                source,
                reason: "no prompt pending".into(),
                approval: None,
            }));
        };
        // Grace: ignore input that arrives before the human could have seen
        // the prompt. Timeout above is a clock event, not input.
        if now - shown_at < Self::GRACE_S {
            return None;
        }
        let decision = match choice {
            "default" => Decision {
                granted: false,
                source: ApprovalSource::Default,
                reason: "no focused choice: default is deny".into(),
                approval: None,
            },
            "deny" => {
                self.denied = true;
                Decision {
                    granted: false,
                    source,
                    reason: "denied".into(),
                    approval: None,
                }
            }
            "approve" if self.denied => Decision {
                granted: false,
                source,
                reason: "deny wins in the same window".into(),
                approval: None,
            },
            "approve" => Decision {
                granted: true,
                source,
                reason: "approved".into(),
                approval: None,
            },
            other => Decision {
                granted: false,
                source,
                reason: format!("unknown choice {other:?}"),
                approval: None,
            },
        };
        Some(self.record(decision))
    }

    /// Resolve several answers in one window; a deny anywhere wins.
    pub fn submit_all(
        &mut self,
        choices: &[&str],
        source: ApprovalSource,
        now: f64,
    ) -> Option<Decision> {
        if choices.contains(&"deny") {
            return self.submit("deny", source, now);
        }
        let mut decision = None;
        for choice in choices {
            decision = self.submit(choice, source, now);
            if let Some(d) = &decision {
                if !d.granted {
                    break;
                }
            }
        }
        decision
    }

    fn record(&mut self, decision: Decision) -> Decision {
        self.decisions.push(decision.clone());
        decision
    }
}
