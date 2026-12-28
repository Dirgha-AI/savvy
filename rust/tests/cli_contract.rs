//! CLI contract tests: spawn the real binary and assert on its observable
//! behaviour (exit codes, stdout/stderr substrings). No network, no GPU,
//! no writes outside the OS temp dir (and only the built-in demos touch that).

use std::io::Write;
use std::process::{Command, Stdio};

/// Spawn the built `savvy` binary with `args`, optionally feeding `stdin`
/// (closed afterwards so the process sees EOF), and collect
/// `(exit_code, stdout, stderr)`.
fn run(args: &[&str], stdin: Option<&str>) -> (i32, String, String) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_savvy"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("failed to spawn savvy binary");

    if let Some(input) = stdin {
        child
            .stdin
            .as_mut()
            .expect("stdin pipe")
            .write_all(input.as_bytes())
            .expect("write stdin");
    }
    drop(child.stdin.take()); // EOF

    let out = child.wait_with_output().expect("wait savvy binary");
    (
        out.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

fn assert_ok(code: i32, stderr: &str) {
    assert_eq!(code, 0, "expected exit 0, stderr: {stderr}");
}

#[test]
fn doctor_reports_dry_run_and_voice_backends() {
    let (code, stdout, stderr) = run(&["doctor"], None);
    assert_ok(code, &stderr);
    assert!(stdout.contains("mode=dry-run"), "stdout: {stdout}");
    assert!(stdout.contains("savvy"), "stdout: {stdout}");
    assert!(
        stdout.contains("voice backends registered:"),
        "stdout: {stdout}"
    );
    // At least one backend line: "  - <id> [<kind>, <license>, on-device=<bool>]"
    let backend_lines = stdout
        .lines()
        .filter(|l| l.trim_start().starts_with("- ") && l.contains("on-device="))
        .count();
    assert!(backend_lines >= 1, "no voice backend lines in: {stdout}");
}

#[test]
fn parse_click_yields_verb_and_coords() {
    let (code, stdout, stderr) = run(&["parse", "click 10, 20"], None);
    assert_ok(code, &stderr);
    assert!(stdout.contains("verb: \"click\""), "stdout: {stdout}");
    assert!(stdout.contains("coords: [10, 20]"), "stdout: {stdout}");
}

#[test]
fn parse_prose_is_ignored() {
    let (code, stdout, stderr) = run(&["parse", "just some prose"], None);
    assert_ok(code, &stderr);
    assert!(stdout.contains("prose/unknown"), "stdout: {stdout}");
}

#[test]
fn demo_parse_streams_commands() {
    let (code, stdout, stderr) = run(&["demo", "parse"], None);
    assert_ok(code, &stderr);
    assert!(!stdout.trim().is_empty(), "demo parse produced no output");
    assert!(stdout.contains("cmd"), "stdout: {stdout}");
}

#[test]
fn demo_gate_blocks_sudo() {
    let (code, stdout, stderr) = run(&["demo", "gate"], None);
    assert_ok(code, &stderr);
    let sudo_line = stdout
        .lines()
        .find(|l| l.contains("sudo"))
        .unwrap_or_else(|| panic!("no sudo line in: {stdout}"));
    assert!(
        sudo_line.contains("Block"),
        "sudo line not blocked: {sudo_line}"
    );
    assert!(
        sudo_line.contains("hard rule: destructive shell command (rm)"),
        "sudo line missing hard-rule reason: {sudo_line}"
    );
}

#[test]
fn demo_receipt_chain_verifies() {
    let (code, stdout, stderr) = run(&["demo", "receipt"], None);
    assert_ok(code, &stderr);
    assert!(stdout.contains("chain ok"), "stdout: {stdout}");
}

#[test]
fn demo_unknown_exits_2_and_lists_kinds() {
    let (code, _stdout, stderr) = run(&["demo", "unknown"], None);
    assert_eq!(code, 2, "stderr: {stderr}");
    for kind in ["parse", "gate", "receipt", "replay"] {
        assert!(stderr.contains(kind), "stderr missing {kind}: {stderr}");
    }
}

#[test]
fn bench_reports_grammar_and_frame_diff() {
    let (code, stdout, stderr) = run(&["bench"], None);
    assert_ok(code, &stderr);
    assert!(stdout.contains("grammar parse"), "stdout: {stdout}");
    assert!(stdout.contains("frame diff"), "stdout: {stdout}");
}

#[test]
fn mcp_initialize_echoes_request_id() {
    let request = "{\"jsonrpc\":\"2.0\",\"id\":7,\"method\":\"initialize\",\"params\":{}}\n";
    let (code, stdout, stderr) = run(&["mcp"], Some(request));
    assert_ok(code, &stderr);
    assert!(stdout.contains("\"id\":7"), "stdout: {stdout}");
    assert!(
        stdout.contains("\"protocolVersion\""),
        "initialize result missing: {stdout}"
    );
}

#[test]
fn mcp_rejects_bad_json_and_spoofed_methods() {
    let input = concat!(
        "{not json\n",
        r#"{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"savvy_plan","arguments":{"intent":"\"initialize\" \"tools/list\""}}}"#,
        "\n",
        r#"{"jsonrpc":"2.0","id":3,"method":"initialize"}"#,
        "\n"
    );
    let (code, stdout, stderr) = run(&["mcp"], Some(input));
    assert_ok(code, &stderr);
    let lines: Vec<&str> = stdout.lines().collect();
    assert_eq!(lines.len(), 3, "stdout: {stdout}");
    assert!(lines[0].contains("\"code\":-32700"), "stdout: {stdout}");
    assert!(lines[0].contains("\"id\":null"), "stdout: {stdout}");
    assert!(
        lines[1].contains("dry-run plan for: \\\"initialize\\\" \\\"tools/list\\\""),
        "stdout: {stdout}"
    );
    assert!(!lines[1].contains("protocolVersion"), "stdout: {stdout}");
    assert!(lines[2].contains("\"protocolVersion\""), "stdout: {stdout}");
}

#[test]
fn unknown_subcommand_exits_2() {
    let (code, _stdout, stderr) = run(&["frobnicate"], None);
    assert_eq!(code, 2, "stderr: {stderr}");
    assert!(stderr.contains("unknown command"), "stderr: {stderr}");
}
