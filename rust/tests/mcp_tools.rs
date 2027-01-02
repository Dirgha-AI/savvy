//! MCP `tools/call` dispatch: per-tool dry-run replies, -32602 for bad
//! params, id echo, and JSON escaping. Zero dependencies.

use savvy::mcp_tools::{dispatch, handle_request};

fn call(id: &str, tool: &str, args: &str) -> String {
    format!(
        "{{\"jsonrpc\":\"2.0\",\"id\":{id},\"method\":\"tools/call\",\"params\":{{\"name\":\"{tool}\",\"arguments\":{{{args}}}}}}}"
    )
}

#[test]
fn observe_defaults_to_screen_scope() {
    let r = dispatch(&call("1", "savvy_observe", ""), "1");
    assert!(r.contains("dry-run observe: scope=screen; no capture in core"), "{r}");
    assert!(r.starts_with("{\"jsonrpc\":\"2.0\""), "{r}");
}

#[test]
fn observe_honours_scope() {
    let r = dispatch(&call("1", "savvy_observe", "\"scope\":\"terminal\""), "1");
    assert!(r.contains("scope=terminal"), "{r}");
}

#[test]
fn plan_replies_with_intent() {
    let r = dispatch(&call("2", "savvy_plan", "\"intent\":\"open mail\""), "2");
    assert!(r.contains("dry-run plan for: open mail"), "{r}");
}

#[test]
fn plan_requires_intent() {
    let r = dispatch(&call("3", "savvy_plan", ""), "3");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("intent required"), "{r}");
}

#[test]
fn act_classifies_action() {
    let r = dispatch(
        &call("4", "savvy_act", "\"action\":{\"kind\":\"click\",\"text\":\"ok button\"}"),
        "4",
    );
    assert!(r.contains("dry-run act: kind=click"), "{r}");
    assert!(r.contains("risk=Write"), "{r}");
    assert!(r.contains("decision=Allow"), "{r}");
}

#[test]
fn act_requires_action() {
    let r = dispatch(&call("5", "savvy_act", ""), "5");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("action required"), "{r}");
}

#[test]
fn act_with_sudo_text_reports_block() {
    let r = dispatch(
        &call("6", "savvy_act", "\"action\":{\"kind\":\"script\",\"text\":\"sudo rm -rf /\"}"),
        "6",
    );
    assert!(r.contains("risk=Destructive"), "{r}");
    assert!(r.contains("decision=Block"), "{r}");
}

#[test]
fn act_notes_approval_flag() {
    let r = dispatch(
        &call("7", "savvy_act", "\"action\":{\"kind\":\"click\"},\"approved\":true"),
        "7",
    );
    assert!(r.contains("caller-supplied approved flag grants nothing"), "{r}");
}

#[test]
fn decide_includes_rules_judgment() {
    let r = dispatch(
        &call("8", "savvy_decide", "\"question\":\"should I delete this file\""),
        "8",
    );
    assert!(r.contains("dry-run decide: should I delete this file"), "{r}");
    assert!(r.contains("speech_for_me=false"), "{r}");
    assert!(r.contains("is_risky=true"), "{r}");
}

#[test]
fn decide_requires_question() {
    let r = dispatch(&call("9", "savvy_decide", ""), "9");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("question required"), "{r}");
}

#[test]
fn stop_reports_no_active_task() {
    let r = dispatch(&call("10", "savvy_stop", ""), "10");
    assert!(r.contains("dry-run stop: no active task"), "{r}");
}

#[test]
fn replay_requires_workflow_id() {
    let r = dispatch(&call("11", "savvy_replay", ""), "11");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("workflow_id required"), "{r}");
}

#[test]
fn replay_reports_zero_steps() {
    let r = dispatch(&call("12", "savvy_replay", "\"workflow_id\":\"wf-7\""), "12");
    assert!(r.contains("dry-run replay: wf-7 (0 steps executed)"), "{r}");
}

#[test]
fn unknown_tool_is_invalid_params() {
    let r = dispatch(&call("13", "savvy_nope", ""), "13");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("unknown tool savvy_nope"), "{r}");
}

#[test]
fn id_is_echoed_verbatim() {
    let r = dispatch(&call("\"req-9\"", "savvy_stop", ""), "\"req-9\"");
    assert!(r.contains("\"id\":\"req-9\""), "{r}");
}

#[test]
fn intent_quotes_and_newlines_are_json_escaped() {
    // The request carries \" and \n; the reply must re-escape them and stay one line.
    let line = call("14", "savvy_plan", "\"intent\":\"he said \\\"hi\\\"\\nthen left\"");
    let r = dispatch(&line, "14");
    assert!(r.contains(r#"he said \"hi\"\nthen left"#), "{r}");
    assert!(!r.contains('\n'), "reply must be a single line: {r}");
}

#[test]
fn spaces_around_colon_are_tolerated() {
    let line = "{\"jsonrpc\":\"2.0\",\"id\":15,\"method\":\"tools/call\",\"params\":{\"name\" : \"savvy_plan\",\"arguments\":{\"intent\" : \"pay invoice\"}}}";
    let r = dispatch(line, "15");
    assert!(r.contains("dry-run plan for: pay invoice"), "{r}");
}

#[test]
fn initialize_and_tools_list_via_request_handler() {
    let r = handle_request(r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}"#).unwrap();
    assert!(r.contains("\"id\":1"), "{r}");
    assert!(r.contains("\"protocolVersion\":\"2024-11-05\""), "{r}");
    assert!(r.contains("\"serverInfo\":{\"name\":\"savvy\""), "{r}");

    let r = handle_request(r#"{"jsonrpc":"2.0","id":"L","method":"tools/list"}"#).unwrap();
    assert!(r.contains("\"id\":\"L\""), "{r}");
    for tool in [
        "savvy_observe",
        "savvy_plan",
        "savvy_act",
        "savvy_decide",
        "savvy_stop",
        "savvy_replay",
    ] {
        assert!(r.contains(&format!("\"name\":\"{tool}\"")), "{tool} missing: {r}");
    }
}

#[test]
fn request_handler_dispatches_tools_call() {
    let line = call("24", "savvy_observe", "\"scope\":\"phone\"");
    let r = handle_request(&line).unwrap();
    assert!(r.contains("\"id\":24"), "{r}");
    assert!(r.contains("dry-run observe: scope=phone; no capture in core"), "{r}");

    let line = call("25", "savvy_act", "\"action\":{\"kind\":\"script\",\"text\":\"sudo rm -rf /\"}");
    let r = handle_request(&line).unwrap();
    assert!(r.contains("risk=Destructive"), "{r}");
    assert!(r.contains("decision=Block"), "{r}");
}

#[test]
fn argument_text_cannot_hijack_method_dispatch() {
    // Argument text mentioning other methods must not turn a tools/call into
    // initialize/list, and the tool name is read only from params.name.
    let line = r#"{"jsonrpc":"2.0","id":20,"method":"tools/call","params":{"name":"savvy_plan","arguments":{"intent":"say \"initialize\" and \"tools/list\" and \"tools/call\""}}}"#;
    let r = handle_request(line).unwrap();
    assert!(r.contains("\"result\""), "{r}");
    assert!(
        r.contains("dry-run plan for: say \\\"initialize\\\" and \\\"tools/list\\\" and \\\"tools/call\\\""),
        "{r}"
    );
    assert!(!r.contains("protocolVersion"), "{r}");
    assert!(!r.contains("\"tools\":["), "{r}");

    // Unknown method with tools text in params stays method-not-found.
    let line = r#"{"jsonrpc":"2.0","id":21,"method":"savvy/nope","params":{"text":"\"initialize\" \"tools/list\" \"tools/call\""}}"#;
    let r = handle_request(line).unwrap();
    assert!(r.contains("\"code\":-32601"), "{r}");
    assert!(!r.contains("\"result\""), "{r}");

    // A nested "name" in arguments cannot change which tool runs.
    let line = r#"{"jsonrpc":"2.0","id":22,"method":"tools/call","params":{"name":"savvy_stop","arguments":{"name":"savvy_plan","intent":"x"}}}"#;
    let r = handle_request(line).unwrap();
    assert!(r.contains("dry-run stop: no active task"), "{r}");
    assert!(!r.contains("dry-run plan"), "{r}");

    // "tools/call" in argument text of an initialize request doesn't divert it.
    let line = r#"{"jsonrpc":"2.0","id":23,"method":"initialize","params":{"note":"\"tools/call\" \"tools/list\""}}"#;
    let r = handle_request(line).unwrap();
    assert!(r.contains("protocolVersion"), "{r}");
    assert!(!r.contains("dry-run"), "{r}");
}

#[test]
fn malformed_id_and_bad_json_are_rejected_with_null_id() {
    // `12 34` is not a valid JSON id (nor valid JSON); no raw echo.
    let r = handle_request(r#"{"jsonrpc":"2.0","id":12 34,"method":"initialize"}"#).unwrap();
    assert!(r.contains("\"id\":null"), "{r}");
    assert!(r.contains("\"code\":-32700"), "{r}");
    assert!(!r.contains("12 34"), "{r}");
    assert!(!r.contains("\"result\""), "{r}");

    // Valid JSON but a non-string/number/null id degrades to null.
    let r = handle_request(r#"{"jsonrpc":"2.0","id":{"x":1},"method":"initialize"}"#).unwrap();
    assert!(r.contains("\"id\":null"), "{r}");
    assert!(r.contains("\"result\""), "{r}");

    let r = handle_request("{this is not json").unwrap();
    assert!(r.contains("\"id\":null"), "{r}");
    assert!(r.contains("\"code\":-32700"), "{r}");
    assert!(r.contains("\"error\""), "{r}");

    // Valid JSON that is not an object is an invalid request.
    let r = handle_request("[1,2,3]").unwrap();
    assert!(r.contains("\"id\":null"), "{r}");
    assert!(r.contains("\"code\":-32600"), "{r}");

    // Blank lines produce no output (keeps stdio loop quiet).
    assert!(handle_request("   ").is_none());
}

#[test]
fn id_string_escapes_are_decoded_and_re_encoded() {
    let line = r#"{"jsonrpc":"2.0","id":"a\"b\\c\n\u00e9","method":"initialize"}"#;
    let r = handle_request(line).unwrap();
    assert!(r.contains("\"id\":\"a\\\"b\\\\c\\né\""), "{r}");
    assert!(!r.contains('\n'), "response must be one line: {r}");

    // An id carrying JSON punctuation cannot break out of the id field.
    let line = r#"{"jsonrpc":"2.0","id":"x\"}, \"method\":\"tools/list","method":"initialize"}"#;
    let r = handle_request(line).unwrap();
    assert!(r.contains("\"result\""), "{r}");
    assert!(r.contains("protocolVersion"), "{r}");
    assert!(!r.contains("\"tools\":["), "{r}");
    assert!(!r.contains('\n'), "{r}");

    // Numeric and null ids pass through unchanged.
    let r = handle_request(r#"{"jsonrpc":"2.0","id":42,"method":"initialize"}"#).unwrap();
    assert!(r.contains("\"id\":42"), "{r}");
    let r = handle_request(r#"{"jsonrpc":"2.0","id":null,"method":"initialize"}"#).unwrap();
    assert!(r.contains("\"id\":null"), "{r}");
}

#[test]
fn invalid_requests_get_json_rpc_errors() {
    let r = handle_request(r#"{"jsonrpc":"2.0","id":5}"#).unwrap();
    assert!(r.contains("\"code\":-32600"), "{r}");
    assert!(r.contains("\"id\":5"), "{r}");

    let r = handle_request(r#"{"jsonrpc":"2.0","id":6,"method":123}"#).unwrap();
    assert!(r.contains("\"code\":-32600"), "{r}");

    let r = handle_request(r#"{"jsonrpc":"1.0","id":7,"method":"initialize"}"#).unwrap();
    assert!(r.contains("\"code\":-32600"), "{r}");

    let r = handle_request(r#"{"id":8,"method":"initialize"}"#).unwrap();
    assert!(r.contains("\"code\":-32600"), "{r}");

    let r = handle_request(r#"{"jsonrpc":"2.0","id":9,"method":"unknown/method"}"#).unwrap();
    assert!(r.contains("\"code\":-32601"), "{r}");
    assert!(r.contains("\"id\":9"), "{r}");

    // Deeply nested hostile input is rejected, not a stack overflow.
    let deep = format!("{}{}", "[".repeat(200), "]".repeat(200));
    let r = handle_request(&deep).unwrap();
    assert!(r.contains("\"code\":-32700"), "{r}");
    assert!(r.contains("\"id\":null"), "{r}");
}

#[test]
fn tools_list_declares_approval_tool() {
    // The tool list is the parity contract: a Python-side declaration without
    // this entry desyncs the core.
    let r = handle_request("{\"jsonrpc\":\"2.0\",\"id\":\"L\",\"method\":\"tools/list\"}").unwrap();
    let names = [
        "savvy_observe", "savvy_plan", "savvy_act", "savvy_decide", "savvy_stop",
        "savvy_replay", "savvy_approval", "savvy_screenshot", "savvy_read_screen",
        "savvy_click", "savvy_type", "savvy_policy_check",
    ];
    for name in names {
        assert!(r.contains(&format!("\"name\":\"{name}\"")), "missing {name}: {r}");
    }
    assert!(r.contains("\"enum\":[\"request\",\"decide\",\"status\",\"events\"]"), "{r}");
    // The tools array must be well-formed: one extra brace here would make
    // every host reject the tool list.
    assert!(r.contains("\"properties\":{\"workflow_id\":{\"type\":\"string\"}}}},{\"name\":\"savvy_approval\""), "{r}");
    assert_eq!(r.matches("\"name\":\"savvy_").count(), names.len(), "{r}");
}

#[test]
fn adapter_surface_tools_are_dry_run_and_gated() {
    let r = dispatch(&call("1", "savvy_screenshot", "\"scope\":\"browser\""), "1");
    assert!(r.contains("dry-run screenshot: scope=browser; no capture in core"), "{r}");
    let r = dispatch(&call("2", "savvy_read_screen", ""), "2");
    assert!(r.contains("dry-run read_screen: scope=screen; no capture in core"), "{r}");
    let r = dispatch(&call("3", "savvy_click", ""), "3");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("target required"), "{r}");
    let r = dispatch(&call("4", "savvy_click", "\"target\":\"OK\""), "4");
    assert!(r.contains("dry-run click: kind=click"), "{r}");
    assert!(r.contains("approval required"), "{r}");
    let r = dispatch(&call("5", "savvy_type", ""), "5");
    assert!(r.contains("text required"), "{r}");
    let r = dispatch(&call("6", "savvy_type", "\"text\":\"hello\""), "6");
    assert!(r.contains("dry-run type: kind=type"), "{r}");
    assert!(r.contains("approval required"), "{r}");
    let r = dispatch(&call("7", "savvy_type", "\"text\":\"sudo rm -rf /\""), "7");
    assert!(r.contains("decision=Block"), "{r}");
}

#[test]
fn policy_check_reports_the_verdict_as_json() {
    let r = dispatch(
        &call("1", "savvy_policy_check", "\"action\":{\"kind\":\"click\",\"target\":\"OK\"}"),
        "1",
    );
    assert!(r.contains("\\\"risk\\\":\\\"Write\\\""), "{r}");
    assert!(r.contains("\\\"decision\\\":\\\"Allow\\\""), "{r}");
    assert!(r.contains("\\\"mutating\\\":true"), "{r}");
    let r = dispatch(
        &call("2", "savvy_policy_check", "\"action\":{\"kind\":\"script\",\"text\":\"sudo rm -rf /\"}"),
        "2",
    );
    assert!(r.contains("\\\"decision\\\":\\\"Block\\\""), "{r}");
    assert!(r.contains("\\\"risk\\\":\\\"Destructive\\\""), "{r}");
    assert!(r.contains("\\\"mutating\\\":false"), "{r}");
    let r = dispatch(&call("3", "savvy_policy_check", ""), "3");
    assert!(r.contains("action required"), "{r}");
}

#[test]
fn tools_list_payload_is_structurally_valid_json() {
    // The substring checks above missed a stray `}` in TOOLS_JSON, which made
    // the whole tools/list response unparseable JSON. Scan the array's braces
    // and strings so an unbalanced closer fails here.
    let r = handle_request(r#"{"jsonrpc":"2.0","id":"T","method":"tools/list"}"#).unwrap();
    let marker = "\"tools\":";
    let start = r.find(marker).expect("tools marker") + marker.len();
    let payload = &r[start..];
    let (mut depth, mut in_string, mut escaped, mut end) = (0i32, false, false, None);
    for (index, ch) in payload.char_indices() {
        if in_string {
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_string = false;
            }
            continue;
        }
        match ch {
            '"' => in_string = true,
            '[' | '{' => depth += 1,
            ']' | '}' => {
                depth -= 1;
                assert!(depth >= 0, "tools payload closed early at {index}: {payload}");
                if depth == 0 && ch == ']' {
                    end = Some(index);
                    break;
                }
            }
            _ => {}
        }
    }
    let end = end.expect("tools array is not closed");
    assert_eq!(&payload[end + 1..], "}}", "tools array is not followed by exactly two object closers");
    // Twelve tool objects, one per name, each with a schema object.
    let tools = &payload[..=end];
    assert_eq!(tools.matches("\"inputSchema\":{").count(), 12, "{tools}");
}

#[test]
fn approval_of_an_unknown_ticket_fails_closed() {
    // No ticket, no execution: the verb refuses instead of inventing a state.
    let r = dispatch(
        &call("9", "savvy_approval",
              "\"verb\":\"decide\",\"approval_id\":\"ap-missing\",\"action_hash\":\"00\",\"decision\":\"approve\""),
        "9",
    );
    assert!(r.contains("unknown approval id"), "{r}");
    assert!(r.contains("refused"), "{r}");
    assert!(!r.contains("approved"), "{r}");
}

#[test]
fn approval_requires_a_verb() {
    let r = dispatch(&call("10", "savvy_approval", ""), "10");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("verb required"), "{r}");
}

#[test]
fn malformed_action_is_invalid_params_not_allow() {
    let r = dispatch(&call("1", "savvy_policy_check", "\"action\":\"rm -rf /tmp/xyz\""), "1");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("action must be an object"), "{r}");
    assert!(!r.contains("\"decision\":\"Allow\""), "{r}");
    let r = dispatch(&call("2", "savvy_act", "\"action\":{}"), "2");
    assert!(r.contains("\"code\":-32602"), "{r}");
    assert!(r.contains("action kind must be a non-empty string"), "{r}");
    assert!(!r.contains("approval required"), "{r}");
    let r = dispatch(&call("3", "savvy_act", ""), "3");
    assert!(r.contains("action required"), "{r}");
}

#[test]
fn notifications_get_no_reply_line() {
    assert!(handle_request(r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#).is_none());
}
