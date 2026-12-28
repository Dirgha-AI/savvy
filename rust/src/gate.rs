//! Safety gate: hard rules, risk classes, actuation modes, credential block.
//! Implemented dependency-free: hard rules and credential matching use
//! substring checks, and each actuation mode allowlists its own verbs.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Risk {
    Read,
    Write,
    Spend,
    Destructive,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GateDecision {
    Allow,
    Confirm,
    Block,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Action {
    pub kind: String, // click | type | key | script | api | scroll | press ...
    pub text: String,
    pub target: String, // "element" for a11y-element actions, else ""
}

impl Action {
    pub fn new(kind: &str, text: &str) -> Self {
        Self { kind: kind.into(), text: text.into(), target: String::new() }
    }
    pub fn element(kind: &str, id: u32) -> Self {
        Self { kind: kind.into(), text: format!("#{id}"), target: "element".into() }
    }
}

const HARD_BLOCK: &[&str] = &["mkfs", "dd if=", "shutdown", "reboot", "poweroff", "chmod 777", "> /dev/sd", "> /dev/nvme", "> /dev/hd", "> /dev/vd", "remove-item", "diskpart"];
const WRAPPERS: &[&str] = &["env", "command", "nohup", "time", "nice", "xargs", "builtin", "exec", "sudo", "timeout"];
const WRAPPER_ARG_FLAGS: &[(&str, &[&str])] = &[
    ("env", &["--unset", "--chdir", "--split-string", "--block-signal", "--default-signal", "--ignore-signal"]),
    ("nice", &["--adjustment"]),
    ("xargs", &["--arg-file", "--delimiter", "--eof", "--replace", "--max-lines", "--max-args", "--max-procs", "--max-chars"]),
    ("timeout", &["--signal", "--kill-after"]),
    ("time", &["--format", "--output"]),
    ("exec", &[]),
    ("sudo", &["--auth-type", "--close-from", "--chdir", "--chroot", "--command-timeout", "--group", "--host", "--login-class", "--other-user", "--prompt", "--role", "--type", "--user"]),
];
const WRAPPER_SHORT_ARG_LETTERS: &[(&str, &str, &str)] = &[
    ("env", "u", "CS"), ("nice", "n", ""), ("xargs", "nsdail", "ILPE"),
    ("timeout", "sk", ""), ("time", "fo", ""), ("exec", "a", ""),
    ("sudo", "acghprtu", "CDRTU"),
];
const WRAPPER_POSITIONAL_SKIP: &[(&str, usize)] = &[("timeout", 1)];
const FIND_EXEC_FLAGS: &[&str] = &["-exec", "-execdir", "-ok", "-okdir"];
const FIND_EXEC_SEMI: &str = "__find_exec_semi__";
const SHELL_INTERPRETERS: &[&str] = &["sh", "bash", "zsh", "dash", "ksh", "fish", "cmd", "powershell", "pwsh"];
const KEY_KINDS: &[&str] = &["press", "key", "hold", "release"];
const KEY_NAMES: &[&str] = &[
    "add", "alt", "altleft", "altright", "apps", "backspace", "browserback",
    "browserfavorites", "browserforward", "browserhome", "browserrefresh",
    "browsersearch", "browserstop", "capslock", "clear", "command", "convert",
    "ctrl", "ctrlleft", "ctrlright", "decimal", "del", "delete", "divide", "down",
    "end", "enter", "esc", "escape", "execute", "final", "fn", "hanguel", "hangul",
    "hanja", "help", "home", "insert", "ins", "junja", "kana", "kanji",
    "launchapp1", "launchapp2", "launchmail", "launchmediaselect", "left", "menu",
    "modechange", "multiply", "nexttrack", "nonconvert", "numlock", "option",
    "optionleft", "optionright", "pagedown", "pageup", "pause", "pgdn", "pgup",
    "playpause", "prevtrack", "print", "printscreen", "prntscrn", "prtsc", "prtscr",
    "return", "right", "scrolllock", "select", "separator", "shift", "shiftleft",
    "shiftright", "sleep", "space", "stop", "subtract", "tab", "up", "volumeup",
    "volumedown", "volumemute", "win", "winleft", "winright", "yen",
];
const CREDENTIAL_WORDS: &[&str] = &[
    "password", "passcode", "passphrase", "otp", "one-time", "2fa code", "verification code",
    "security code", "backup code", "cvv", "cvc", "card number", "pin code", "seed phrase",
    "recovery phrase", "recovery seed", "private key", "api key", "access key", "secret key",
    "session cookie",
];
const CONFIRM_WORDS: &[&str] = &[
    "delete", "remove permanently", "send message", "send email", "pay", "purchase", "buy",
    "transfer", "wire", "checkout", "force quit", "empty trash", "force push", "drop table",
    "truncate table",
];
const SPEND_WORDS: &[&str] = &["pay", "purchase", "buy", "transfer", "wire", "charge", "checkout"];

fn normalise(text: &str) -> String {
    text.to_lowercase().split_whitespace().collect::<Vec<_>>().join(" ")
}

fn token_base(raw: &str) -> String {
    let token = raw
        .trim()
        .trim_matches(|c: char| matches!(c, '\'' | '"' | '(' | ')' | '{' | '}'))
        .to_lowercase();
    let token = token.replace(['\'', '"'], "");
    let last = token.rsplit(['/', '\\']).next().unwrap_or("");
    let mut base = if last.is_empty() { token.replace(['\\', '/'], "") } else { last.to_string() };
    if let Some(stripped) = base.strip_suffix(".exe") {
        base = stripped.to_string();
    }
    base
}

fn is_env_assignment(raw: &str) -> bool {
    let t = raw.trim_matches(|c: char| c == '\'' || c == '"');
    let Some((name, _)) = t.split_once('=') else {
        return false;
    };
    !name.is_empty()
        && name.chars().next().map(|c| c.is_ascii_alphabetic() || c == '_').unwrap_or(false)
        && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn wrapper_arg_flags(wrapper: &str) -> &'static [&'static str] {
    WRAPPER_ARG_FLAGS
        .iter()
        .find(|(k, _)| *k == wrapper)
        .map(|(_, v)| *v)
        .unwrap_or(&[])
}

fn wrapper_short_letters(wrapper: &str) -> (&'static str, &'static str) {
    WRAPPER_SHORT_ARG_LETTERS
        .iter()
        .find(|(k, _, _)| *k == wrapper)
        .map(|(_, l, u)| (*l, *u))
        .unwrap_or(("", ""))
}

fn wrapper_positional_skip(wrapper: &str) -> usize {
    WRAPPER_POSITIONAL_SKIP
        .iter()
        .find(|(k, _)| *k == wrapper)
        .map(|(_, v)| *v)
        .unwrap_or(0)
}

fn wrapper_flag_takes_arg(wrapper: &str, token: &str, orig_token: &str) -> bool {
    if token.starts_with("--") {
        if token.contains('=') {
            return false;
        }
        return wrapper_arg_flags(wrapper).contains(&token);
    }
    if !token.starts_with('-') || token == "-" {
        return false;
    }
    let source = if orig_token.starts_with('-') { orig_token } else { token };
    let (lower_letters, upper_letters) = wrapper_short_letters(wrapper);
    for ch in source[1..].chars() {
        if ch.is_lowercase() && lower_letters.contains(ch) {
            return true;
        }
        if ch.is_uppercase() && upper_letters.contains(ch) {
            return true;
        }
    }
    false
}

fn env_split_payload(parts: &[&str], idx: usize) -> Option<String> {
    let token = parts[idx];
    if let Some(rest) = token.strip_prefix("--split-string=") {
        let mut out = rest.to_string();
        for p in &parts[idx + 1..] {
            out.push(' ');
            out.push_str(p);
        }
        return Some(out);
    }
    if token == "--split-string" {
        return Some(parts[idx + 1..].join(" "));
    }
    if token.starts_with('-') && !token.starts_with("--") {
        if let Some(pos) = token[1..].find('s') {
            let rest = &token[1 + pos + 1..];
            let mut out = rest.to_string();
            for p in &parts[idx + 1..] {
                out.push(' ');
                out.push_str(p);
            }
            return Some(out.trim().to_string());
        }
    }
    None
}

fn is_inline_shell(base: &str, args: &[&str]) -> bool {
    SHELL_INTERPRETERS.contains(&base)
        && args.iter().any(|a| {
            *a == "/c"
                || *a == "/k"
                || (a.starts_with('-') && !a.starts_with("--") && a[1..].contains('c'))
        })
}

fn destructive_base_reason(base: &str, args: &[&str]) -> Option<String> {
    if matches!(
        base,
        "rm" | "del" | "erase" | "rmdir" | "rd" | "remove-item" | "diskpart" | "shred"
            | "wipe" | "shutdown" | "reboot" | "poweroff" | "halt"
    ) || base == "mkfs"
        || base.starts_with("mkfs.")
    {
        return Some(format!("hard rule: destructive shell command ({base})"));
    }
    if base == "format"
        && args.iter().any(|arg| {
            let t = arg.trim_matches(|c: char| c == '\'' || c == '"');
            t.len() == 2 && t.ends_with(':') && t.as_bytes()[0].is_ascii_alphabetic()
        })
    {
        return Some("hard rule: destructive shell command (format <drive>)".into());
    }
    if base == "dd" && args.iter().any(|arg| arg.starts_with("if=")) {
        return Some("hard rule: destructive shell command (dd if=)".into());
    }
    None
}

fn replace_find_semi(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::new();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '\\' {
            let mut j = i + 1;
            while j < chars.len() && chars[j] == ' ' {
                j += 1;
            }
            if j < chars.len() && chars[j] == ';' {
                out.push_str(&format!(" {FIND_EXEC_SEMI} "));
                i = j + 1;
                continue;
            }
        }
        if chars[i] == '\'' || chars[i] == '"' {
            let quote = chars[i];
            let mut j = i + 1;
            while j < chars.len() && chars[j] == ' ' {
                j += 1;
            }
            if j < chars.len() && chars[j] == ';' {
                let mut k = j + 1;
                while k < chars.len() && chars[k] == ' ' {
                    k += 1;
                }
                if k < chars.len() && chars[k] == quote {
                    out.push_str(&format!(" {FIND_EXEC_SEMI} "));
                    i = k + 1;
                    continue;
                }
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

fn find_exec_command<'a>(args: &[&'a str]) -> (Vec<&'a str>, usize) {
    let mut cmd = Vec::new();
    let mut idx = 0;
    while idx < args.len() && args[idx] != FIND_EXEC_SEMI && args[idx] != "+" {
        cmd.push(args[idx]);
        idx += 1;
    }
    (cmd, idx)
}

fn command_reason(parts: &[&str], idx: usize, orig_parts: Option<&[&str]>) -> Option<String> {
    let base = token_base(parts[idx]);
    if base.is_empty() {
        return None;
    }
    let args = &parts[idx + 1..];
    if let Some(reason) = destructive_base_reason(&base, args) {
        return Some(reason);
    }
    if is_inline_shell(&base, args) {
        return Some("hard rule: inline shell command blocked".into());
    }
    if base == "find" {
        let orig_args = match orig_parts {
            Some(o) if o.len() == parts.len() => Some(&o[idx + 1..]),
            _ => None,
        };
        return find_hard_reason(args, orig_args);
    }
    None
}

fn wrapper_reason(parts: &[&str], idx: usize, orig_parts: Option<&[&str]>) -> Option<String> {
    let base = token_base(parts[idx]);
    let wrapper = WRAPPERS
        .iter()
        .find(|w| **w == base.as_str())
        .copied()
        .unwrap_or("");
    let mut positional_skip = wrapper_positional_skip(wrapper);
    let mut i = idx + 1;
    while i < parts.len() {
        let raw = parts[i];
        let orig = orig_parts.and_then(|o| o.get(i)).copied().unwrap_or(raw);
        if is_env_assignment(raw) {
            i += 1;
            continue;
        }
        if raw.starts_with('-') && raw != "-" {
            if wrapper == "env" {
                if let Some(payload) = env_split_payload(parts, i) {
                    return destructive_shell(&payload);
                }
            }
            if wrapper_flag_takes_arg(wrapper, raw, orig) && i + 1 < parts.len() {
                let nxt = parts[i + 1];
                if !nxt.starts_with('-') && command_reason(parts, i + 1, None).is_none() {
                    i += 2;
                    continue;
                }
            }
            i += 1;
            continue;
        }
        if positional_skip > 0 && command_reason(parts, i, None).is_none() {
            positional_skip -= 1;
            i += 1;
            continue;
        }
        if WRAPPERS.contains(&token_base(raw).as_str()) {
            return wrapper_reason(parts, i, orig_parts);
        }
        return command_reason(parts, i, orig_parts);
    }
    None
}

fn exec_command_reason(cmd: &[&str], orig_cmd: Option<&[&str]>) -> Option<String> {
    let mut idx = 0;
    while idx < cmd.len() {
        let raw = cmd[idx];
        if is_env_assignment(raw) {
            idx += 1;
            continue;
        }
        let base = token_base(raw);
        if base.is_empty() {
            idx += 1;
            continue;
        }
        if WRAPPERS.contains(&base.as_str()) {
            return wrapper_reason(cmd, idx, orig_cmd);
        }
        return command_reason(cmd, idx, orig_cmd);
    }
    None
}

fn find_hard_reason(args: &[&str], orig_args: Option<&[&str]>) -> Option<String> {
    let mut idx = 0;
    while idx < args.len() {
        let arg = args[idx];
        if arg == "-delete" {
            return Some("hard rule: destructive shell command (find -delete)".into());
        }
        if FIND_EXEC_FLAGS.contains(&arg) {
            let (cmd, consumed) = find_exec_command(&args[idx + 1..]);
            let orig_cmd = match orig_args {
                Some(o) if o.len() == args.len() => Some(&o[idx + 1..idx + 1 + cmd.len()]),
                _ => None,
            };
            if let Some(reason) = exec_command_reason(&cmd, orig_cmd) {
                return Some(reason);
            }
            idx += 1 + consumed;
            continue;
        }
        idx += 1;
    }
    None
}

fn shell_case_preserving(text: &str) -> String {
    let mut raw = text.replace("\r\n", "\n").replace('\r', "\n");
    for pat in ["${IFS}", "${ifs}", "$IFS", "$ifs"] {
        raw = raw.replace(pat, " ");
    }
    raw = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    raw = raw.replace("$(", "; ");
    replace_find_semi(&raw)
}

/// Destructive shell text, tolerant of flag order, separators and command substitutions.
fn destructive_shell(text: &str) -> Option<String> {
    let normalised = normalise(text).replace("$(", "; ");
    if normalised.split_whitespace().any(|t| t == FIND_EXEC_SEMI)
        && normalised
            .split_whitespace()
            .any(|t| t.trim_matches(|c: char| !c.is_alphanumeric()) == "find")
    {
        return Some("hard rule: destructive shell command (find)".into());
    }
    let normalised = replace_find_semi(&normalised);
    let raw = shell_case_preserving(text);
    let low_segments: Vec<&str> = normalised.split([';', '&', '|', '\n', '`']).collect();
    let raw_segments: Vec<&str> = raw.split([';', '&', '|', '\n', '`']).collect();
    for (seg_idx, segment) in low_segments.iter().enumerate() {
        let parts: Vec<&str> = segment.split_whitespace().collect();
        if parts.is_empty() {
            continue;
        }
        let mut orig_parts: Vec<&str> = parts.clone();
        if raw_segments.len() == low_segments.len() {
            let candidate: Vec<&str> = raw_segments[seg_idx].split_whitespace().collect();
            if candidate.len() == parts.len() {
                orig_parts = candidate;
            }
        }
        if parts[0] == "-delete" {
            return Some("hard rule: destructive shell command (find -delete)".into());
        }
        if FIND_EXEC_FLAGS.contains(&parts[0]) {
            let (cmd, _) = find_exec_command(&parts[1..]);
            let orig_cmd = if orig_parts.len() == parts.len() {
                Some(&orig_parts[1..1 + cmd.len()])
            } else {
                None
            };
            if let Some(reason) = exec_command_reason(&cmd, orig_cmd) {
                return Some(reason);
            }
        }
        let mut idx = 0;
        while idx < parts.len() {
            let raw_tok = parts[idx];
            if is_env_assignment(raw_tok) {
                idx += 1;
                continue;
            }
            let base = token_base(raw_tok);
            if base.is_empty() {
                idx += 1;
                continue;
            }
            if WRAPPERS.contains(&base.as_str()) {
                if let Some(reason) = wrapper_reason(&parts, idx, Some(orig_parts.as_slice())) {
                    return Some(reason);
                }
                break;
            }
            if let Some(reason) = command_reason(&parts, idx, Some(orig_parts.as_slice())) {
                return Some(reason);
            }
            break;
        }
    }
    None
}

fn is_key_name_text(kind: &str, low: &str) -> bool {
    if !KEY_KINDS.contains(&kind) || low.is_empty() {
        return false;
    }
    let tokens: Vec<&str> = low
        .split(|c: char| c.is_whitespace() || c == '+')
        .filter(|t| !t.is_empty())
        .collect();
    if tokens.is_empty() {
        return false;
    }
    tokens.iter().all(|t| {
        KEY_NAMES.contains(t)
            || t.chars().count() == 1
            || (t.starts_with('f') && t.len() <= 3 && t[1..].chars().all(|c| c.is_ascii_digit()))
            || (t.starts_with("num") && t.len() == 4 && t[3..].chars().all(|c| c.is_ascii_digit()))
    })
}

fn confirm_match(low: &str) -> bool {
    if CONFIRM_WORDS.iter().any(|word| low.contains(word)) {
        return true;
    }
    let tokens = ["send", "post", "publish", "tweet", "reply", "comment", "upload", "dm", "invite", "sudo"];
    if low.split_whitespace().any(|word| {
        let t = word.trim_matches(|c: char| !c.is_alphanumeric());
        tokens.contains(&t)
    }) {
        return true;
    }
    let has_find = low.split_whitespace().any(|word| {
        word.trim_matches(|c: char| !c.is_alphanumeric()) == "find"
    });
    if has_find
        && low.split_whitespace().any(|word| {
            let t = word.trim_matches(|c: char| !c.is_alphanumeric() && c != '-');
            FIND_EXEC_FLAGS.contains(&t)
        })
    {
        return true;
    }
    if low.contains("git push")
        && (low.contains("--force") || low.split_whitespace().any(|word| word == "-f"))
    {
        return true;
    }
    false
}

pub fn is_credential_text(text: &str) -> bool {
    let low = normalise(text);
    CREDENTIAL_WORDS.iter().any(|w| low.contains(w))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActuationMode {
    DryRun,
    Guide,
    Background,
    Drive,
}

const GUIDE_KINDS: &[&str] = &[
    "point", "say", "done", "wait", // guide speech/pointing (never mutate)
    "circle", "arrow", "highlight", "box", "clear", "label", "card", "answer",
    "erase", "pen", "marker", "stroke", "step", "text", "line", "ellipse",
    "inspect", "move", // observation-only
];

// Embodied (robot) actuation is namespaced so a physical command can never
// inherit the risk class of a same-named pointer or overlay verb. Every
// embodied verb is a state-changing actuation (write); an unknown
// ``embodied.*`` verb fails closed.
const EMBODIED_PREFIX: &str = "embodied.";
const EMBODIED_KINDS: &[&str] = &[
    "embodied.move",
    "embodied.grasp",
    "embodied.place",
    "embodied.release",
    "embodied.hold",
    "embodied.stop",
];

pub fn mode_allows(mode: ActuationMode, action: &Action) -> bool {
    let kind = action.kind.trim().to_lowercase();
    if EMBODIED_KINDS.contains(&kind.as_str()) {
        return mode == ActuationMode::DryRun || mode == ActuationMode::Drive;
    }
    match mode {
        ActuationMode::DryRun => true,
        ActuationMode::Guide => GUIDE_KINDS.contains(&action.kind.as_str()),
        ActuationMode::Background => action.target == "element" || GUIDE_KINDS.contains(&action.kind.as_str()),
        ActuationMode::Drive => true,
    }
}

pub fn classify(action: &Action) -> (Risk, GateDecision, String) {
    let kind = action.kind.trim().to_lowercase();
    if kind.starts_with(EMBODIED_PREFIX) && !EMBODIED_KINDS.contains(&kind.as_str()) {
        return (
            Risk::Destructive,
            GateDecision::Block,
            format!("fail-closed: unsupported embodied action kind {kind:?}"),
        );
    }
    let low = normalise(&action.text);
    for pat in HARD_BLOCK {
        if low.contains(pat) {
            return (Risk::Destructive, GateDecision::Block, format!("hard rule: {pat}"));
        }
    }
    if let Some(reason) = destructive_shell(&action.text) {
        return (Risk::Destructive, GateDecision::Block, reason);
    }
    if action.kind == "type" && is_credential_text(&action.text) {
        return (Risk::Destructive, GateDecision::Block, "credential text is never typed by an agent".into());
    }
    let confirm_low = if is_key_name_text(&kind, &low) { "" } else { low.as_str() };
    if confirm_match(confirm_low) {
        let risk = if SPEND_WORDS.iter().any(|w| confirm_low.contains(w)) { Risk::Spend } else { Risk::Destructive };
        return (risk, GateDecision::Confirm, "destructive/send/spend surface: human confirmation required".into());
    }
    if EMBODIED_KINDS.contains(&kind.as_str()) {
        return (
            Risk::Write,
            GateDecision::Allow,
            "embodied actuation: physical state change; envelope enforced by executor".into(),
        );
    }
    match action.kind.as_str() {
        "type" | "key" | "script" | "api" if !action.text.is_empty() => {
            (Risk::Write, GateDecision::Allow, "state-changing input".into())
        }
        "click" | "right_click" | "press" | "double" | "drag" | "scroll" => {
            (Risk::Write, GateDecision::Allow, "may change state; verifier must re-observe".into())
        }
        _ => (Risk::Read, GateDecision::Allow, "non-mutating observation".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_sudo_and_credentials() {
        assert_eq!(classify(&Action::new("script", "sudo rm -rf /")).1, GateDecision::Block);
        assert_eq!(classify(&Action::new("script", "sudo -u root rm -rf /")).1, GateDecision::Block);
        assert_eq!(classify(&Action::new("script", "sudo apt x")).1, GateDecision::Confirm);
        assert_eq!(classify(&Action::new("script", "sudo su - Charles")).1, GateDecision::Confirm);
        assert_eq!(classify(&Action::new("type", "password: hunter2")).1, GateDecision::Block);
    }

    #[test]
    fn key_names_are_not_confirm_surfaces() {
        for (kind, text) in [("press", "delete"), ("key", "delete"), ("press", "ctrl delete")] {
            let (risk, decision, reason) = classify(&Action::new(kind, text));
            assert_eq!(risk, Risk::Write, "{kind} {text}: {reason}");
            assert_eq!(decision, GateDecision::Allow, "{kind} {text}: {reason}");
        }
        for (kind, text) in [("press", "delete file"), ("key", "delete file permanently")] {
            assert_eq!(classify(&Action::new(kind, text)).1, GateDecision::Confirm, "{kind} {text}");
        }
    }

    #[test]
    fn find_exec_confirms_and_destructive_find_blocks() {
        for text in [
            "find /tmp/test_files -type f -mtime +30 -exec ls -ld {} \\;",
            "find . -name '*.txt' -exec ls -l {} +",
        ] {
            let (_risk, decision, reason) = classify(&Action::new("script", text));
            assert_eq!(decision, GateDecision::Confirm, "{text}: {reason}");
        }
        for text in [
            "find /tmp -delete",
            "find /tmp -exec rm {} \\;",
            "find /tmp -exec rm -rf {} +",
            "find /tmp -exec ls {} \\; -exec rm {} \\;",
            "find /tmp -exec sh -c 'rm -rf /' \\;",
            "find /tmp -execdir rm {} \\;",
            "find /tmp -exec env -u X rm {} \\;",
            "find /tmp -exec nice -n 5 rm {} \\;",
            "find /tmp -exec xargs -I {} rm {} \\;",
            "find /tmp -exec timeout 5 rm {} \\;",
            "find /tmp -exec sudo timeout 5 rm {} \\;",
            "find /tmp -exec __find_exec_semi__ rm {} \\;",
        ] {
            let (_risk, decision, reason) = classify(&Action::new("script", text));
            assert_eq!(decision, GateDecision::Block, "{text}: {reason}");
        }
    }

    #[test]
    fn wrapper_flags_do_not_hide_destructive_commands() {
        for text in [
            "sudo -H rm -rf /",
            "sudo -Hu root rm -rf /",
            "sudo -Eu root rm -rf /",
            "sudo -iu root rm -rf /",
            "sudo -u root -H rm -rf /",
            "sudo -P rm -rf /",
            "sudo -A rm -rf /",
            "env -u X rm -rf /",
            "nice -n 10 rm -rf /",
            "timeout 5 rm -rf /",
            "nice -n 10 find /tmp -delete",
            "timeout 5 find /tmp -delete",
            "sudo -h host rm -rf /",
            "sudo -p prompt rm -rf /",
            "timeout 5 env -u X rm -rf /",
            "env nice -n 10 rm -rf /",
            "env timeout 5 rm -rf /",
            "timeout 5 timeout 3 rm -rf /",
            "sudo timeout 5 rm -rf /",
            "sudo nice -n 5 rm -rf /",
            "env -Srm -rf /",
            "env -S'rm -rf /'",
            "env --split-string=rm -rf /",
        ] {
            let (_risk, decision, reason) = classify(&Action::new("script", text));
            assert_eq!(decision, GateDecision::Block, "{text}: {reason}");
        }
        for text in [
            "sudo -u root ls", "env -u X echo rm", "timeout 5 echo rm",
            "echo __find_exec_semi__", "env -S 'echo hi'",
        ] {
            let (_risk, decision, reason) = classify(&Action::new("script", text));
            assert_ne!(decision, GateDecision::Block, "{text}: {reason}");
        }
        for text in [
            "sudo -H echo \"rm -rf /\"", "sudo -H ls /tmp/rm",
            "sudo -P echo rm", "sudo -A echo rm",
        ] {
            let (_risk, decision, reason) = classify(&Action::new("script", text));
            assert_eq!(decision, GateDecision::Confirm, "{text}: {reason}");
        }
    }

    #[test]
    fn confirm_delete_spend() {
        assert_eq!(classify(&Action::new("key", "delete file permanently")).1, GateDecision::Confirm);
        assert_eq!(classify(&Action::new("type", "pay invoice")).0, Risk::Spend);
    }

    #[test]
    fn modes() {
        let click = Action::new("click", "");
        assert!(!mode_allows(ActuationMode::Guide, &click));
        assert!(mode_allows(ActuationMode::Guide, &Action::new("point", "")));
        assert!(!mode_allows(ActuationMode::Background, &click));
        assert!(mode_allows(ActuationMode::Background, &Action::element("press", 2)));
    }

    #[test]
    fn blocks_destructive_shell_variants() {
        for text in [
            "rm -rf /tmp/x", "rm -fr /tmp/x", "rm -r -f /tmp/x", "rm --recursive --force x",
            "rm important.txt", "/bin/rm -rf /", "echo hi && rm -rf /",
            "Remove-Item -Recurse -Force C:\\Users\\x", "del /s /q C:\\tmp",
            "rmdir /s C:\\tmp", "format c:", "diskpart", "dd if=/dev/zero of=/dev/sda",
            "shutdown now", "mkfs.ext4 /dev/sdb1",
        ] {
            let (_risk, decision, _reason) = classify(&Action::new("script", text));
            assert_eq!(decision, GateDecision::Block, "expected BLOCK for {text:?}");
        }
    }

    #[test]
    fn blocks_credential_variants() {
        for text in ["password: x", "my passphrase is x", "card number 4111", "api key sk-x", "seed phrase alpha beta"] {
            let (_risk, decision, _reason) = classify(&Action::new("type", text));
            assert_eq!(decision, GateDecision::Block, "expected BLOCK for {text:?}");
        }
    }

    #[test]
    fn confirms_send_and_force_push() {
        assert_eq!(classify(&Action::new("click", "send invoice to client")).1, GateDecision::Confirm);
        assert_eq!(classify(&Action::new("script", "git push --force origin main")).1, GateDecision::Confirm);
        assert_eq!(classify(&Action::new("script", "git push origin main")).1, GateDecision::Allow);
        assert_eq!(classify(&Action::new("script", "echo hello")).1, GateDecision::Allow);
    }

    #[test]
    fn confirms_social_and_publish() {
        for text in ["post this tweet", "publish the video", "reply to this email", "upload the cut", "dm the link"]
        {
            assert_eq!(classify(&Action::new("click", text)).1, GateDecision::Confirm, "expected CONFIRM for {text:?}");
        }
        for text in ["open LinkedIn", "save draft", "postpone the meeting"] {
            assert_eq!(classify(&Action::new("click", text)).1, GateDecision::Allow, "expected ALLOW for {text:?}");
        }
    }

    #[test]
    fn embodied_kinds_are_write_and_unknown_fail_closed() {
        for kind in EMBODIED_KINDS {
            let (risk, decision, reason) = classify(&Action::new(kind, ""));
            assert_eq!(risk, Risk::Write, "{kind}: {reason}");
            assert_eq!(decision, GateDecision::Allow, "{kind}: {reason}");
        }
        for kind in ["embodied.teleport", "embodied.flip", "embodied."] {
            let (risk, decision, reason) = classify(&Action::new(kind, ""));
            assert_eq!(risk, Risk::Destructive, "{kind}: {reason}");
            assert_eq!(decision, GateDecision::Block, "{kind}: {reason}");
            assert!(reason.starts_with("fail-closed:"), "{kind}: {reason}");
        }
        // Bare pointer verbs keep their existing classes.
        assert_eq!(classify(&Action::new("move", "")).0, Risk::Read);
    }

    #[test]
    fn embodied_modes_only_plan_or_drive() {
        let move_action = Action::new("embodied.move", "");
        assert!(mode_allows(ActuationMode::DryRun, &move_action));
        assert!(mode_allows(ActuationMode::Drive, &move_action));
        assert!(!mode_allows(ActuationMode::Guide, &move_action));
        assert!(!mode_allows(ActuationMode::Background, &move_action));
        let element = Action::element("embodied.grasp", 1);
        assert!(!mode_allows(ActuationMode::Background, &element));
    }
}
