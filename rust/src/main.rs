//! Savvy CLI (Rust core): doctor | parse | bench | replay | mcp.
//! Dry-run by default; MCP mode executes nothing (skeleton parity surface).

use savvy::devices::{read_capped_line, MCP_MAX_LINE};
use savvy::gate::{classify, Action};
use savvy::grammar::parse_line;
use savvy::mcp_tools::handle_request;
use savvy::perception::changed_regions;
use savvy::providers::parse_provider;
use savvy::receipts::verify;
use savvy::voice::REGISTRY;
use savvy::VERSION;
use std::io::Write;
use std::time::Instant;

pub mod demo;

fn doctor() {
    println!("savvy {VERSION} (rust core, zero deps)");
    println!("mode=dry-run (default; never clicks) stt=faster-whisper tts=gradium/phonon-31m-en decider=rules");
    println!("voice backends registered: {}", REGISTRY.len());
    for b in REGISTRY {
        println!("  - {} [{}, {}, on-device={}]", b.id, b.kind, b.license, b.on_device);
    }
    let sample = Action::new("script", "echo hello");
    println!("sample gate: {:?} -> {:?}", sample.text, classify(&sample));
    match parse_provider("openrouter:anthropic/claude-haiku-5.5") {
        Ok(r) => println!("sample provider: {}:{}", r.vendor, r.model),
        Err(e) => println!("provider parse error: {e}"),
    }
}

fn bench() {
    let line = "click 272 85";
    let t0 = Instant::now();
    for _ in 0..10_000 {
        std::hint::black_box(parse_line(line, None));
    }
    let parse_us = t0.elapsed().as_micros() as f64 / 10_000.0;

    let (w, h) = (1920usize, 1080usize);
    let prev = vec![0u8; w * h];
    let mut cur = prev.clone();
    cur[500 * w + 500] = 1;
    let t1 = Instant::now();
    let mut n = 0;
    for _ in 0..200 {
        n = changed_regions(&prev, &cur, w, h, 64, &[]).unwrap().len();
    }
    let diff_ms = t1.elapsed().as_secs_f64() * 1000.0 / 200.0;
    println!("grammar parse: {parse_us:.2} us/line (10k lines)");
    println!("frame diff 1920x1080 block=64: {diff_ms:.3} ms/frame, changed blocks={n} (200 frames)");
}

fn replay(path: &str) {
    match verify(path) {
        Ok(count) => {
            let text = std::fs::read_to_string(path).unwrap_or_default();
            let verified = text.matches("\"verified\":true").count();
            println!("receipts: {count} records, chain OK, verified actions: {verified}");
            println!("(replay compiler: savvy.receipts::compile_workflow keeps verified+executed steps only)");
        }
        Err(e) => println!("receipt verify FAILED: {e}"),
    }
}

fn mcp_stdio() {
    let stdin = std::io::stdin();
    let mut reader = stdin.lock();
    let mut out = std::io::stdout();
    loop {
        // Bounded read: an over-long line is drained and rejected, never
        // buffered whole (1 MiB cap).
        let Ok(Some((line, too_long))) = read_capped_line(&mut reader, MCP_MAX_LINE) else {
            break;
        };
        if too_long {
            let _ = writeln!(out, "{{\"jsonrpc\":\"2.0\",\"id\":null,\"error\":{{\"code\":-32600,\"message\":\"Invalid Request: line exceeds {MCP_MAX_LINE} bytes\"}}}}");
            let _ = out.flush();
            continue;
        }
        // Full JSON-RPC request parsing lives in the library so the method,
        // id and params are read structurally (never by substring).
        if let Some(response) = handle_request(&line) {
            let _ = writeln!(out, "{response}");
        }
        let _ = out.flush();
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    match args.get(1).map(|s| s.as_str()) {
        None | Some("doctor") => doctor(),
        Some("parse") => {
            let line = args.get(2).map(|s| s.as_str()).unwrap_or("click 10, 20");
            match parse_line(line, None) {
                Some(cmd) => println!("{cmd:?}"),
                None => println!("(prose/unknown — ignored by grammar)"),
            }
        }
        Some("bench") => bench(),
        Some("demo") => {
            let kind = args.get(2).map(|s| s.as_str()).unwrap_or("parse");
            match demo::run(kind) {
                Ok(transcript) => print!("{transcript}"),
                Err(e) => {
                    eprintln!("{e}");
                    std::process::exit(2);
                }
            }
        }
        Some("replay") => replay(args.get(2).map(|s| s.as_str()).unwrap_or("")),
        Some("mcp") => mcp_stdio(),
        Some(other) => {
            eprintln!("unknown command: {other} (doctor | parse \"<line>\" | bench | replay <receipts.jsonl> | mcp)");
            std::process::exit(2);
        }
    }
}
