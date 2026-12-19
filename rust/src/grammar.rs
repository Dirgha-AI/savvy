//! Incremental line-command grammar for streamed planner output.
//! One command per line, parsed as the newline arrives; lenient about
//! bullets/numbering/backticks/fences/commas/`click(10, 20)`/smart quotes.
//! Element refs (`press #N`) valid only against the shown element table.

use crate::gate::Action;

pub const VERBS: &[&str] = &[
    "move", "click", "double", "drag", "scroll", "type", "press", "hold", "release",
    "wait", "say", "done", "point", "focus", "open", "inspect", "copy", "task", "note",
    // guide/draw verbs: show, never act
    "circle", "arrow", "highlight", "box", "clear", "label", "card", "answer",
    "erase", "pen", "marker", "stroke", "step", "text", "line", "ellipse",
];
const TEXT_VERBS: &[&str] = &["type", "say", "done", "open", "note", "task", "label", "card", "answer", "text"];

#[derive(Debug, Clone, PartialEq)]
pub struct ParsedCommand {
    pub verb: String,
    pub args: Vec<String>,
    pub element_id: Option<u32>,
    pub coords: Vec<i32>,
}

impl ParsedCommand {
    pub fn to_action(&self) -> Action {
        if let Some(id) = self.element_id {
            return Action::element(&self.verb, id);
        }
        Action {
            kind: self.verb.clone(),
            text: self.args.join(" "),
            target: self.coords.iter().map(|c| c.to_string()).collect::<Vec<_>>().join(","),
        }
    }
}

fn alias(verb: &str) -> &str {
    match verb {
        "doubleclick" | "double_click" | "dblclick" => "double",
        "rightclick" | "right_click" => "click",
        "hover" | "mouse_move" => "move",
        "hotkey" | "key" | "keypress" => "press",
        "sleep" => "wait",
        "finish" => "done",
        "write" => "type",
        other => other,
    }
}

fn clean(raw: &str) -> String {
    let mut s = raw.trim().trim_matches('`').trim().to_string();
    for (a, b) in [("“", "\""), ("”", "\""), ("‘", "'"), ("’", "'")] {
        s = s.replace(a, b);
    }
    for p in ["- ", "* ", "• "] {
        if let Some(rest) = s.strip_prefix(p) {
            s = rest.trim_start().to_string();
            break;
        }
    }
    // leading numbering "1. " / "1) "
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        i += 1;
    }
    if i > 0 && i + 1 < bytes.len() && (bytes[i] == b'.' || bytes[i] == b')') && bytes[i + 1] == b' ' {
        s = s[i + 2..].trim_start().to_string();
    }
    s
}

fn parse_num(tok: &str) -> Option<i32> {
    tok.replace(',', "").parse::<f64>().ok().map(|v| v as i32)
}

pub fn parse_line(raw: &str, element_ids: Option<&[u32]>) -> Option<ParsedCommand> {
    let mut s = clean(raw);
    if s.is_empty() || s.starts_with("```") {
        return None;
    }
    if s.ends_with(')') {
        if let Some(open) = s.find('(') {
            let (verb_part, rest) = s.split_at(open);
            let inner = rest.trim_start_matches('(').trim_end_matches(')');
            s = format!("{} {}", verb_part.trim(), inner);
        }
    }
    let tokens: Vec<&str> = s.split_whitespace().collect();
    if tokens.is_empty() {
        return None;
    }
    let verb = alias(&tokens[0].to_lowercase()).to_string();
    if !VERBS.contains(&verb.as_str()) {
        return None;
    }
    let rest = &tokens[1..];
    // Element reference: press #3 | type #3 text | focus #3
    if let Some(first) = rest.first() {
        if let Some(id_str) = first.strip_prefix('#') {
            let id: u32 = id_str.parse().ok()?;
            let shown = element_ids?;
            if !shown.contains(&id) {
                return None; // planner referenced an element it was never shown: refuse
            }
            let args: Vec<String> = rest[1..].iter().map(|t| t.trim_matches('"').to_string()).collect();
            return Some(ParsedCommand { verb, args, element_id: Some(id), coords: vec![] });
        }
    }
    if TEXT_VERBS.contains(&verb.as_str()) {
        let args: Vec<String> = rest.iter().map(|t| t.trim_matches('"').to_string()).collect();
        return Some(ParsedCommand { verb, args, element_id: None, coords: vec![] });
    }
    let mut coords = Vec::new();
    let mut args = Vec::new();
    for tok in rest {
        let cleaned = tok.trim_matches('"');
        match parse_num(cleaned) {
            Some(n) if cleaned.chars().next().map(|c| c.is_ascii_digit() || c == '-').unwrap_or(false) && coords.len() < 4 => {
                coords.push(n)
            }
            _ => args.push(cleaned.to_string()),
        }
    }
    Some(ParsedCommand { verb, args, element_id: None, coords })
}

/// Streaming parser: feed chunks, get complete commands immediately.
pub struct LineParser {
    pub element_ids: Option<Vec<u32>>,
    pub prose: Vec<String>,
    buf: String,
}

impl LineParser {
    pub fn new(element_ids: Option<Vec<u32>>) -> Self {
        Self { element_ids, prose: Vec::new(), buf: String::new() }
    }

    pub fn feed(&mut self, chunk: &str) -> Vec<ParsedCommand> {
        self.buf.push_str(chunk);
        let mut out = Vec::new();
        while let Some(pos) = self.buf.find('\n') {
            let line: String = self.buf.drain(..=pos).collect();
            match parse_line(&line, self.element_ids.as_deref()) {
                Some(cmd) => out.push(cmd),
                None => {
                    let t = line.trim();
                    if !t.is_empty() {
                        self.prose.push(t.to_string());
                    }
                }
            }
        }
        out
    }

    pub fn flush(&mut self) -> Vec<ParsedCommand> {
        let tail = std::mem::take(&mut self.buf);
        match parse_line(&tail, self.element_ids.as_deref()) {
            Some(cmd) => vec![cmd],
            None => vec![],
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lenient_forms() {
        assert_eq!(parse_line("click(10, 20)", None).unwrap().coords, vec![10, 20]);
        assert_eq!(parse_line("- click 10, 20", None).unwrap().coords, vec![10, 20]);
        assert_eq!(parse_line("1. type \"hi 123\"", None).unwrap().args, vec!["hi".to_string(), "123".to_string()]);
        assert_eq!(parse_line("hotkey ctrl+space", None).unwrap().verb, "press");
    }

    #[test]
    fn element_validation() {
        assert!(parse_line("press #3", Some(&[1, 2])).is_none());
        assert_eq!(parse_line("press #2", Some(&[1, 2])).unwrap().element_id, Some(2));
        assert!(parse_line("press #2", None).is_none());
    }

    #[test]
    fn streaming() {
        let mut p = LineParser::new(Some(vec![1]));
        assert!(p.feed("thinking out loud\ncli").is_empty());
        let out = p.feed("ck 5 6\npress #1\n");
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].verb, "click");
        assert_eq!(p.prose, vec!["thinking out loud".to_string()]);
    }
}
