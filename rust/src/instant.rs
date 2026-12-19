//! Instant local commands - no model call. Exact/prefix phrases map straight
//! to Actions; anything else returns None and goes to the planner.

use crate::gate::{Action, GateDecision, classify};

pub fn instant_command(text: &str) -> Option<Action> {
    let t = text.trim().trim_matches('"').to_lowercase();
    if t.is_empty() {
        return None;
    }
    let action = if t == "stop" || t == "quit" || t == "esc esc" {
        Action::new("key", "Escape")
    } else if let Some(rest) = t.strip_prefix("label ") {
        Action { kind: "label".into(), text: rest.trim().to_string(), target: String::new() }
    } else if let Some(rest) = t.strip_prefix("open ") {
        Action::new("open", rest.trim())
    } else if t == "scroll down" {
        Action::new("scroll", "down")
    } else if t == "scroll up" {
        Action::new("scroll", "up")
    } else if t == "screenshot" || t == "take a screenshot" {
        Action::new("inspect", "")
    } else {
        return None;
    };
    // Instant commands still pass the gate: a blocked match falls through to None.
    if classify(&action).1 == GateDecision::Block {
        return None;
    }
    Some(action)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn locals_match() {
        assert_eq!(instant_command("label Hello").unwrap().kind, "label");
        assert_eq!(instant_command("open Downloads").unwrap().kind, "open");
        assert_eq!(instant_command("scroll down").unwrap().kind, "scroll");
        assert!(instant_command("sudo open terminal").is_none());
        assert!(instant_command("find flights to delhi").is_none());
    }
}
