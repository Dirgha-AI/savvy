//! Performance-budget regressions (generous, CI-safe budgets).
//!
//! These run in debug mode (`cargo test`), which is the slowest case, so the
//! budgets are deliberately loose: they catch accidental super-linear blowups
//! (e.g. a per-line re-scan of the whole buffer), not micro-regressions.
//! Timed sections are serialised with a mutex so the parallel test harness
//! cannot skew one measurement with another.
//! Every test prints its measured value; run with `--nocapture` to see them.

use std::hint::black_box;
use std::sync::{Mutex, MutexGuard};
use std::time::Instant;

use savvy::gate::{classify, Action};
use savvy::grammar::parse_line;
use savvy::perception::{changed_regions, Rect};
use savvy::providers::parse_provider;
use savvy::sha256::sha256;

/// Serialise the timed sections across the harness's parallel test threads.
static MEASURE: Mutex<()> = Mutex::new(());

fn measure_lock() -> MutexGuard<'static, ()> {
    // a panicking test poisons the lock; later tests should still measure
    MEASURE.lock().unwrap_or_else(|e| e.into_inner())
}

/// 1. Grammar: average parse cost per line over 10,000 lines.
#[test]
fn perf_grammar_parse_line() {
    const N: usize = 10_000;
    let line = "click 272 85";
    // warm up
    for _ in 0..100 {
        black_box(parse_line(black_box(line), None));
    }
    let _lock = measure_lock();
    let start = Instant::now();
    for _ in 0..N {
        black_box(parse_line(black_box(line), None));
    }
    let elapsed = start.elapsed();
    let avg_us = elapsed.as_secs_f64() * 1e6 / N as f64;
    println!("perf_grammar_parse_line: {N} lines in {elapsed:?} -> {avg_us:.2} us/line");
    assert!(avg_us < 200.0, "parse_line averaged {avg_us:.2} us/line, budget 200 us/line");
}

/// 2. Frame diff: 1920x1080 single-channel, block=64, one changed pixel,
///    averaged over 5 frames.
#[test]
fn perf_changed_regions_1080p() {
    const W: usize = 1920;
    const H: usize = 1080;
    const BLOCK: usize = 64;
    const FRAMES: usize = 5;
    let prev = vec![0u8; W * H];
    let mut cur = prev.clone();
    // one changed pixel, in the last full block (block origin 1856,960) so
    // every block gets compared before the diff finds it
    cur[960 * W + 1856] = 255;

    // warm up (also proves the diff finds exactly that block)
    let regions = changed_regions(&prev, &cur, W, H, BLOCK, &[]).unwrap();
    assert_eq!(regions, vec![(1856, 960)]);

    let _lock = measure_lock();
    let start = Instant::now();
    for _ in 0..FRAMES {
        let out = changed_regions(black_box(&prev), black_box(&cur), W, H, BLOCK, black_box(&[] as &[Rect]))
            .unwrap();
        black_box(out);
    }
    let elapsed = start.elapsed();
    let avg_ms = elapsed.as_secs_f64() * 1e3 / FRAMES as f64;
    println!("perf_changed_regions_1080p: {FRAMES} frames in {elapsed:?} -> {avg_ms:.2} ms/frame");
    assert!(avg_ms < 200.0, "changed_regions averaged {avg_ms:.2} ms/frame, budget 200 ms/frame");
}

/// 3. Gate: 100,000 classify calls on a benign action.
#[test]
fn perf_gate_classify() {
    const N: usize = 100_000;
    let action = Action::new("click", "click 272 85");
    // warm up
    for _ in 0..1_000 {
        black_box(classify(black_box(&action)));
    }
    let _lock = measure_lock();
    let start = Instant::now();
    for _ in 0..N {
        black_box(classify(black_box(&action)));
    }
    let elapsed = start.elapsed();
    let ns_op = elapsed.as_secs_f64() * 1e9 / N as f64;
    println!("perf_gate_classify: {N} calls in {elapsed:?} -> {ns_op:.1} ns/op");
    assert!(elapsed.as_secs_f64() < 20.0, "100k classify calls took {elapsed:?}, budget 20 s (generous: shared CI host)");
}

/// 4. Provider spec parse: 100,000 `vendor:model` parses.
#[test]
fn perf_parse_provider() {
    const N: usize = 100_000;
    let spec = "openrouter:anthropic/claude-haiku-5.5";
    // warm up
    for _ in 0..1_000 {
        black_box(parse_provider(black_box(spec)).unwrap());
    }
    let _lock = measure_lock();
    let start = Instant::now();
    for _ in 0..N {
        black_box(parse_provider(black_box(spec)).unwrap());
    }
    let elapsed = start.elapsed();
    let ns_op = elapsed.as_secs_f64() * 1e9 / N as f64;
    println!("perf_parse_provider: {N} parses in {elapsed:?} -> {ns_op:.1} ns/op");
    assert!(elapsed.as_secs_f64() < 5.0, "100k parse_provider calls took {elapsed:?}, budget 5 s");
}

/// 5. SHA-256: hash a 10 MB buffer (one-shot API).
///
/// The 1 s budget is the release-mode target. Unoptimised debug builds of the
/// pure-Rust rounds run ~30x slower (measured ~5 s / ~2 MB/s on the dev
/// laptop), so debug keeps the same workload and a documented 15 s floor.
#[test]
fn perf_sha256_10mb() {
    const MB: usize = 10;
    let buf: Vec<u8> = (0..MB * 1024 * 1024).map(|i| (i % 251) as u8).collect();
    let budget_s: f64 = if cfg!(debug_assertions) { 15.0 } else { 1.0 };
    let _lock = measure_lock();
    let start = Instant::now();
    let digest = sha256(black_box(&buf));
    let elapsed = start.elapsed();
    black_box(digest);
    let mbps = MB as f64 / elapsed.as_secs_f64();
    println!("perf_sha256_10mb: {MB} MB in {elapsed:?} -> {mbps:.1} MB/s (budget {budget_s:.0} s)");
    assert!(elapsed.as_secs_f64() < budget_s, "10 MB SHA-256 took {elapsed:?}, budget {budget_s:.0} s");
}
