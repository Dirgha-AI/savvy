//! Cross-core parity for embodied (robot) action classification: the same TSV
//! fixture used by tests/test_gate_embodied.py is classified by the Rust gate.

use std::fs;

use savvy::gate::{classify, Action, GateDecision, Risk};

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
fn rust_matches_embodied_fixture() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../tests/fixtures/gate_embodied.tsv"
    );
    let data = fs::read_to_string(path).expect("read embodied gate fixture");
    let mut rows = 0;
    for (index, raw) in data.lines().enumerate() {
        if index == 0 || raw.trim().is_empty() {
            continue; // header / blank
        }
        let fields: Vec<&str> = raw.split('\t').collect();
        assert_eq!(fields.len(), 4, "row {}: {raw:?}", index + 1);
        let action = Action::new(fields[0], fields[1]);
        let (got_risk, got_decision, reason) = classify(&action);
        assert_eq!(
            got_risk,
            risk(fields[2]),
            "row {} risk for {raw:?}: {reason}",
            index + 1
        );
        assert_eq!(
            got_decision,
            decision(fields[3]),
            "row {} decision for {raw:?}: {reason}",
            index + 1
        );
        rows += 1;
    }
    assert!(rows >= 16, "expected at least 16 fixture rows, got {rows}");
}
