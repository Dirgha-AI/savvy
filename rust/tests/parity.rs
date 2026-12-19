//! Cross-core parity: the same TSV fixture used by tests/test_parity.py is
//! parsed by the Rust grammar. Zero dependencies: the TSV splitter and the
//! \t / \n unescaper are hand-rolled.

use std::fs;

use savvy::grammar::parse_line;

fn unescape(field: &str) -> String {
    let mut out = String::new();
    let mut chars = field.chars();
    while let Some(ch) = chars.next() {
        if ch == '\\' {
            match chars.next() {
                Some('t') => out.push('\t'),
                Some('n') => out.push('\n'),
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

fn element_ids(field: &str) -> Option<Vec<u32>> {
    if field == "-" {
        return None;
    }
    Some(
        field
            .split(',')
            .filter(|part| !part.trim().is_empty())
            .map(|part| part.trim().parse().expect("element id"))
            .collect(),
    )
}

fn coords(field: &str) -> Vec<i32> {
    if field == "-" {
        return Vec::new();
    }
    field
        .split(',')
        .map(|part| part.trim().parse().expect("coord"))
        .collect()
}

#[test]
fn rust_matches_fixture() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../tests/fixtures/parity.tsv");
    let data = fs::read_to_string(path).expect("read parity fixture");

    let mut rows = 0;
    for (index, raw) in data.lines().enumerate() {
        if index == 0 || raw.trim().is_empty() {
            continue; // header / blank
        }
        let fields: Vec<&str> = raw.split('\t').collect(); // tiny TSV splitter
        assert_eq!(fields.len(), 5, "row {}: {raw:?}", index + 1);

        let line = unescape(fields[0]);
        let table = element_ids(fields[1]);
        let parsed = parse_line(&line, table.as_deref());

        match fields[2] {
            "-" => assert!(
                parsed.is_none(),
                "row {}: expected unparseable, got {parsed:?} for {line:?}",
                index + 1
            ),
            verb => {
                let cmd = parsed.unwrap_or_else(|| {
                    panic!("row {}: expected a parse for {line:?}", index + 1)
                });
                assert_eq!(cmd.verb, verb, "row {}: verb for {line:?}", index + 1);
                assert_eq!(cmd.coords, coords(fields[3]), "row {}: coords for {line:?}", index + 1);
                let expected_id = if fields[4] == "-" {
                    None
                } else {
                    Some(fields[4].parse::<u32>().expect("element id"))
                };
                assert_eq!(cmd.element_id, expected_id, "row {}: element id for {line:?}", index + 1);
            }
        }
        rows += 1;
    }
    assert!(rows >= 40, "fixture rows: {rows}");
}
