//! Write read-back pure verdict helper.
//!
//! Rust mirror of `src/savvy/readback.py` checks. The probe, clock and sleeper
//! are embedding seams; this module compares snapshots and simulates the
//! bounded poll loop deterministically for shared-vector conformance.

pub const READBACK_KINDS: &[&str] = &["value_equals", "state_changed", "target_present"];
pub const REASON_CODES: &[&str] = &[
    "ok",
    "readback_unavailable",
    "readback_timeout",
    "readback_mismatch",
    "readback_error",
];

#[derive(Debug, Clone, PartialEq)]
pub struct ReadBackSpec {
    pub kind: String,
    pub expected_value: Option<String>,
    pub timeout_ms: i64,
    pub max_attempts: i64,
    pub poll_interval_ms: i64,
}

impl Default for ReadBackSpec {
    fn default() -> Self {
        Self {
            kind: "state_changed".into(),
            expected_value: None,
            timeout_ms: 1500,
            max_attempts: 8,
            poll_interval_ms: 100,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ReadBackSnapshot {
    pub window_key: String,
    pub frame_sha256: String,
    pub target_present: bool,
    pub target_enabled: bool,
    pub target_value: Option<String>,
    pub captured_at_ms: i64,
    pub error: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ReadBackVerdict {
    pub ok: bool,
    pub reason_code: String,
    pub detail: String,
    pub attempts: i64,
}

fn reject(code: &str, detail: impl Into<String>, attempts: i64) -> ReadBackVerdict {
    ReadBackVerdict {
        ok: false,
        reason_code: code.to_string(),
        detail: detail.into(),
        attempts,
    }
}

/// Compare one after snapshot against the spec and the before snapshot.
pub fn check_readback(action_kind: &str, action_text: &str,
                      spec: &ReadBackSpec, before: &ReadBackSnapshot,
                      after: &ReadBackSnapshot) -> Result<String, String> {
    match spec.kind.as_str() {
        "value_equals" => {
            let expected = spec.expected_value.as_deref().or_else(|| {
                if action_kind == "type" { Some(action_text) } else { None }
            });
            let Some(expected) = expected else {
                return Err("value_equals requires expected_value".into());
            };
            if !after.target_present {
                return Err("target not present".into());
            }
            if !after.target_enabled {
                return Err("target disabled".into());
            }
            let Some(value) = after.target_value.as_deref() else {
                return Err("target value missing".into());
            };
            if value != expected {
                return Err("target value mismatch".into());
            }
            Ok("target value equals expected".into())
        }
        "state_changed" => {
            let mut changed: Vec<&str> = Vec::new();
            if after.frame_sha256 != before.frame_sha256 {
                changed.push("frame");
            }
            if after.window_key != before.window_key {
                changed.push("window");
            }
            if after.target_value != before.target_value {
                changed.push("value");
            }
            if after.target_present != before.target_present {
                changed.push("presence");
            }
            if after.target_enabled != before.target_enabled {
                changed.push("enabled");
            }
            if changed.is_empty() {
                return Err("state unchanged".into());
            }
            Ok(format!("state changed: {}", changed.join(",")))
        }
        "target_present" => {
            if after.target_present {
                Ok("target present".into())
            } else {
                Err("target not present".into())
            }
        }
        other => Err(format!("unknown readback kind: {other:?}")),
    }
}

/// Deterministic poll simulation matching the Python `WriteReadBack.verify`
/// loop. `snapshots[i]` is the probe result for attempt i+1 (`None` = probe
/// error/raise); the last entry repeats when the script is shorter.
pub fn simulate_readback(action_kind: &str, action_text: &str,
                         spec: &ReadBackSpec, before: &ReadBackSnapshot,
                         snapshots: &[Option<ReadBackSnapshot>]) -> ReadBackVerdict {
    let kind = spec.kind.trim().to_lowercase();
    if !READBACK_KINDS.contains(&kind.as_str()) {
        return reject("readback_error",
                      format!("unknown readback kind: {:?}", spec.kind), 0);
    }
    if spec.max_attempts <= 0 {
        return reject("readback_error", "max_attempts must be positive", 0);
    }
    if spec.timeout_ms < 0 {
        return reject("readback_error", "timeout_ms must be non-negative", 0);
    }
    let poll_ms = spec.poll_interval_ms.max(0);
    let mut elapsed = 0_i64;
    let mut attempts = 0_i64;
    let mut last_failure = "readback_mismatch";
    let mut last_detail = "no attempt made".to_string();
    let mut timed_out = false;

    for attempt in 1..=spec.max_attempts {
        if attempt > 1 && elapsed >= spec.timeout_ms {
            timed_out = true;
            break;
        }
        attempts = attempt;
        let index = ((attempt - 1) as usize).min(snapshots.len().saturating_sub(1));
        let item = snapshots.get(index).and_then(|entry| entry.as_ref());
        match item {
            None => {
                last_failure = "readback_error";
                last_detail = "probe returned None".to_string();
            }
            Some(snapshot) => {
                if let_some_error(snapshot) {
                    last_failure = "readback_error";
                    last_detail = format!(
                        "probe snapshot error: {}",
                        snapshot.error.as_deref().unwrap_or("")
                    );
                } else {
                    let mut resolved = spec.clone();
                    resolved.kind = kind.clone();
                    match check_readback(action_kind, action_text, &resolved,
                                         before, snapshot)
                    {
                        Ok(detail) => {
                            return ReadBackVerdict {
                                ok: true,
                                reason_code: "ok".into(),
                                detail,
                                attempts,
                            };
                        }
                        Err(detail) => {
                            last_failure = "readback_mismatch";
                            last_detail = detail;
                        }
                    }
                }
            }
        }
        if attempt >= spec.max_attempts {
            break;
        }
        elapsed += poll_ms;
        if elapsed >= spec.timeout_ms {
            timed_out = true;
            break;
        }
    }

    if timed_out {
        return reject(
            "readback_timeout",
            format!("no matching state within {}ms", spec.timeout_ms),
            attempts,
        );
    }
    reject(last_failure, last_detail, attempts)
}

fn let_some_error(snapshot: &ReadBackSnapshot) -> bool {
    snapshot.error.as_deref().map(|e| !e.is_empty()).unwrap_or(false)
}
