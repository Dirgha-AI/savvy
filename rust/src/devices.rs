//! All-machines device layer: one grammar, every machine.
//! Patterns lifted from HKUDS/PhoneGo (MIT): PhoneDevice transport protocol,
//! macro-first routing with VLM fallback, platform-neutral macro steps,
//! normalized (0..1000) relative coordinates, typed handover outcomes.
//! CLI-Anything (Apache-2.0) contributes the CLI device rung via CLI-Hub.

use std::io::BufRead;

use crate::grammar::ParsedCommand;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeviceKind {
    Desktop,
    Phone,
    Browser,
    Cli,
    Terminal,
    Embodied, // phone-as-brain style: robot/frame actuated via its controller node
}

/// Typed non-success outcomes (PhoneGo devices/base pattern): failures are
/// values the loop can act on (hand over to human, refuse launch), not crashes.
#[derive(Debug, Clone, PartialEq)]
pub enum DeviceOutcome {
    Done,
    NeedsHandover(String),
    LaunchRefused(String),
    Unsupported(String),
}

/// Phone action space (PhoneGo ARG_ORDER): coordinates are normalized 0..1000.
#[derive(Debug, Clone, PartialEq)]
pub enum PhoneAction {
    Tap { rx: i32, ry: i32 },
    LongPress { rx: i32, ry: i32, duration_ms: u32 },
    Swipe { rx1: i32, ry1: i32, rx2: i32, ry2: i32, duration_ms: u32 },
    Type { text: String },
    TapText { label: String },
    Scroll { direction: String },
    Launch { app: String },
    Back,
    Home,
    Wait { ms: u32 },
    HandOver { reason: String },
    Shell { command: String },
}

pub const SUPPORTED_PHONE_ACTIONS: &[&str] = &[
    "tap", "long_press", "swipe", "type", "tap_text", "scroll", "launch",
    "back", "home", "wait", "hand_over", "shell", "finish",
];

/// Map a grammar command onto the phone action space.
pub fn from_grammar(cmd: &ParsedCommand) -> Option<PhoneAction> {
    let c = |i: usize| cmd.coords.get(i).copied().unwrap_or(0);
    Some(match cmd.verb.as_str() {
        "click" => PhoneAction::Tap { rx: c(0), ry: c(1) },
        "double" => PhoneAction::LongPress { rx: c(0), ry: c(1), duration_ms: 500 },
        "drag" => PhoneAction::Swipe { rx1: c(0), ry1: c(1), rx2: c(2), ry2: c(3), duration_ms: 300 },
        "scroll" => PhoneAction::Scroll { direction: cmd.args.first().cloned().unwrap_or_else(|| "down".into()) },
        "type" => PhoneAction::Type { text: cmd.args.join(" ") },
        "press" => {
            let key = cmd.args.first().map(|s| s.to_lowercase()).unwrap_or_default();
            match key.as_str() {
                "back" => PhoneAction::Back,
                "home" => PhoneAction::Home,
                other => {
                    // Keyevent arguments are free text from the planner. Bare
                    // keycodes/names pass through; anything else is quoted so
                    // adb sees one inert argument instead of a shell operator.
                    let arg = if !other.is_empty()
                        && other.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
                    {
                        other.to_string()
                    } else {
                        shell_quote(&other)
                    };
                    PhoneAction::Shell { command: format!("input keyevent {arg}") }
                }
            }
        }
        "open" => PhoneAction::Launch { app: cmd.args.join(" ") },
        "wait" => PhoneAction::Wait { ms: cmd.coords.first().copied().unwrap_or(500).max(0) as u32 },
        "done" => PhoneAction::HandOver { reason: cmd.args.join(" ") }, // terminal marker handled by loop
        _ => return None,
    })
}

fn scale(v: i32, dim: i32) -> i32 {
    (v * dim / 1000).clamp(0, dim.max(1) - 1)
}

/// POSIX single-quote a value for `adb shell`: the result is exactly one shell
/// word. Embedded single quotes become the `'\''` idiom, NUL bytes are dropped
/// (they cannot survive an argv anyway), and the empty string becomes `''`.
pub fn shell_quote(s: &str) -> String {
    let cleaned: String = s.chars().filter(|c| *c != '\0').collect();
    if cleaned.is_empty() {
        return "''".to_string();
    }
    format!("'{}'", cleaned.replace('\'', "'\\''"))
}

/// Launch targets must be bare package/bundle ids: `[A-Za-z0-9._]`, 1..=255
/// chars. Anything else never becomes a raw device command.
pub fn is_safe_package(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 255
        && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '_')
}

/// Cap for one MCP stdio request line (1 MiB): longer lines are rejected and
/// drained, never buffered whole.
pub const MCP_MAX_LINE: usize = 1_048_576;

/// True when a line exceeds the MCP stdio cap.
pub fn mcp_line_too_long(line: &str) -> bool {
    line.len() > MCP_MAX_LINE
}

/// Read one newline-terminated line from `reader`, buffering at most `max`
/// bytes of content. Returns `Ok(None)` at EOF, otherwise `(line, too_long)`.
/// An over-long line is drained to its newline and reported with an empty
/// `line`, so hostile input can never allocate unbounded memory.
pub fn read_capped_line<R: BufRead>(
    reader: &mut R,
    max: usize,
) -> std::io::Result<Option<(String, bool)>> {
    let mut buf = Vec::new();
    let mut too_long = false;
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            if buf.is_empty() && !too_long {
                return Ok(None);
            }
            break;
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            if !too_long {
                let room = max.saturating_sub(buf.len());
                buf.extend_from_slice(&available[..pos.min(room)]);
                too_long = pos > room;
            }
            reader.consume(pos + 1);
            break;
        }
        let len = available.len();
        if !too_long {
            let room = max.saturating_sub(buf.len());
            buf.extend_from_slice(&available[..len.min(room)]);
            too_long = len > room;
        }
        reader.consume(len);
    }
    if too_long {
        return Ok(Some((String::new(), true)));
    }
    let mut line = String::from_utf8_lossy(&buf).into_owned();
    if line.ends_with('\r') {
        line.pop(); // match BufRead::lines() CRLF handling
    }
    Ok(Some((line, false)))
}

/// Render as an `adb shell` command for a screen of width x height (pixels).
/// Coordinates arrive normalized 0..1000 and scale to the device — the same
/// logical-vs-physical distinction PhoneGo/WDA apply on iOS.
pub fn to_adb(action: &PhoneAction, width: i32, height: i32) -> String {
    match action {
        PhoneAction::Tap { rx, ry } => format!("input tap {} {}", scale(*rx, width), scale(*ry, height)),
        PhoneAction::LongPress { rx, ry, duration_ms } => {
            format!("input swipe {x} {y} {x} {y} {duration_ms}", x = scale(*rx, width), y = scale(*ry, height))
        }
        PhoneAction::Swipe { rx1, ry1, rx2, ry2, duration_ms } => format!(
            "input swipe {} {} {} {} {duration_ms}",
            scale(*rx1, width), scale(*ry1, height), scale(*rx2, width), scale(*ry2, height)
        ),
        PhoneAction::Type { text } => {
            format!("input text {}", shell_quote(text))
        }
        PhoneAction::TapText { label } => format!("tap_text:{}", shell_quote(label)), // resolved by on-device helper/UI dump
        PhoneAction::Scroll { direction } => {
            let (x, y1, y2) = (450, 700, 300);
            if direction == "up" { format!("input swipe {x} {y2} {x} {y1} 300") } else { format!("input swipe {x} {y1} {x} {y2} 300") }
        }
        PhoneAction::Launch { app } => {
            // Only a bare package id may reach monkey. An unsafe id (spaces,
            // `;`, `&&`, …) degrades to typing it as quoted literal text: the
            // renderer stays total and never emits an unvalidated command.
            if is_safe_package(app) {
                format!("monkey -p {app} -c android.intent.category.LAUNCHER 1")
            } else {
                format!("input text {}", shell_quote(app))
            }
        }
        PhoneAction::Back => "input keyevent 4".into(),
        PhoneAction::Home => "input keyevent 3".into(),
        PhoneAction::Wait { ms } => format!("sleep {ms}"), // caller-side delay marker
        PhoneAction::HandOver { reason } => format!("hand_over:{}", shell_quote(reason)),
        // Explicit escape hatch: the caller (gate/capability layer) owns this
        // string. The executor still bounds its runtime with `AdbExecutor::timeout`.
        PhoneAction::Shell { command } => command.clone(),
    }
}

/// Platform-neutral macro step (PhoneGo macro format): package on Android,
/// bundle_id on iOS — both keys accepted by executors.
#[derive(Debug, Clone, PartialEq)]
pub struct MacroStep {
    pub action: String,
    pub package: String,
    pub x: i32,
    pub y: i32,
    pub wait_ms: u32,
}

pub fn validate_macro_step(step: &MacroStep) -> Result<(), String> {
    if !SUPPORTED_PHONE_ACTIONS.contains(&step.action.as_str()) {
        return Err(format!("unsupported macro action {:?}", step.action));
    }
    Ok(())
}

/// Round-0 routing (PhoneGo macro-first): match task text against library
/// macro names/keywords BEFORE any vision call. Returns macro name on hit.
pub fn route_macro<'a>(task: &str, library: &'a [(String, Vec<String>)]) -> Option<&'a str> {
    let t = task.to_lowercase();
    for (name, keywords) in library {
        if t.contains(&name.to_lowercase()) {
            return Some(name.as_str());
        }
        if keywords.iter().any(|k| t.contains(&k.to_lowercase())) {
            return Some(name.as_str());
        }
    }
    None
}

/// CLI-Anything rung: build a CLI-Hub command (install/launch), names sanitized.
pub fn cli_hub_command(verb: &str, cli_name: &str) -> Result<String, String> {
    if !matches!(verb, "install" | "launch" | "info" | "update" | "uninstall") {
        return Err(format!("unsupported cli-hub verb {verb:?}"));
    }
    if cli_name.is_empty() || !cli_name.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_') {
        return Err(format!("unsafe cli name {cli_name:?}"));
    }
    Ok(format!("cli-hub {verb} {cli_name}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::grammar::parse_line;

    #[test]
    fn grammar_to_phone_and_adb() {
        let cmd = parse_line("click 500 250", None).unwrap();
        let a = from_grammar(&cmd).unwrap();
        assert_eq!(a, PhoneAction::Tap { rx: 500, ry: 250 });
        assert_eq!(to_adb(&a, 1080, 2400), "input tap 540 600");
        let back = from_grammar(&parse_line("press back", None).unwrap()).unwrap();
        assert_eq!(to_adb(&back, 1080, 2400), "input keyevent 4");
    }

    #[test]
    fn macro_routing_first() {
        let lib = vec![("order-food".to_string(), vec!["hungry".to_string(), "food".to_string()])];
        assert_eq!(route_macro("I am hungry, order food", &lib), Some("order-food"));
        assert_eq!(route_macro("check email", &lib), None);
        let bad = MacroStep { action: "explode".into(), package: String::new(), x: 0, y: 0, wait_ms: 0 };
        assert!(validate_macro_step(&bad).is_err());
    }

    #[test]
    fn cli_hub_sanitized() {
        assert_eq!(cli_hub_command("install", "gimp").unwrap(), "cli-hub install gimp");
        assert!(cli_hub_command("install", "gimp; rm -rf").is_err());
    }

    #[test]
    fn shell_quote_wraps_and_escapes() {
        assert_eq!(shell_quote("plain"), "'plain'");
        assert_eq!(shell_quote(""), "''");
        assert_eq!(shell_quote("a b"), "'a b'");
        assert_eq!(shell_quote("x'; rm -rf / #"), "'x'\\''; rm -rf / #'");
        assert_eq!(shell_quote("nul\0byte"), "'nulbyte'");
        assert_eq!(shell_quote("\0"), "''");
    }

    #[test]
    fn package_ids_are_bare() {
        assert!(is_safe_package("com.android.settings"));
        assert!(is_safe_package("org.example_app"));
        assert!(is_safe_package("a"));
        assert!(!is_safe_package(""));
        assert!(!is_safe_package("com.app; rm -rf /"));
        assert!(!is_safe_package("com.app -f"));
        assert!(!is_safe_package(&"a".repeat(256)));
        assert!(is_safe_package(&"a".repeat(255)));
    }

    #[test]
    fn capped_lines_bound_memory() {
        let short = b"{\"id\":1}\n{\"id\":2}\n";
        let mut reader = std::io::Cursor::new(short.to_vec());
        assert_eq!(read_capped_line(&mut reader, 64).unwrap(), Some(("{\"id\":1}".into(), false)));
        assert_eq!(read_capped_line(&mut reader, 64).unwrap(), Some(("{\"id\":2}".into(), false)));
        assert_eq!(read_capped_line(&mut reader, 64).unwrap(), None);

        // An over-long line is drained, not buffered, and the next line survives.
        let mut hostile = vec![b'x'; 4096];
        hostile.push(b'\n');
        hostile.extend_from_slice(b"ok\n");
        let mut reader = std::io::Cursor::new(hostile);
        assert_eq!(read_capped_line(&mut reader, 1024).unwrap(), Some((String::new(), true)));
        assert_eq!(read_capped_line(&mut reader, 1024).unwrap(), Some(("ok".into(), false)));
        assert!(!mcp_line_too_long(&"x".repeat(MCP_MAX_LINE)));
        assert!(mcp_line_too_long(&"x".repeat(MCP_MAX_LINE + 1)));
    }
}
