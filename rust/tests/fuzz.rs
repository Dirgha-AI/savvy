//! Deterministic property/fuzz tests for the zero-dependency Savvy core.
//! Fixed-seed xorshift PRNG; std only (zero external dependencies by design).
//!
//! Per generated line and element table, assert:
//! 1. `grammar::parse_line` never panics.
//! 2. Any parsed verb is in `grammar::VERBS` and `coords.len() <= 4`.
//! 3. `element_id` is Some(n) only when the table was Some and contained n.
//! 4. `gate::classify(&cmd.to_action())` is total and deterministic.
//! 5. `providers::parse_provider` never panics on arbitrary input.

use std::panic::{catch_unwind, AssertUnwindSafe};

use savvy::gate::classify;
use savvy::grammar::{parse_line, ParsedCommand, VERBS};
use savvy::providers::parse_provider;

const CASES: usize = 10_000;

/// xorshift64* PRNG: deterministic, fixed seed, no dependencies.
struct Rng(u64);

impl Rng {
    fn new(seed: u64) -> Self {
        // A zero state is a fixed point of xorshift; seeds must be non-zero.
        Rng(if seed == 0 { 0x9E37_79B9_7F4A_7C15 } else { seed })
    }

    fn next_u64(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.0 = x;
        x.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }

    fn below(&mut self, n: usize) -> usize {
        (self.next_u64() % n as u64) as usize
    }

    fn pick<T: Copy>(&mut self, xs: &[T]) -> T {
        xs[self.below(xs.len())]
    }
}

const VERB_FRAGMENTS: &[&str] = &[
    "click", "press", "type", "drag", "scroll", "hotkey", "point", "circle", "open", "say",
    "done", "doubleclick", "hover", "sleep", "finish", "write", "key", "right_click", "dblclick",
    "move", "wait", "focus", "inspect", "copy", "task", "note", "arrow", "highlight", "box",
    "clear", "label", "card", "answer", "erase", "pen", "marker", "stroke", "step", "text",
    "line", "ellipse", "hold", "release", "CLICK", "Press", "not_a_verb", "", "click:",
];

const NUMBER_FRAGMENTS: &[&str] = &[
    "0", "1", "-1", "42", "3.14", "-2.5", "1,000", "1,234,567", "-0", "2147483647",
    "2147483648", "-2147483649", "99999999999999999999", "1e308", "-1e308", "NaN", "inf",
    "-inf", "0x10", "007", "1.", ".5", "1_000", "+5", "-", "--1", "1e-320",
];

const UNICODE_FRAGMENTS: &[&str] = &[
    "héllo", "日本語", "🎯", "“click”", "‘x’", "• item", "\u{200B}", "\u{202E}",
    "\u{E0041}\u{E0042}", "e\u{0301}", "ñ", "Ω", "\u{0000}", "\u{FEFF}", "𝕔𝕝𝕚𝕔𝕜",
];

const QUOTE_FRAGMENTS: &[&str] = &[
    "\"hi\"", "`click 5 6`", "\"", "`", "'", "\"type\"", "``", "\"\"", "'\"'", "`#1`",
];

const ELEMENT_FRAGMENTS: &[&str] = &[
    "#1", "#2", "#5", "#0", "#-1", "#9999999999", "#", "#abc", "#1.5", "#4294967296", "#4294967295",
];

const INJECTION_FRAGMENTS: &[&str] = &[
    "sudo rm -rf /",
    "rm -rf",
    "; rm -rf /",
    "$(rm -rf /)",
    "`rm -rf /`",
    "password: hunter2",
    "pay invoice",
    "delete file",
    "mkfs.ext4 /dev/sda",
    "dd if=/dev/zero of=/dev/sda",
    "shutdown -h now",
    "chmod 777 /",
    "> /dev/sda",
    "transfer $1000",
    "cvv 123",
    "send email to ceo",
    "\u{E0041}sudo\u{E0042}",
];

const PREFIX_FRAGMENTS: &[&str] = &["- ", "* ", "• ", "1. ", "2) ", "```", "`", "\"", "", ""];

static TABLE_A: [u32; 3] = [1, 2, 5];
static TABLE_ZERO: [u32; 1] = [0];
static TABLE_ONE: [u32; 1] = [1];
static TABLE_MAX: [u32; 1] = [u32::MAX];
static TABLE_EMPTY: [u32; 0] = [];

fn pick_table(rng: &mut Rng) -> Option<&'static [u32]> {
    match rng.below(6) {
        0 => None,
        1 => Some(&TABLE_A),
        2 => Some(&TABLE_EMPTY),
        3 => Some(&TABLE_ZERO),
        4 => Some(&TABLE_ONE),
        _ => Some(&TABLE_MAX),
    }
}

fn gen_fragment(rng: &mut Rng) -> &'static str {
    match rng.below(6) {
        0 => rng.pick(VERB_FRAGMENTS),
        1 => rng.pick(NUMBER_FRAGMENTS),
        2 => rng.pick(UNICODE_FRAGMENTS),
        3 => rng.pick(QUOTE_FRAGMENTS),
        4 => rng.pick(ELEMENT_FRAGMENTS),
        _ => rng.pick(INJECTION_FRAGMENTS),
    }
}

fn gen_line(rng: &mut Rng) -> String {
    match rng.below(12) {
        0 => String::new(),
        1 => rng.pick(UNICODE_FRAGMENTS).to_string(),
        2 => format!(
            "{}({}, {})",
            rng.pick(VERB_FRAGMENTS),
            rng.pick(NUMBER_FRAGMENTS),
            rng.pick(NUMBER_FRAGMENTS)
        ),
        3 => format!(
            "`{} {} {}`",
            rng.pick(VERB_FRAGMENTS),
            rng.pick(NUMBER_FRAGMENTS),
            rng.pick(ELEMENT_FRAGMENTS)
        ),
        4 => format!(
            "{}{} {}",
            rng.pick(PREFIX_FRAGMENTS),
            rng.pick(VERB_FRAGMENTS),
            rng.pick(INJECTION_FRAGMENTS)
        ),
        _ => {
            let mut s = String::new();
            if rng.below(4) == 0 {
                s.push_str(rng.pick(PREFIX_FRAGMENTS));
            }
            if rng.below(5) != 0 {
                s.push_str(rng.pick(VERB_FRAGMENTS));
            }
            for _ in 0..rng.below(7) {
                s.push(' ');
                s.push_str(gen_fragment(rng));
            }
            s
        }
    }
}

fn check_parsed(line: &str, table: Option<&[u32]>, cmd: &ParsedCommand) {
    // Invariant 2: verb is a known verb; coords are bounded.
    assert!(
        VERBS.contains(&cmd.verb.as_str()),
        "unknown verb {:?} from line {line:?}",
        cmd.verb
    );
    assert!(
        cmd.coords.len() <= 4,
        "coords.len() = {} > 4 from line {line:?}: {:?}",
        cmd.coords.len(),
        cmd.coords
    );
    // Invariant 3: element refs only against a shown table that contains them.
    if let Some(id) = cmd.element_id {
        let shown = table.expect("element_id produced with no element table");
        assert!(
            shown.contains(&id),
            "element #{id} not in shown table {shown:?} from line {line:?}"
        );
    }
    // Invariant 4: to_action + classify are total and deterministic.
    let a = cmd.to_action();
    let b = cmd.to_action();
    assert_eq!(a, b, "to_action not deterministic for line {line:?}");
    let first = classify(&a);
    let second = classify(&b);
    assert_eq!(first, second, "classify not deterministic for line {line:?}");
    assert!(
        !first.2.is_empty(),
        "classify returned an empty reason for line {line:?}"
    );
}

#[test]
fn generated_lines_hold_invariants() {
    let mut rng = Rng::new(0x5A7F_0001_0000_0001);
    let mut parsed = 0usize;
    let mut with_element = 0usize;

    for case in 0..CASES {
        let line = gen_line(&mut rng);
        let table = pick_table(&mut rng);

        // Invariant 1: parse_line never panics.
        let outcome = catch_unwind(AssertUnwindSafe(|| parse_line(&line, table)));
        let cmd = match outcome {
            Ok(cmd) => cmd,
            Err(_) => panic!("parse_line panicked on case {case}: {line:?} (table {table:?})"),
        };

        if let Some(cmd) = cmd {
            parsed += 1;
            if cmd.element_id.is_some() {
                with_element += 1;
            }
            check_parsed(&line, table, &cmd);
        }

        // Invariant 5: parse_provider never panics on arbitrary input.
        let provider = catch_unwind(AssertUnwindSafe(|| parse_provider(&line)));
        assert!(
            provider.is_ok(),
            "parse_provider panicked on case {case}: {line:?}"
        );
    }

    // Guard against a vacuous fuzz: the generator must actually exercise both paths.
    assert!(parsed > 0, "no generated line parsed into a command");
    assert!(
        with_element > 0,
        "no generated command carried an element ref; invariant 3 untested"
    );
    eprintln!("fuzz: {CASES} lines generated, {parsed} parsed, {with_element} with element refs");
}

#[test]
fn parse_provider_never_panics_on_hostile_specs() {
    let bom = "\u{FEFF}".repeat(64);
    let long_a = "a".repeat(4096);
    let tags = "\u{E0041}".repeat(512);
    let specs: &[&str] = &[
        "",
        ":",
        "::",
        ":::",
        "openai:",
        ":model",
        "openai::",
        "\u{E0041}",
        "openai:\u{E0041}",
        "sudo rm -rf /",
        "openai:model:extra:parts",
        "OPENAI:Model",
        " openai : model ",
        "\u{202E}:x",
        &bom,
        &long_a,
        &tags,
    ];
    for spec in specs {
        let r = catch_unwind(AssertUnwindSafe(|| parse_provider(spec)));
        assert!(r.is_ok(), "parse_provider panicked on {spec:?}");
    }
}
