//! `savvy demo` -- offline launch demos: parse | gate | receipt | replay.
//! Deterministic and model-free: each demo replays a fixed script through the
//! real core (LineParser, gate::classify, ReceiptLog, compile_workflow), so the
//! transcript is reproducible on any machine with no network and no model.

use savvy::gate::{classify, Action};
use savvy::grammar::LineParser;
use savvy::receipts::{compile_workflow, timing_payload, verify, ReceiptLog};

pub const KINDS: &[&str] = &["parse", "gate", "receipt", "replay"];

/// Run one demo and return its full transcript.
pub fn run(kind: &str) -> Result<String, String> {
    match kind {
        "parse" => Ok(demo_parse()),
        "gate" => Ok(demo_gate()),
        "receipt" => demo_receipt(),
        "replay" => Ok(demo_replay()),
        other => Err(format!(
            "unknown demo {other:?}; available kinds: {}",
            KINDS.join(", ")
        )),
    }
}

/// Stream a planner script through the incremental line parser, with the
/// element table the planner was shown. `press #9` is refused (never shown).
fn demo_parse() -> String {
    let mut out = String::from(
        "demo parse: streamed planner lines -> LineParser (element table [1, 2, 3])\n",
    );
    let mut parser = LineParser::new(Some(vec![1, 2, 3]));
    let chunks = [
        "The search box is element ",
        "#1.\n",
        "- click #1\n",
        "type \"quarterly receipts\"\n",
        "press Enter\n",
        "press #9\n",
        "wait 500\n",
        "done \"search results are open\"\n",
    ];
    for chunk in chunks {
        for cmd in parser.feed(chunk) {
            out.push_str(&format!(
                "cmd   {:<5} args={:?} element={:?} coords={:?}\n",
                cmd.verb, cmd.args, cmd.element_id, cmd.coords
            ));
        }
    }
    for line in &parser.prose {
        out.push_str(&format!("prose {line}\n"));
    }
    out
}

/// Classify a representative action list through the safety gate.
fn demo_gate() -> String {
    let actions = [
        Action::new("script", "sudo rm -rf /"),
        Action::new("type", "password: hunter2"),
        Action::new("key", "delete file permanently"),
        Action::new("type", "pay invoice #42"),
        Action::element("click", 3),
        Action::new("inspect", "screen"),
    ];
    let mut out =
        String::from("demo gate: classify() over a real action list (no model calls)\n");
    out.push_str(&format!(
        "{:<30} {:<12} {:<9} {}\n",
        "action", "risk", "decision", "reason"
    ));
    for action in &actions {
        let (risk, decision, reason) = classify(action);
        let label = if action.text.is_empty() {
            action.kind.clone()
        } else {
            format!("{} {:?}", action.kind, action.text)
        };
        out.push_str(&format!(
            "{:<30} {:<12?} {:<9?} {}\n",
            label, risk, decision, reason
        ));
    }
    out
}

/// Write a throwaway hash-chained receipt log, verify it, then delete it.
/// The temp path is masked in the transcript so output stays deterministic.
fn demo_receipt() -> Result<String, String> {
    let dir = std::env::temp_dir().join(format!("savvy-demo-{}", std::process::id()));
    let path = dir.join("receipts.jsonl");
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let _ = std::fs::remove_file(&path); // fresh chain even after a crashed run

    let appended = (|| -> Result<(), String> {
        let mut log = ReceiptLog::open(&path).map_err(|e| e.to_string())?;
        log.append("session.start", "{\"mode\":\"dry-run\"}")?;
        let timing =
            timing_payload(&[("observe", 4.2), ("inference", 18.75), ("dispatch", 1.5)])?;
        log.append("timing", &timing)?;
        log.append("action", "{\"kind\":\"click\",\"verified\":true}")?;
        Ok(())
    })();

    // Verify and clean up even if an append failed, then report.
    let verified = verify(&path);
    let _ = std::fs::remove_file(&path);
    let _ = std::fs::remove_dir(&dir);
    appended?;
    let n = verified?;
    Ok(format!(
        "demo receipt: hash-chained JSONL at <tmp>/savvy-demo-<pid>/receipts.jsonl (deleted after verify)\nchain ok ({n} records)\n"
    ))
}

/// Compile a fake trajectory: verified steps are kept, the rest dropped.
fn demo_replay() -> String {
    let trajectory: &[(&str, &str, bool, bool)] = &[
        ("click", "#1 search box", true, true),
        ("type", "quarterly receipts", true, true),
        ("click", "#7 guessed button", true, false),
    ];
    let (kept, dropped) = compile_workflow(trajectory);
    let mut out = String::from(
        "demo replay: compile_workflow() keeps executed+verified steps only\n",
    );
    for (kind, text, executed, verified) in trajectory {
        let disposition = if *executed && *verified { "keep" } else { "drop" };
        out.push_str(&format!(
            "{disposition:<4} {kind} {text}  (executed={executed} verified={verified})\n"
        ));
    }
    out.push_str(&format!("workflow: {kept} kept, {dropped} dropped\n"));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_kind_ok() {
        let out = run("parse").unwrap();
        assert!(out.contains("cmd"));
        assert!(out.contains("click"));
        assert!(out.contains("element=Some(1)"));
        assert!(out.contains("prose"));
    }

    #[test]
    fn gate_kind_ok() {
        let out = run("gate").unwrap();
        assert!(out.contains("hard rule: destructive shell command (rm)"));
        assert!(out.contains("credential"));
        assert!(out.contains("Block"));
        assert!(out.contains("Confirm"));
    }

    #[test]
    fn receipt_kind_ok() {
        let out = run("receipt").unwrap();
        assert!(out.contains("chain ok (3 records)"));
    }

    #[test]
    fn replay_kind_ok() {
        let out = run("replay").unwrap();
        assert!(out.contains("drop click #7"));
        assert!(out.contains("workflow: 2 kept, 1 dropped"));
    }

    #[test]
    fn unknown_kind_lists_available() {
        let err = run("nope").unwrap_err();
        for kind in KINDS {
            assert!(err.contains(kind), "missing {kind} in {err}");
        }
    }
}
