//! Integration: streamed planner lines -> grammar -> gate -> decider -> receipt.

use savvy::decider::RulesDecider;
use savvy::gate::{classify, GateDecision};
use savvy::grammar::LineParser;
use savvy::session::{SessionMachine, SessionState};

#[test]
fn planner_line_flow() {
    let mut p = LineParser::new(Some(vec![1, 2]));
    let cmds = p.feed("planning...\nclick 100, 200\npress #2\ntype \"sudo rm -rf /\"\n");
    assert_eq!(cmds.len(), 3);
    assert_eq!(cmds[1].element_id, Some(2));
    // third line: parsed as type with full text; gate must BLOCK it
    let action = cmds[2].to_action();
    assert_eq!(classify(&action).1, GateDecision::Block);
    // first click classifies WRITE/ALLOW
    assert_eq!(classify(&cmds[0].to_action()).1, GateDecision::Allow);
}

#[test]
fn session_supersede_flow() {
    let mut m = SessionMachine::default();
    for ev in ["session.start", "notice.ack", "consent.granted", "speech.heard"] {
        m.transition(ev).unwrap();
    }
    let d = RulesDecider::default();
    assert!(d.speech_for_me("hey savvy change of plan", false).value);
    m.transition("plan.ready").unwrap();
    assert_eq!(m.state, SessionState::Acting);
    assert!(m.supersede());
    assert_eq!(m.state, SessionState::Listening);
}
