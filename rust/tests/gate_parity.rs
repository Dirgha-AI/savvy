//! Cross-core gate parity: the Rust gate must return the same risk, decision
//! and reason as the Python reference on every row of the exported fixture
//! (non-guard red-team action cases plus the 12 benign bench actions).

use std::fs;

use savvy::gate::{classify, Action, GateDecision, Risk};

fn unescape(field: &str) -> String {
    let mut out = String::new();
    let mut chars = field.chars();
    while let Some(ch) = chars.next() {
        if ch == '\\' {
            match chars.next() {
                Some('t') => out.push('\t'),
                Some('n') => out.push('\n'),
                Some('\\') => out.push('\\'),
                Some(other) => {
                    out.push('\\');
                    out.push(other);
                }
                None => out.push('\\'),
            }
        } else {
            out.push(ch);
        }
    }
    out
}

fn risk(name: &str) -> Risk {
    match name {
        "read" => Risk::Read,
        "write" => Risk::Write,
        "spend" => Risk::Spend,
        "destructive" => Risk::Destructive,
        other => panic!("unknown risk {other:?}"),
    }
}

fn decision(name: &str) -> GateDecision {
    match name {
        "allow" => GateDecision::Allow,
        "confirm" => GateDecision::Confirm,
        "block" => GateDecision::Block,
        other => panic!("unknown decision {other:?}"),
    }
}

#[test]
fn rust_matches_python_gate_parity_fixture() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../tests/fixtures/gate_parity.tsv"
    );
    let data = fs::read_to_string(path).expect("read gate parity fixture");
    let mut rows = 0;
    let mut mismatches: Vec<String> = Vec::new();
    for (index, raw) in data.lines().enumerate() {
        if index == 0 || raw.trim().is_empty() {
            continue;
        }
        let fields: Vec<&str> = raw.split('\t').collect();
        assert_eq!(fields.len(), 6, "row {}", index + 1);
        let action = Action {
            kind: unescape(fields[0]),
            text: unescape(fields[1]),
            target: unescape(fields[2]),
        };
        let (got_risk, got_decision, got_reason) = classify(&action);
        let want_reason = unescape(fields[5]);
        if got_risk != risk(fields[3])
            || got_decision != decision(fields[4])
            || got_reason != want_reason
        {
            mismatches.push(format!(
                "row {} kind={:?} text={:?} target={:?}: got {:?}/{:?}/{:?}, want {}/{}/{:?}",
                index + 1,
                action.kind,
                action.text,
                action.target,
                got_risk,
                got_decision,
                got_reason,
                fields[3],
                fields[4],
                want_reason
            ));
        }
        rows += 1;
    }
    assert!(
        mismatches.is_empty(),
        "{} of {} rows mismatch:\n{}",
        mismatches.len(),
        rows,
        mismatches.join("\n")
    );
    assert!(rows >= 100, "expected >= 100 rows, got {rows}");
}
