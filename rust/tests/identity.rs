//! Shared-vector conformance for the Rust identity gate and read-back helpers.
//!
//! Both tests read the same JSON fixtures the Python core uses, so `ok` and
//! `reason_code` must agree across cores.

mod support;

use savvy::identity::{
    verify_identity, ElementKey, FreshElement, FreshEvidence, IdentityGateConfig,
    TargetContext, WindowIdentity,
};
use savvy::readback::{
    simulate_readback, ReadBackSnapshot, ReadBackSpec,
};
use support::Json;

fn window_from(raw: &Json) -> Option<WindowIdentity> {
    if matches!(raw, Json::Null) {
        return None;
    }
    Some(WindowIdentity {
        app_id: raw.opt_str("app_id").unwrap_or_default(),
        pid: raw.i64("pid"),
        window_id: raw.opt_str("window_id").unwrap_or_default(),
        title_sha256: raw.opt_str("title_sha256").unwrap_or_default(),
        origin: raw.opt_str("origin").unwrap_or_default(),
    })
}

fn element_from(raw: &Json) -> FreshElement {
    FreshElement {
        reference: match raw.get("ref") {
            Some(Json::Int(value)) => Some(*value as u32),
            _ => None,
        },
        role: raw.opt_str("role").unwrap_or_default(),
        name: raw.opt_str("name").unwrap_or_default(),
        stable_id: raw.opt_str("stable_id").unwrap_or_default(),
        bounds: raw.bounds("bounds"),
        enabled: !raw.has_bool("enabled") || raw.bool("enabled"),
    }
}

fn planned_from(raw: &Json) -> TargetContext {
    let element = raw.get("element").expect("planned element");
    TargetContext {
        window: window_from(raw.get("window").expect("planned window"))
            .expect("planned window not null"),
        element: ElementKey {
            role: element.opt_str("role").unwrap_or_default(),
            name: element.opt_str("name").unwrap_or_default(),
            stable_id: element.opt_str("stable_id").unwrap_or_default(),
            bounds: element.bounds("bounds"),
            source: element.opt_str("source").unwrap_or_default(),
        },
        frame_sha256: raw.opt_str("frame_sha256").unwrap_or_default(),
        observation_seq: raw.i64("observation_seq"),
        captured_at_ms: raw.i64("captured_at_ms"),
    }
}

fn fresh_from(raw: &Json) -> FreshEvidence {
    let elements = raw
        .get("elements")
        .map(|items| items.arr().iter().map(element_from).collect())
        .unwrap_or_default();
    FreshEvidence {
        window: raw.get("window").and_then(window_from),
        elements,
        frame_sha256: raw.opt_str("frame_sha256").unwrap_or_default(),
        observation_seq: raw.i64("observation_seq"),
        captured_at_ms: raw.i64("captured_at_ms"),
        error: raw.opt_str("error"),
    }
}

#[test]
fn identity_vectors_match_python_reference() {
    let data = support::load_fixture("identity_vectors.json");
    let config = IdentityGateConfig::default();
    let vectors = data.get("vectors").expect("vectors").arr();
    assert!(!vectors.is_empty());
    for vector in vectors {
        let name = vector.opt_str("name").unwrap_or_default();
        let planned = planned_from(vector.get("planned").expect("planned"));
        let fresh = fresh_from(vector.get("fresh").expect("fresh"));
        let expected = vector.get("expected").expect("expected");
        let verdict = verify_identity(&planned, &fresh, &config);
        assert_eq!(
            verdict.ok,
            expected.bool("ok"),
            "{name}: ok ({})",
            verdict.detail
        );
        assert_eq!(
            verdict.reason_code,
            expected.opt_str("reason_code").unwrap_or_default(),
            "{name}: reason_code ({})",
            verdict.detail
        );
    }
}

fn snapshot_from(raw: &Json) -> ReadBackSnapshot {
    ReadBackSnapshot {
        window_key: raw.opt_str("window_key").unwrap_or_default(),
        frame_sha256: raw.opt_str("frame_sha256").unwrap_or_default(),
        target_present: raw.bool("target_present"),
        target_enabled: raw.bool("target_enabled"),
        target_value: raw.opt_str("target_value"),
        captured_at_ms: raw.i64("captured_at_ms"),
        error: raw.opt_str("error"),
    }
}

fn spec_from(raw: &Json) -> ReadBackSpec {
    if matches!(raw, Json::Null) {
        return ReadBackSpec::default();
    }
    ReadBackSpec {
        kind: raw.opt_str("kind").unwrap_or_else(|| "state_changed".into()),
        expected_value: raw.opt_str("expected_value"),
        timeout_ms: raw.i64("timeout_ms"),
        max_attempts: raw.i64("max_attempts"),
        poll_interval_ms: raw.i64("poll_interval_ms"),
    }
}

#[test]
fn readback_vectors_match_python_reference() {
    let data = support::load_fixture("readback_vectors.json");
    let vectors = data.get("vectors").expect("vectors").arr();
    assert!(!vectors.is_empty());
    for vector in vectors {
        let name = vector.opt_str("name").unwrap_or_default();
        let action = vector.get("action").expect("action");
        let action_kind = action.opt_str("kind").unwrap_or_default();
        let action_text = action.opt_str("text").unwrap_or_default();
        let spec = spec_from(vector.get("spec").expect("spec"));
        let before = snapshot_from(vector.get("before").expect("before"));
        let snapshots: Vec<Option<ReadBackSnapshot>> = vector
            .get("snapshots")
            .map(|items| {
                items
                    .arr()
                    .iter()
                    .map(|raw| {
                        if raw.bool("raise") {
                            None
                        } else {
                            Some(snapshot_from(raw))
                        }
                    })
                    .collect()
            })
            .unwrap_or_default();
        let expected = vector.get("expected").expect("expected");
        let verdict = simulate_readback(
            &action_kind,
            &action_text,
            &spec,
            &before,
            &snapshots,
        );
        assert_eq!(
            verdict.ok,
            expected.bool("ok"),
            "{name}: ok ({})",
            verdict.detail
        );
        assert_eq!(
            verdict.reason_code,
            expected.opt_str("reason_code").unwrap_or_default(),
            "{name}: reason_code ({})",
            verdict.detail
        );
        assert_eq!(
            verdict.attempts,
            expected.i64("attempts"),
            "{name}: attempts ({})",
            verdict.detail
        );
    }
}
