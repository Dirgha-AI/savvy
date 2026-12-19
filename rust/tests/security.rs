//! Security regressions for planner/user text reaching `adb shell`.
//! Every rendered command is checked outside its quoted segments: no bare
//! `;`, `&&`, `||`, `|`, `$(` or backtick may survive quoting.

use std::io::Cursor;

use savvy::devices::{
    from_grammar, is_safe_package, mcp_line_too_long, read_capped_line, shell_quote, to_adb,
    PhoneAction, MCP_MAX_LINE,
};
use savvy::grammar::parse_line;

/// Strip POSIX single/double-quoted segments and backslash escapes, returning
/// only the text the shell would treat as syntax.
fn unquoted(s: &str) -> String {
    let mut out = String::new();
    let mut chars = s.chars().peekable();
    let mut in_single = false;
    let mut in_double = false;
    while let Some(c) = chars.next() {
        if in_single {
            if c == '\'' {
                in_single = false;
            }
            continue;
        }
        if in_double {
            match c {
                '\\' => {
                    chars.next();
                }
                '"' => in_double = false,
                _ => {}
            }
            continue;
        }
        match c {
            '\'' => in_single = true,
            '"' => in_double = true,
            '\\' => {
                chars.next(); // escaped char is literal
            }
            _ => out.push(c),
        }
    }
    out
}

fn assert_no_bare_operator(adb: &str) {
    let bare = unquoted(adb);
    for op in [";", "&&", "||", "|", "$(", "`"] {
        assert!(
            !bare.contains(op),
            "bare {op:?} survives quoting in {adb:?} (outside quotes: {bare:?})"
        );
    }
}

fn assert_payload_confined(adb: &str, payload: &str) {
    assert_no_bare_operator(adb);
    assert!(adb.contains(payload), "payload {payload:?} missing from {adb:?}");
    assert!(
        !unquoted(adb).contains(payload),
        "payload {payload:?} escaped quotes in {adb:?}"
    );
}

#[test]
fn planner_text_never_escapes_quotes() {
    for (line, payload) in [
        ("open \"com.app; rm -rf /\"", "rm -rf /"),
        ("type \"x'; rm -rf / #\"", "rm -rf /"),
        ("press \"back;reboot\"", "back;reboot"),
    ] {
        let action = from_grammar(&parse_line(line, None).unwrap()).unwrap();
        let adb = to_adb(&action, 1080, 2400);
        assert_payload_confined(&adb, payload);
    }

    // `scroll` only branches on the direction; the hostile token never lands
    // in the rendered command.
    let scroll = from_grammar(&parse_line("scroll \"down; reboot\"", None).unwrap()).unwrap();
    let adb = to_adb(&scroll, 1080, 2400);
    assert_no_bare_operator(&adb);
    assert!(!adb.contains("reboot"), "{adb:?}");

    // HandOver is not a grammar verb; render the action directly.
    let hand = PhoneAction::HandOver { reason: "x' && reboot".into() };
    assert_payload_confined(&to_adb(&hand, 1080, 2400), "&& reboot");
}

#[test]
fn safe_actions_remain_exact() {
    let back = from_grammar(&parse_line("press back", None).unwrap()).unwrap();
    assert_eq!(to_adb(&back, 1080, 2400), "input keyevent 4");
    let home = from_grammar(&parse_line("press home", None).unwrap()).unwrap();
    assert_eq!(to_adb(&home, 1080, 2400), "input keyevent 3");

    // Normalized 500,250 on 1080x2400 is unchanged.
    let tap = from_grammar(&parse_line("click 500 250", None).unwrap()).unwrap();
    assert_eq!(to_adb(&tap, 1080, 2400), "input tap 540 600");

    let launch = from_grammar(&parse_line("open com.android.settings", None).unwrap()).unwrap();
    assert_eq!(
        to_adb(&launch, 1080, 2400),
        "monkey -p com.android.settings -c android.intent.category.LAUNCHER 1"
    );

    let typed = PhoneAction::Type { text: "hi there".into() };
    assert_eq!(to_adb(&typed, 1080, 2400), "input text 'hi there'");
    let nul = PhoneAction::Type { text: "a\0b".into() };
    assert_eq!(to_adb(&nul, 1080, 2400), "input text 'ab'");
    assert_eq!(shell_quote(""), "''");
}

#[test]
fn unsafe_launch_degrades_to_quoted_text() {
    let launch = PhoneAction::Launch { app: "com.app; rm -rf /".into() };
    let adb = to_adb(&launch, 1080, 2400);
    assert_eq!(adb, "input text 'com.app; rm -rf /'");
    assert_payload_confined(&adb, "rm -rf /");
}

#[test]
fn package_validation() {
    assert!(is_safe_package("com.android.settings"));
    assert!(is_safe_package("org.example_app"));
    assert!(is_safe_package("a"));
    assert!(is_safe_package(&"a".repeat(255)));
    assert!(!is_safe_package(""));
    assert!(!is_safe_package("com.app; rm -rf /"));
    assert!(!is_safe_package("com.app -f"));
    assert!(!is_safe_package("com.app-x"));
    assert!(!is_safe_package("com/app"));
    assert!(!is_safe_package(&"a".repeat(256)));
}

#[test]
fn mcp_lines_are_capped() {
    assert!(!mcp_line_too_long(&"a".repeat(MCP_MAX_LINE)));
    assert!(mcp_line_too_long(&"a".repeat(MCP_MAX_LINE + 1)));

    // An over-long line is drained, not buffered, and the next request parses.
    let mut hostile = vec![b'{'; MCP_MAX_LINE + 10];
    hostile.push(b'\n');
    hostile.extend_from_slice(b"{\"id\":1}\n");
    let mut reader = Cursor::new(hostile);

    let (line, too_long) = read_capped_line(&mut reader, MCP_MAX_LINE).unwrap().unwrap();
    assert!(too_long);
    assert!(line.is_empty());

    let (line, too_long) = read_capped_line(&mut reader, MCP_MAX_LINE).unwrap().unwrap();
    assert!(!too_long);
    assert_eq!(line, "{\"id\":1}");
    assert_eq!(read_capped_line(&mut reader, MCP_MAX_LINE).unwrap(), None);
}
