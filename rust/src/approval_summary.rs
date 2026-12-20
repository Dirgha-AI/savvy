//! Human summaries for approval prompts: no secrets, one line, bounded.
//!
//! Mirrors `summarize` in `src/savvy/mcp_approval.py`, which is the reference.
//! Typed-input verbs never echo their text, and secret-looking text is
//! redacted with the same token families the Python gate matches, implemented
//! as substring scans because the core carries no regex dependency.
//!
//! A summary is allowed to be logged, so `summarize` must be safe on its own:
//! it never trusts the caller to have checked the text first.

/// Character cap for the text excerpt (Python `SUMMARY_EXCERPT_CHARS`).
pub const SUMMARY_EXCERPT_CHARS: usize = 80;

/// Verbs whose text is never echoed: typed content is the likeliest carrier of
/// a credential, and the ticket does not need it.
const OMITTED_TEXT_KINDS: &[&str] = &["type", "key"];

/// One-line human summary for an approval prompt.
pub fn summarize(kind: &str, text: &str, target: &str) -> String {
    let where_ = if target.trim().is_empty() {
        "the current screen".to_string()
    } else {
        target.trim().to_string()
    };
    let base = format!("{kind} on {where_}");
    if text.is_empty() {
        return base;
    }
    if OMITTED_TEXT_KINDS.contains(&kind) {
        return format!("{base} (text omitted)");
    }
    if secret_like(text) {
        return format!("{base} text=\"[redacted]\"");
    }
    let flat: String = text
        .chars()
        .map(|c| if (c as u32) < 0x20 || c == '\u{7f}' { ' ' } else { c })
        .collect();
    let mut excerpt: String = flat.chars().take(SUMMARY_EXCERPT_CHARS).collect();
    if flat.chars().count() > SUMMARY_EXCERPT_CHARS {
        excerpt.push_str("...");
    }
    format!("{base} text=\"{excerpt}\"")
}

/// True if the text looks like a literal secret (key, token, bearer value).
///
/// Broader than the gate's credential-word check on purpose: a summary that
/// redacts too much is safe, one that redacts too little is a leak.
pub fn secret_like(text: &str) -> bool {
    let low = text.to_lowercase();
    if low.contains("-----begin") && low.contains("private key-----") {
        return true;
    }
    let chars: Vec<char> = low.chars().collect();
    let run = |start: usize, ok: &dyn Fn(char) -> bool| -> usize {
        let mut n = 0;
        while start + n < chars.len() && ok(chars[start + n]) {
            n += 1;
        }
        n
    };
    let alnum = |c: char| c.is_ascii_alphanumeric();
    let tokenish = |c: char| c.is_ascii_alphanumeric() || c == '_' || c == '-';
    let dashed = |c: char| c.is_ascii_alphanumeric() || c == '-';

    for i in 0..chars.len() {
        // Cloud access-key ids: AKIA / ASIA + 16+ body characters.
        if (starts(&chars, i, "akia") || starts(&chars, i, "asia"))
            && run(i + 4, &alnum) >= 16
        {
            return true;
        }
        // VCS and chat provider tokens.
        for prefix in ["ghp_", "gho_", "ghu_", "ghs_", "ghr_"] {
            if starts(&chars, i, prefix) && run(i + 4, &alnum) >= 20 {
                return true;
            }
        }
        if starts(&chars, i, "github_pat_")
            && run(i + 11, &|c| c.is_ascii_alphanumeric() || c == '_') >= 20
        {
            return true;
        }
        for prefix in ["xoxb-", "xoxa-", "xoxp-", "xoxr-", "xoxs-"] {
            if starts(&chars, i, prefix) && run(i + prefix.len(), &dashed) >= 10 {
                return true;
            }
        }
        // `sk-`, `sk-live-`, `sk-test-`, `sk-proj-` API keys.
        if starts(&chars, i, "sk-") {
            let mut j = i + 3;
            for word in ["live", "test", "proj"] {
                if starts(&chars, j, word) {
                    j += 4;
                    break;
                }
            }
            if j < chars.len() && (chars[j] == '-' || chars[j] == '_') {
                j += 1;
            }
            if run(j, &tokenish) >= 12 {
                return true;
            }
        }
        if starts(&chars, i, "aiza") && run(i + 4, &alnum) >= 20 {
            return true;
        }
        // JWT: eyJ<8>.<8>.<4>
        if starts(&chars, i, "eyj") {
            let head = run(i + 3, &tokenish);
            if head >= 8 && chars.get(i + 3 + head) == Some(&'.') {
                let mid_start = i + 4 + head;
                let mid = run(mid_start, &tokenish);
                if mid >= 8
                    && chars.get(mid_start + mid) == Some(&'.')
                    && run(mid_start + mid + 1, &tokenish) >= 4
                {
                    return true;
                }
            }
        }
        // `Bearer <token>`.
        if starts(&chars, i, "bearer") {
            let mut j = i + 6;
            if j < chars.len() && chars[j].is_whitespace() {
                while j < chars.len() && chars[j].is_whitespace() {
                    j += 1;
                }
                if run(j, &|c| {
                    c.is_ascii_alphanumeric() || "._~+/-".contains(c)
                }) >= 12
                {
                    return true;
                }
            }
        }
        // name=value / name: value pairs.
        for name in [
            "aws_secret_access_key",
            "client_secret",
            "refresh_token",
            "access_token",
            "auth_token",
        ] {
            if starts(&chars, i, name) {
                let mut j = i + name.len();
                while j < chars.len() && chars[j].is_whitespace() {
                    j += 1;
                }
                if j < chars.len() && (chars[j] == ':' || chars[j] == '=') {
                    j += 1;
                    while j < chars.len() && chars[j].is_whitespace() {
                        j += 1;
                    }
                    if j < chars.len() && !chars[j].is_whitespace() {
                        return true;
                    }
                }
            }
        }
    }
    false
}

fn starts(chars: &[char], at: usize, prefix: &str) -> bool {
    let mut i = at;
    for wanted in prefix.chars() {
        if chars.get(i) != Some(&wanted) {
            return false;
        }
        i += 1;
    }
    true
}
