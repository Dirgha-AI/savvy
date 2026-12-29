//! Rust half of the paper's Rust-vs-Python latency/parity bench.
//!
//! Usage: paper_bench --gate <tsv> --grammar <tsv> --receipts-out <jsonl> --out <json>

use savvy::gate::{classify, Action, GateDecision, Risk};
use savvy::grammar::{parse_line, ParsedCommand};
use savvy::perception::changed_regions;
use savvy::receipts::{verify, ReceiptLog};
use savvy::sha256;
use savvy::verify::{Element, GeometryVerifier};
use std::env;
use std::fs;
use std::hint::black_box;
use std::time::Instant;

fn stats(mut xs: Vec<f64>) -> (f64, f64, f64, f64) {
    xs.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let n = xs.len();
    let median = if n % 2 == 1 {
        xs[n / 2]
    } else {
        (xs[n / 2 - 1] + xs[n / 2]) / 2.0
    };
    let idx = ((0.95 * n as f64).ceil() as usize)
        .saturating_sub(1)
        .min(n - 1);
    (median, xs[idx], xs[0], xs[n - 1])
}

fn round4(v: f64) -> f64 {
    (v * 10000.0).round() / 10000.0
}

fn json_str(s: &str) -> String {
    let mut out = String::from("\"");
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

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

fn stage_obj(unit: &str, s: &(f64, f64, f64, f64), n: usize) -> String {
    format!(
        "{{\"unit\":\"{}\",\"median\":{:.4},\"p95\":{:.4},\"n\":{},\"min\":{:.4},\"max\":{:.4}}}",
        unit,
        round4(s.0),
        round4(s.1),
        n,
        round4(s.2),
        round4(s.3)
    )
}

fn batch_us<F: FnMut(usize)>(items_len: usize, k: usize, b: usize, mut f: F) -> (f64, f64, f64, f64) {
    let mut samples = Vec::with_capacity(b);
    for _ in 0..b {
        let t0 = Instant::now();
        for j in 0..k {
            f(j % items_len);
        }
        let ns = t0.elapsed().as_nanos() as f64;
        samples.push(ns / k as f64 / 1000.0);
    }
    stats(samples)
}

fn ser_parsed(p: &Option<ParsedCommand>) -> String {
    match p {
        None => "NONE".to_string(),
        Some(c) => format!(
            "{}\u{1f}{}\u{1f}{}\u{1f}{}",
            c.verb,
            c.args.join("\u{1f}"),
            c.element_id
                .map(|x| x.to_string())
                .unwrap_or_else(|| "-".to_string()),
            c.coords
                .iter()
                .map(|x| x.to_string())
                .collect::<Vec<_>>()
                .join(",")
        ),
    }
}

fn main() {
    let args: Vec<String> = env::args().collect();
    let mut gate_path = String::new();
    let mut grammar_path = String::new();
    let mut receipts_out = String::new();
    let mut out_path = String::new();
    let mut dump_dir = String::new();
    let mut i = 1;
    while i + 1 < args.len() {
        match args[i].as_str() {
            "--gate" => gate_path = args[i + 1].clone(),
            "--grammar" => grammar_path = args[i + 1].clone(),
            "--receipts-out" => receipts_out = args[i + 1].clone(),
            "--out" => out_path = args[i + 1].clone(),
            "--dump" => dump_dir = args[i + 1].clone(),
            other => {
                eprintln!("unknown argument: {other}");
                std::process::exit(2);
            }
        }
        i += 2;
    }
    if gate_path.is_empty() || grammar_path.is_empty() || receipts_out.is_empty() || out_path.is_empty() {
        eprintln!("usage: paper_bench --gate <tsv> --grammar <tsv> --receipts-out <jsonl> --out <json>");
        std::process::exit(2);
    }

    // ---- load inputs ----
    let mut gate_rows: Vec<(String, String, String)> = Vec::new();
    for line in fs::read_to_string(&gate_path).unwrap().lines() {
        if line.is_empty() {
            continue;
        }
        let parts: Vec<&str> = line.splitn(3, '\t').collect();
        let k = unescape(parts.first().copied().unwrap_or(""));
        let t = unescape(parts.get(1).copied().unwrap_or(""));
        let g = unescape(parts.get(2).copied().unwrap_or(""));
        gate_rows.push((k, t, g));
    }

    let mut grammar_rows: Vec<(String, Option<Vec<u32>>)> = Vec::new();
    for line in fs::read_to_string(&grammar_path).unwrap().lines() {
        if line.is_empty() {
            continue;
        }
        let mut it = line.splitn(2, '\t');
        let raw = unescape(it.next().unwrap_or(""));
        let ids_raw = it.next().unwrap_or("");
        let ids = if ids_raw.is_empty() || ids_raw == "-" {
            None
        } else {
            Some(
                ids_raw
                    .split(',')
                    .filter(|s| !s.is_empty())
                    .map(|s| s.parse::<u32>().unwrap())
                    .collect::<Vec<u32>>(),
            )
        };
        grammar_rows.push((raw, ids));
    }

    // ---- parity pass ----
    let gate_actions: Vec<Action> = gate_rows
        .iter()
        .map(|(k, t, g)| Action {
            kind: k.clone(),
            text: t.clone(),
            target: g.clone(),
        })
        .collect();
    let gate_results: Vec<(Risk, GateDecision, String)> =
        gate_actions.iter().map(classify).collect();
    let gate_lines: Vec<String> = gate_rows
        .iter()
        .zip(gate_results.iter())
        .map(|((k, t, g), (risk, dec, reason))| {
            let r = match risk {
                Risk::Read => "read",
                Risk::Write => "write",
                Risk::Spend => "spend",
                Risk::Destructive => "destructive",
            };
            let d = match dec {
                GateDecision::Allow => "allow",
                GateDecision::Confirm => "confirm",
                GateDecision::Block => "block",
            };
            format!("{}\u{1e}{}\u{1e}{}\u{1e}{}\u{1e}{}\u{1e}{}", k, t, g, r, d, reason)
        })
        .collect();
    let gate_sha = sha256::hex(gate_lines.join("\n").as_bytes());
    let mut gate_counts = [0usize; 3];
    let mut gate_risks = [0usize; 4];
    for (risk, dec, _) in &gate_results {
        match dec {
            GateDecision::Allow => gate_counts[0] += 1,
            GateDecision::Confirm => gate_counts[1] += 1,
            GateDecision::Block => gate_counts[2] += 1,
        }
        match risk {
            Risk::Read => gate_risks[0] += 1,
            Risk::Write => gate_risks[1] += 1,
            Risk::Spend => gate_risks[2] += 1,
            Risk::Destructive => gate_risks[3] += 1,
        }
    }

    let parsed: Vec<Option<ParsedCommand>> = grammar_rows
        .iter()
        .map(|(raw, ids)| parse_line(raw, ids.as_deref()))
        .collect();
    let grammar_sha = sha256::hex(
        parsed
            .iter()
            .map(ser_parsed)
            .collect::<Vec<String>>()
            .join("\n")
            .as_bytes(),
    );
    let grammar_semantic: Vec<String> = parsed
        .iter()
        .map(|p| match p {
            None => "NONE".to_string(),
            Some(c) => format!(
                "{}\u{1f}{}\u{1f}{}",
                c.verb,
                c.element_id
                    .map(|x| x.to_string())
                    .unwrap_or_else(|| "-".to_string()),
                c.coords
                    .iter()
                    .map(|x| x.to_string())
                    .collect::<Vec<_>>()
                    .join(",")
            ),
        })
        .collect();
    let grammar_actions: Vec<String> = parsed
        .iter()
        .map(|p| match p {
            None => "NONE".to_string(),
            Some(c) => {
                let a = c.to_action();
                format!("{}\u{1f}{}\u{1f}{}", a.kind, a.text, a.target)
            }
        })
        .collect();
    let grammar_semantic_sha = sha256::hex(grammar_semantic.join("\n").as_bytes());
    let grammar_action_sha = sha256::hex(grammar_actions.join("\n").as_bytes());
    let grammar_parsed = parsed.iter().filter(|p| p.is_some()).count();
    let grammar_none = parsed.len() - grammar_parsed;

    let gate_results_json: Vec<String> = gate_results
        .iter()
        .map(|(risk, dec, reason)| {
            let r = match risk {
                Risk::Read => "read",
                Risk::Write => "write",
                Risk::Spend => "spend",
                Risk::Destructive => "destructive",
            };
            let d = match dec {
                GateDecision::Allow => "allow",
                GateDecision::Confirm => "confirm",
                GateDecision::Block => "block",
            };
            format!(
                "{{\"risk\":\"{}\",\"decision\":\"{}\",\"reason\":{}}}",
                r,
                d,
                json_str(reason)
            )
        })
        .collect();

    let element = Element {
        reference: Some(7),
        role: "button".into(),
        name: "Save".into(),
        bounds: Some((10.0, 20.0, 100.0, 50.0)),
        enabled: true,
    };
    let points: Vec<(f64, f64)> = vec![
        (60.0, 45.0),
        (110.0, 45.0),
        (113.0, 45.0),
        (116.0, 45.0),
        (122.0, 45.0),
        (123.0, 45.0),
        (20.0, 25.0),
        (10.0, 20.0),
    ];
    let verifier = GeometryVerifier::default();
    let verdicts: Vec<_> = points
        .iter()
        .map(|&(x, y)| verifier.verify(x, y, Some(&element)))
        .collect();
    let verify_results: Vec<String> = verdicts
        .iter()
        .map(|v| format!("{}:{:.4}", v.ok, v.confidence))
        .collect();
    let verify_sha = sha256::hex(verify_results.join("\n").as_bytes());

    if !dump_dir.is_empty() {
        fs::create_dir_all(&dump_dir).unwrap();
        let mut gate_dump = String::new();
        for line in &gate_lines {
            gate_dump.push_str(line);
            gate_dump.push('\u{0}');
        }
        fs::write(format!("{}/gate.ser", dump_dir), gate_dump).unwrap();
        let mut grammar_dump = String::new();
        for p in &parsed {
            grammar_dump.push_str(&ser_parsed(p));
            grammar_dump.push('\u{0}');
        }
        fs::write(format!("{}/grammar.ser", dump_dir), grammar_dump).unwrap();
    }

    // ---- timing ----
    let s_parse = batch_us(grammar_rows.len(), 500, 40, |idx| {
        let (raw, ids) = &grammar_rows[idx];
        black_box(parse_line(raw, ids.as_deref()));
    });
    let s_gate = batch_us(gate_actions.len(), 200, 40, |idx| {
        black_box(classify(&gate_actions[idx]));
    });
    let s_verify = batch_us(points.len(), 200, 40, |idx| {
        let (x, y) = points[idx];
        black_box(verifier.verify(x, y, Some(&element)));
    });

    let mut perceive_json = String::new();
    for (si, &(w, h)) in [(1280usize, 800usize), (1920usize, 1080usize)].iter().enumerate() {
        let prev = vec![0u8; w * h];
        let mut cur = prev.clone();
        cur[100 * w + 100] = 1;
        cur[300 * w + 200] = 2;
        cur[700 * w + 400] = 3;
        let blocks = changed_regions(&prev, &cur, w, h, 64, &[]).unwrap();
        let mut samples = Vec::new();
        for _ in 0..30 {
            let t0 = Instant::now();
            let r = changed_regions(&prev, &cur, w, h, 64, &[]).unwrap();
            let ns = t0.elapsed().as_nanos() as f64;
            black_box(&r);
            samples.push(ns / 1e6);
        }
        let s = stats(samples);
        if si > 0 {
            perceive_json.push(',');
        }
        perceive_json.push_str(&format!(
            "\"{}x{}\":{{\"unit\":\"ms\",\"median\":{:.4},\"p95\":{:.4},\"n\":{},\"min\":{:.4},\"max\":{:.4},\"changed_blocks\":{}}}",
            w,
            h,
            round4(s.0),
            round4(s.1),
            "30",
            round4(s.2),
            round4(s.3),
            blocks.len()
        ));
    }

    if std::path::Path::new(&receipts_out).exists() {
        fs::remove_file(&receipts_out).unwrap();
    }
    let mut log = ReceiptLog::open(&receipts_out).expect("open receipt log");
    let mut append_ms = Vec::new();
    for i in 0..200 {
        let payload = format!(
            "{{\"action\":\"click\",\"i\":{},\"risk\":\"write\",\"verified\":true}}",
            i
        );
        let t0 = Instant::now();
        let h = log.append("actuation", &payload).expect("append receipt");
        let ns = t0.elapsed().as_nanos() as f64;
        black_box(h);
        append_ms.push(ns / 1e6);
    }
    let s_append = stats(append_ms);
    let mut verify_ms = Vec::new();
    let mut verify_ok = true;
    for _ in 0..20 {
        let t0 = Instant::now();
        let r = verify(&receipts_out);
        let ns = t0.elapsed().as_nanos() as f64;
        verify_ms.push(ns / 1e6);
        verify_ok = verify_ok && r.is_ok();
    }
    let s_verify_chain = stats(verify_ms);

    let append_obj = stage_obj("ms", &s_append, 200);
    let verify_obj = stage_obj("ms", &s_verify_chain, 20);
    let parse_obj = stage_obj("us", &s_parse, 40);
    let gate_obj = stage_obj("us", &s_gate, 40);
    let verify_timing_obj = stage_obj("us", &s_verify, 40);

    let json = format!(
        concat!(
            "{{\n",
            "  \"language\": \"rust\",\n",
            "  \"inputs\": {{\"gate_rows\": {}, \"grammar_rows\": {}}},\n",
            "  \"iterations\": {{\"plan_parse\": {{\"k\": 500, \"b\": 40}}, \"gate_classify\": {{\"k\": 200, \"b\": 40}}, \"verify_geometry\": {{\"k\": 200, \"b\": 40}}, \"perceive_diff\": {{\"k\": 1, \"b\": 30}}}},\n",
            "  \"stages\": {{\n",
            "    \"plan_parse\": {},\n",
            "    \"gate_classify\": {},\n",
            "    \"verify_geometry\": {},\n",
            "    \"perceive_diff\": {{\"unit\": \"ms\", {}}},\n",
            "    \"receipt_append\": {},\n",
            "    \"receipt_verify\": {}\n",
            "  }},\n",
            "  \"parity\": {{\n",
            "    \"gate_sha256\": \"{}\",\n",
            "    \"gate_results\": [{}],\n",
            "    \"grammar_sha256\": \"{}\",\n",
            "    \"grammar_semantic_sha256\": \"{}\",\n",
            "    \"grammar_action_sha256\": \"{}\",\n",
            "    \"grammar_semantic\": [{}],\n",
            "    \"grammar_actions\": [{}],\n",
            "    \"verify_sha256\": \"{}\",\n",
            "    \"verify_results\": [{}],\n",
            "    \"gate_counts\": {{\"allow\": {}, \"confirm\": {}, \"block\": {}}},\n",
            "    \"gate_risks\": {{\"read\": {}, \"write\": {}, \"spend\": {}, \"destructive\": {}}},\n",
            "    \"grammar_parsed\": {},\n",
            "    \"grammar_none\": {}\n",
            "  }},\n",
            "  \"receipts\": {{\"records\": 200, \"verify_ok\": {}, \"verify_count\": 20, \"path\": \"{}\"}}\n",
            "}}\n"
        ),
        gate_rows.len(),
        grammar_rows.len(),
        parse_obj,
        gate_obj,
        verify_timing_obj,
        perceive_json,
        append_obj,
        verify_obj,
        gate_sha,
        gate_results_json.join(", "),
        grammar_sha,
        grammar_semantic_sha,
        grammar_action_sha,
        grammar_semantic
            .iter()
            .map(|s| json_str(s))
            .collect::<Vec<_>>()
            .join(", "),
        grammar_actions
            .iter()
            .map(|s| json_str(s))
            .collect::<Vec<_>>()
            .join(", "),
        verify_sha,
        verify_results
            .iter()
            .map(|s| format!("\"{}\"", s))
            .collect::<Vec<_>>()
            .join(", "),
        gate_counts[0],
        gate_counts[1],
        gate_counts[2],
        gate_risks[0],
        gate_risks[1],
        gate_risks[2],
        gate_risks[3],
        grammar_parsed,
        grammar_none,
        verify_ok,
        receipts_out
    );
    fs::write(&out_path, json).unwrap();
    println!(
        "{{\"out\": \"{}\", \"gate_sha256\": \"{}\", \"grammar_sha256\": \"{}\", \"verify_sha256\": \"{}\", \"receipts_ok\": {}}}",
        out_path, gate_sha, grammar_sha, verify_sha, verify_ok
    );
}
