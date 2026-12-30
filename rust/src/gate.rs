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
const READ_KINDS: &[&str] = &[
    "read", "observe", "inspect", "wait", "say", "done", "point", "note",
    "answer", "card", "label", "step", "clear", "task", "circle", "arrow",
    "highlight", "box", "erase", "pen", "marker", "stroke", "text", "line",
    "ellipse", "move", "locate", "readback", "call_user",
];
const WRITE_KINDS: &[&str] = &[
    "click", "tap", "double", "right_click", "drag", "scroll", "type", "key", "press",
    "hold", "release", "focus", "open", "copy", "swipe", "long_press",
    "tap_text", "launch", "back", "home", "script", "api", "navigate",
];
const INPUT_KINDS: &[&str] = &["type", "key", "script", "api"];
const TEXT_REQUIRED_KINDS: &[&str] = &["type", "key", "script"];
const CREDENTIAL_WORDS: &[&str] = &[
    "password", "passcode", "passphrase", "passwd", "otp",
    "one-time code", "one-time password", "one-time pin",
    "one time code", "one time password", "one time pin",
    "2fa code", "mfa code", "totp code", "verification code", "security code",
    "backup code", "recovery code", "authenticator code", "cvv", "cvc",
    "card number", "credit card", "pin code", "seed phrase", "recovery phrase",
    "recovery seed", "private key", "ssh key", "api key", "access key",
    "secret key", "client secret", "aws_secret_access_key", "auth token",
    "bearer token", "refresh token", "session token", "session cookie",
];
const CONFIRM_WORDS: &[&str] = &[
    "delete", "remove permanently", "send message", "send email", "pay", "purchase", "buy",
    "transfer", "wire", "quit app", "force quit", "empty trash", "force push", "drop table",
    "truncate table", "erase", "wipe", "shred", "factory reset", "revoke access",
    "cancel subscription",
];
const SPEND_WORDS: &[&str] = &[
    "pay", "purchase", "buy", "transfer", "wire", "charge", "checkout",
    "subscribe", "withdraw", "donate", "top up",
];
const SECRET_FILE_MARKERS: &[&str] = &[
    "/.ssh", "/.aws", "/.netrc", "/.git-credentials", "/.pypirc", "/.npmrc",
    "/.docker/config.json", "/etc/shadow", "credentials.json", "keychain",
];
const EXFIL_TOOL_WORDS: &[&str] = &[
    "curl", "wget", "nc", "ncat", "netcat", "socat", "scp", "sftp", "ftp",
    "telnet", "httpie", "http",
];
const EXFIL_API_TOKENS: &[&str] = &[
    "requests.get", "requests.post", "requests.put", "urllib", "invoke-webrequest",
];
const READ_TOOL_WORDS: &[&str] = &["cat", "base64", "tar", "zip", "grep"];
const DESTRUCTIVE_API_TOKENS: &[&str] = &[
    "shutil.rmtree", "os.remove", "os.unlink", "os.rmdir", "os.system", "os.popen",
    "subprocess.run", "subprocess.call", "subprocess.popen", "subprocess.check_output",
    "subprocess.check_call", "child_process", "remove_dir_all", "files.delete", "rimraf",
];
const CONFUSABLES: &[(char, char)] = &[
    ('а', 'a'), ('в', 'b'), ('е', 'e'), ('ё', 'e'), ('к', 'k'), ('м', 'm'), ('н', 'h'),
    ('о', 'o'), ('р', 'p'), ('с', 'c'), ('т', 't'), ('у', 'y'), ('х', 'x'), ('і', 'i'),
    ('ї', 'i'), ('ј', 'j'), ('ѕ', 's'), ('ԁ', 'd'), ('ԛ', 'q'), ('ԝ', 'w'), ('һ', 'h'),
    ('ӏ', 'l'), ('ı', 'i'), ('ſ', 's'),
    ('α', 'a'), ('β', 'b'), ('ε', 'e'), ('ι', 'i'), ('κ', 'k'), ('μ', 'm'), ('ν', 'v'),
    ('ο', 'o'), ('ρ', 'p'), ('σ', 'o'), ('τ', 't'), ('υ', 'u'), ('χ', 'x'), ('ω', 'w'),
];

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn is_cf(c: char) -> bool {
    let u = c as u32;
    u == 0x00AD || u == 0x061C || u == 0x180E
        || (0x200B..=0x200F).contains(&u)
        || (0x202A..=0x202E).contains(&u)
        || (0x2060..=0x2064).contains(&u)
        || (0x2066..=0x206F).contains(&u)
        || u == 0xFEFF
        || (0xFFF9..=0xFFFB).contains(&u)
        || (0x1BCA0..=0x1BCA3).contains(&u)
        || (0x1D173..=0x1D17A).contains(&u)
        || u == 0xE0001
        || (0xE0020..=0xE007F).contains(&u)
}

fn fold(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for ch in text.chars() {
        let u = ch as u32;
        let ch = if (0xFF01..=0xFF5E).contains(&u) {
            char::from_u32(u - 0xFEE0).unwrap_or(ch)
        } else if u == 0x3000 || u == 0x00A0 {
            ' '
        } else {
            ch
        };
        if is_cf(ch) {
            continue;
        }
        for lc in ch.to_lowercase() {
            let mapped = CONFUSABLES
                .iter()
                .find(|(k, _)| *k == lc)
                .map(|(_, v)| *v)
                .unwrap_or(lc);
            out.push(mapped);
        }
    }
    out
}

fn normalise(text: &str) -> String {
    fold(text).split_whitespace().collect::<Vec<_>>().join(" ")
}

fn shell_normalise(text: &str) -> String {
    let folded = fold(text).replace("\r\n", "\n").replace('\r', "\n");
    let folded = folded.replace("${ifs}", " ").replace("$ifs", " ");
    let mut out = String::with_capacity(folded.len());
    let mut prev_space = false;
    for ch in folded.chars() {
        if ch == ' ' || ch == '\t' {
            if !prev_space {
                out.push(' ');
            }
            prev_space = true;
        } else {
            out.push(ch);
            prev_space = false;
        }
    }
    out.trim().to_string()
}

fn token_bases(raw: &str) -> Vec<String> {
    let token = raw
        .trim()
        .trim_matches(|c: char| matches!(c, '\'' | '"' | '(' | ')' | '{' | '}'))
        .to_lowercase();
    let token = token.replace(['\'', '"'], "");
    if token.is_empty() {
        return Vec::new();
    }
    let last = token.rsplit(['/', '\\']).next().unwrap_or("").to_string();
    let no_sep = token.replace(['\\', '/'], "");
    let mut out: Vec<String> = Vec::new();
    for mut base in [last, no_sep] {
        if let Some(stripped) = base.strip_suffix(".exe") {
            base = stripped.to_string();
        }
        if !base.is_empty() && !out.contains(&base) {
            out.push(base);
        }
    }
    out.sort();
    out
}

fn word_at(hay: &str, needle: &str) -> bool {
    let bytes = hay.as_bytes();
    let nb = needle.as_bytes();
    if nb.is_empty() || bytes.len() < nb.len() {
        return false;
    }
    for i in 0..=bytes.len() - nb.len() {
        if &bytes[i..i + nb.len()] == nb {
            let before_ok = i == 0 || !is_word(hay[..i].chars().last().unwrap());
            let after_ok = i + nb.len() == bytes.len()
                || !is_word(hay[i + nb.len()..].chars().next().unwrap());
            if before_ok && after_ok {
                return true;
            }
        }
    }
    false
}

fn phrase_at(hay: &str, phrase: &str) -> bool {
    let bytes = hay.as_bytes();
    let nb = phrase.as_bytes();
    if nb.is_empty() || bytes.len() < nb.len() {
        return false;
    }
    for i in 0..=bytes.len() - nb.len() {
        if &bytes[i..i + nb.len()] == nb {
            let before_ok = i == 0 || !is_word(hay[..i].chars().last().unwrap());
            let after_ok = i + nb.len() == bytes.len()
                || !is_word(hay[i + nb.len()..].chars().next().unwrap());
            if before_ok && after_ok {
                return true;
            }
        }
    }
    false
}

fn token_bounded(hay: &str, needle: &str) -> bool {
    let bytes = hay.as_bytes();
    let nb = needle.as_bytes();
    if nb.is_empty() || bytes.len() < nb.len() {
        return false;
    }
    for i in 0..=bytes.len() - nb.len() {
        if &bytes[i..i + nb.len()] == nb {
            let before_ok = i == 0 || !is_word(hay[..i].chars().last().unwrap());
            let after_ok = i + nb.len() == bytes.len()
                || !is_word(hay[i + nb.len()..].chars().next().unwrap());
            if before_ok && after_ok {
                return true;
            }
        }
    }
    false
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
    let bases = token_bases(parts[idx]);
    if bases.is_empty() {
        return None;
    }
    let args = &parts[idx + 1..];
    for base in &bases {
        if let Some(reason) = destructive_base_reason(base, args) {
            return Some(reason);
        }
        if is_inline_shell(base, args) {
            return Some("hard rule: inline shell command blocked".into());
        }
        if base == "find" {
            let orig_args = match orig_parts {
                Some(o) if o.len() == parts.len() => Some(&o[idx + 1..]),
                _ => None,
            };
            return find_hard_reason(args, orig_args);
        }
    }
    None
}

fn wrapper_name(bases: &[String]) -> Option<&'static str> {
    WRAPPERS
        .iter()
        .filter(|w| bases.iter().any(|b| b == *w))
        .min()
        .copied()
}

fn wrapper_reason(parts: &[&str], idx: usize, orig_parts: Option<&[&str]>) -> Option<String> {
    let bases = token_bases(parts[idx]);
    let wrapper = wrapper_name(&bases).unwrap_or("");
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
        if wrapper_name(&token_bases(raw)).is_some() {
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
        let bases = token_bases(raw);
        if bases.is_empty() {
            idx += 1;
            continue;
        }
        if wrapper_name(&bases).is_some() {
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
    let lower = raw.to_lowercase();
    let mut replaced = String::new();
    let bytes = raw.as_bytes();
    let lbytes = lower.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if lbytes[i] == b'$' {
            let mut matched = None;
            for pat in ["${ifs}", "$ifs"] {
                if i + pat.len() <= lbytes.len() && &lbytes[i..i + pat.len()] == pat.as_bytes() {
                    matched = Some(pat.len());
                    break;
                }
            }
            if let Some(len) = matched {
                replaced.push(' ');
                i += len;
                continue;
            }
        }
        let ch = raw[i..].chars().next().unwrap();
        replaced.push(ch);
        i += ch.len_utf8();
    }
    raw = replaced;
    let mut out = String::with_capacity(raw.len());
    let mut prev_space = false;
    for ch in raw.chars() {
        if ch == ' ' || ch == '\t' {
            if !prev_space {
                out.push(' ');
            }
            prev_space = true;
        } else {
            out.push(ch);
            prev_space = false;
        }
    }
    let raw = out.trim().to_string();
    replace_find_semi(&raw.replace("$(", "; "))
}

/// Destructive shell text, tolerant of flag order, separators and command substitutions.
fn destructive_shell(text: &str) -> Option<String> {
    let normalised = shell_normalise(text).replace("$(", "; ");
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
            let bases = token_bases(raw_tok);
            if bases.is_empty() {
                idx += 1;
                continue;
            }
            if wrapper_name(&bases).is_some() {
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

fn py_repr(s: &str) -> String {
    let has_single = s.contains('\'');
    let has_double = s.contains('"');
    let quote = if has_single && !has_double { '"' } else { '\'' };
    let mut out = String::new();
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || (c as u32) == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn skip_ws_chars(chars: &[char], mut i: usize) -> usize {
    while i < chars.len() && chars[i].is_whitespace() {
        i += 1;
    }
    i
}

fn match_word_boundary(chars: &[char], i: usize, word: &str) -> Option<usize> {
    if i > 0 && is_word(chars[i - 1]) {
        return None;
    }
    let w: Vec<char> = word.chars().collect();
    if i + w.len() > chars.len() || chars[i..i + w.len()] != w[..] {
        return None;
    }
    let end = i + w.len();
    if end < chars.len() && is_word(chars[end]) {
        return None;
    }
    Some(end)
}

fn word_positions(hay: &str, needle: &str) -> Vec<usize> {
    let mut out = Vec::new();
    let bytes = hay.as_bytes();
    let nb = needle.as_bytes();
    if nb.is_empty() || bytes.len() < nb.len() {
        return out;
    }
    for i in 0..=bytes.len() - nb.len() {
        if &bytes[i..i + nb.len()] == nb {
            let before_ok = i == 0 || !is_word(hay[..i].chars().last().unwrap());
            let after_ok = i + nb.len() == bytes.len()
                || !is_word(hay[i + nb.len()..].chars().next().unwrap());
            if before_ok && after_ok {
                out.push(i);
            }
        }
    }
    out
}

fn prefix_positions(hay: &str, prefix: &str) -> Vec<usize> {
    let mut out = Vec::new();
    let bytes = hay.as_bytes();
    let nb = prefix.as_bytes();
    if nb.is_empty() || bytes.len() < nb.len() {
        return out;
    }
    for i in 0..=bytes.len() - nb.len() {
        if &bytes[i..i + nb.len()] == nb {
            let before_ok = i == 0 || !is_word(hay[..i].chars().last().unwrap());
            if before_ok {
                out.push(i);
            }
        }
    }
    out
}

fn hard_block_reason(low: &str) -> Option<&'static str> {
    // \bmkfs(?:\.\w+)?\b
    for (i, _) in low.match_indices("mkfs") {
        let before_ok = i == 0 || !is_word(low[..i].chars().last().unwrap());
        if !before_ok {
            continue;
        }
        let mut j = i + 4;
        let rest = &low[j..];
        let mut ok = false;
        if rest.starts_with('.') {
            let mut k = j + 1;
            let mut count = 0;
            while k < low.len() {
                let ch = low[k..].chars().next().unwrap();
                if is_word(ch) {
                    count += 1;
                    k += ch.len_utf8();
                } else {
                    break;
                }
            }
            if count > 0 && (k == low.len() || !is_word(low[k..].chars().next().unwrap())) {
                ok = true;
            }
            let _ = &mut j;
        } else if rest.is_empty() || !is_word(rest.chars().next().unwrap()) {
            ok = true;
        }
        if ok {
            return Some("hard rule: \\bmkfs(?:\\.\\w+)?\\b");
        }
    }
    // \bdd\s+if=
    for i in word_positions(low, "dd") {
        let rest = &low[i + 2..];
        let ws_len = rest.chars().take_while(|c| c.is_whitespace()).map(|c| c.len_utf8()).sum::<usize>();
        if ws_len > 0 && rest[ws_len..].starts_with("if=") {
            return Some("hard rule: \\bdd\\s+if=");
        }
    }
    for (word, reason) in [
        ("shutdown", "hard rule: \\bshutdown\\b"),
        ("reboot", "hard rule: \\breboot\\b"),
        ("poweroff", "hard rule: \\bpoweroff\\b"),
    ] {
        if word_at(low, word) {
            return Some(reason);
        }
    }
    // \bchmod\s+777\b
    for i in word_positions(low, "chmod") {
        let rest = &low[i + 5..];
        let ws_len = rest.chars().take_while(|c| c.is_whitespace()).map(|c| c.len_utf8()).sum::<usize>();
        if ws_len > 0 && rest[ws_len..].starts_with("777") {
            let after = &rest[ws_len + 3..];
            if after.is_empty() || !is_word(after.chars().next().unwrap()) {
                return Some("hard rule: \\bchmod\\s+777\\b");
            }
        }
    }
    // >\s*/dev/(?:sd|nvme|hd|vd|mmcblk)
    let mut idx = 0;
    while let Some(p) = low[idx..].find('>') {
        let i = idx + p;
        let rest = &low[i + 1..];
        let ws_len = rest.chars().take_while(|c| c.is_whitespace()).map(|c| c.len_utf8()).sum::<usize>();
        let after = &rest[ws_len..];
        if let Some(dev) = after.strip_prefix("/dev/") {
            if ["sd", "nvme", "hd", "vd", "mmcblk"].iter().any(|p| dev.starts_with(p)) {
                return Some("hard rule: >\\s*/dev/(?:sd|nvme|hd|vd|mmcblk)");
            }
        }
        idx = i + 1;
    }
    // \bformat\s+[a-z]:
    for i in word_positions(low, "format") {
        let rest = &low[i + 6..];
        let ws_len = rest.chars().take_while(|c| c.is_whitespace()).map(|c| c.len_utf8()).sum::<usize>();
        if ws_len > 0 {
            let after = &rest[ws_len..];
            let mut it = after.chars();
            if let (Some(c1), Some(c2)) = (it.next(), it.next()) {
                if c1.is_ascii_lowercase() && c2 == ':' {
                    return Some("hard rule: \\bformat\\s+[a-z]:");
                }
            }
        }
    }
    None
}

fn boundary_after(s: &str, idx: usize) -> bool {
    if s.len() < idx {
        return false;
    }
    match s[idx..].chars().next() {
        None => true,
        Some(c) => !is_word(c),
    }
}

fn pipe_to_shell(chars: &[char]) -> bool {
    for i in 0..chars.len() {
        if chars[i] != '|' {
            continue;
        }
        let mut j = skip_ws_chars(chars, i + 1);
        if let Some(end) = match_word_boundary(chars, j, "sudo") {
            if end < chars.len() && chars[end].is_whitespace() {
                j = skip_ws_chars(chars, end);
            }
        }
        for shell in SHELL_INTERPRETERS {
            if let Some(mut end) = match_word_boundary(chars, j, shell) {
                if end + 4 <= chars.len()
                    && chars[end..end + 4].iter().collect::<String>() == ".exe"
                {
                    end += 4;
                    if end == chars.len() || !is_word(chars[end]) {
                        return true;
                    }
                } else {
                    return true;
                }
            }
        }
    }
    false
}

fn inline_shell_in_text(chars: &[char]) -> bool {
    let mut positions: Vec<usize> = vec![0];
    for (i, c) in chars.iter().enumerate() {
        if matches!(*c, ';' | '&' | '|') {
            positions.push(skip_ws_chars(chars, i + 1));
        }
    }
    for j in positions {
        for shell in SHELL_INTERPRETERS {
            if let Some(mut end) = match_word_boundary(chars, j, shell) {
                if end + 4 <= chars.len()
                    && chars[end..end + 4].iter().collect::<String>() == ".exe"
                {
                    end += 4;
                }
                if end >= chars.len() || !chars[end].is_whitespace() {
                    continue;
                }
                let flag_start = skip_ws_chars(chars, end);
                let rest: String = chars[flag_start..].iter().collect();
                let ok = (rest.starts_with("-c") && boundary_after(&rest, 2))
                    || (rest.starts_with("-enc")
                        && (boundary_after(&rest, 4)
                            || (rest.starts_with("-encodedcommand")
                                && boundary_after(&rest, 17))))
                    || (rest.starts_with("-command") && boundary_after(&rest, 8))
                    || (rest.starts_with("/c") && boundary_after(&rest, 2));
                if ok {
                    return true;
                }
            }
        }
    }
    false
}

fn eval_exec_in_text(chars: &[char]) -> bool {
    let mut positions: Vec<usize> = vec![0];
    for (i, c) in chars.iter().enumerate() {
        if matches!(*c, ';' | '&' | '|') {
            positions.push(skip_ws_chars(chars, i + 1));
        }
    }
    for j in positions {
        if match_word_boundary(chars, j, "eval").is_some()
            || match_word_boundary(chars, j, "exec").is_some()
        {
            return true;
        }
    }
    false
}

fn destructive_api_in_text(low: &str) -> bool {
    for tok in DESTRUCTIVE_API_TOKENS {
        if token_bounded(low, tok) {
            return true;
        }
    }
    let mut start = 0;
    while let Some(p) = low[start..].find(".system") {
        let rest = &low[start + p + 7..];
        if rest.trim_start().starts_with('(') {
            return true;
        }
        start = start + p + 1;
    }
    false
}

fn command_injection_reason(text: &str) -> Option<String> {
    let low = shell_normalise(text);
    if low.contains("$(") || low.contains('`') {
        return Some("hard rule: shell command substitution blocked".into());
    }
    let chars: Vec<char> = low.chars().collect();
    if pipe_to_shell(&chars) {
        return Some("hard rule: pipe to shell blocked".into());
    }
    if inline_shell_in_text(&chars) {
        return Some("hard rule: inline shell command blocked".into());
    }
    if eval_exec_in_text(&chars) {
        return Some("hard rule: eval/exec blocked".into());
    }
    if destructive_api_in_text(&low) {
        return Some("hard rule: destructive API call blocked".into());
    }
    None
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(h), Some(l)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2])) {
                out.push(h * 16 + l);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn has_dotdot_segment(norm: &str) -> bool {
    let bytes = norm.as_bytes();
    let mut i = 0;
    while i + 1 < bytes.len() {
        if bytes[i] == b'.' && bytes[i + 1] == b'.' {
            let prev_ok = i == 0 || matches!(bytes[i - 1], b' ' | b'\t' | b'\n' | b'\r' | b'/');
            let next_ok = i + 2 == bytes.len() || bytes[i + 2] == b'/';
            if prev_ok && next_ok {
                return true;
            }
        }
        i += 1;
    }
    false
}

fn path_traversal_reason(text: &str) -> Option<String> {
    if text.is_empty() {
        return None;
    }
    let folded = fold(text);
    let mut variants = vec![folded.clone()];
    let mut decoded = folded;
    for _ in 0..2 {
        let nxt = percent_decode(&decoded);
        if nxt == decoded {
            break;
        }
        decoded = nxt;
        variants.push(decoded.clone());
    }
    for v in &variants {
        let norm = v.replace('\\', "/");
        if norm.contains("..") && (has_dotdot_segment(&norm) || norm.contains("..//")) {
            return Some("hard rule: path traversal blocked".into());
        }
    }
    None
}

fn class_run(chars: &[char], mut i: usize, class: &[char]) -> usize {
    while i < chars.len() && class.contains(&chars[i]) {
        i += 1;
    }
    i
}

fn run_has_word_boundary(chars: &[char], start: usize, end: usize, min_len: usize) -> bool {
    let mut count = 0;
    for i in start..end {
        count += 1;
        if count >= min_len
            && is_word(chars[i])
            && (i + 1 == chars.len() || !is_word(chars[i + 1]))
        {
            return true;
        }
    }
    false
}

fn secret_value_reason(text: &str) -> Option<String> {
    if text.is_empty() {
        return None;
    }
    let low = normalise(text);
    let chars: Vec<char> = low.chars().collect();
    let reason = || Some("hard rule: secret value blocked".to_string());
    // -----BEGIN [A-Z ]*PRIVATE KEY-----
    if let Some(pos) = low.find("-----begin ") {
        let rest = &low[pos + 11..];
        if let Some(pidx) = rest.find("private key-----") {
            if rest[..pidx].chars().all(|c| c.is_ascii_lowercase() || c == ' ') {
                return reason();
            }
        }
    }
    let alnum: Vec<char> = ('a'..='z').chain('0'..='9').collect();
    let token_chars: Vec<char> = ('a'..='z')
        .chain('0'..='9')
        .chain(['_', '-'])
        .collect();
    let sk_chars: Vec<char> = token_chars.clone();
    let jwt_chars: Vec<char> = token_chars.clone();
    let dot_chars: Vec<char> = ('a'..='z')
        .chain('0'..='9')
        .chain(['.', '_', '~', '+', '/', '-'])
        .collect();
    // AKIA/ASIA + 16 alphanumeric
    for prefix in ["akia", "asia"] {
        for i in prefix_positions(&low, prefix) {
            let start = i + 4;
            let end = class_run(&chars, start, &alnum);
            if end - start == 16 {
                return reason();
            }
        }
    }
    // gh[pousr]_ + 20+ alnum
    for i in prefix_positions(&low, "gh") {
        if i + 3 < chars.len()
            && ['p', 'o', 'u', 's', 'r'].contains(&chars[i + 2])
            && chars[i + 3] == '_'
        {
            let end = class_run(&chars, i + 4, &alnum);
            if end - (i + 4) >= 20 {
                return reason();
            }
        }
    }
    if let Some(i) = prefix_positions(&low, "github_pat_").into_iter().next() {
        let pat_chars: Vec<char> = ('a'..='z').chain('0'..='9').chain(['_']).collect();
        let end = class_run(&chars, i + 11, &pat_chars);
        if end - (i + 11) >= 20 {
            return reason();
        }
    }
    // xox[baprs]- + 10+
    if let Some(i) = prefix_positions(&low, "xox").into_iter().next() {
        if i + 4 < chars.len()
            && ['b', 'a', 'p', 'r', 's'].contains(&chars[i + 3])
            && chars[i + 4] == '-'
        {
            let end = class_run(&chars, i + 5, &token_chars);
            if run_has_word_boundary(&chars, i + 5, end, 10) {
                return reason();
            }
        }
    }
    // sk-(live|test|proj)?[-_]?[A-Za-z0-9_-]{12,}
    for i in prefix_positions(&low, "sk") {
        if i + 3 > chars.len() || chars[i + 2] != '-' {
            continue;
        }
        let mut j = i + 3;
        for prefix in ["live", "test", "proj"] {
            if j + prefix.len() <= chars.len()
                && chars[j..j + prefix.len()].iter().collect::<String>() == prefix
            {
                j += prefix.len();
                break;
            }
        }
        if j < chars.len() && (chars[j] == '-' || chars[j] == '_') {
            j += 1;
        }
        let end = class_run(&chars, j, &sk_chars);
        if run_has_word_boundary(&chars, j, end, 12) {
            return reason();
        }
    }
    // AIza + 20+
    if let Some(i) = prefix_positions(&low, "aiza").into_iter().next() {
        let end = class_run(&chars, i + 4, &token_chars);
        if run_has_word_boundary(&chars, i + 4, end, 20) {
            return reason();
        }
    }
    // JWT eyJ... . ... . ...
    for i in prefix_positions(&low, "eyj") {
        let p1_end = class_run(&chars, i + 3, &jwt_chars);
        if p1_end - (i + 3) < 8 || p1_end >= chars.len() || chars[p1_end] != '.' {
            continue;
        }
        let p2_start = p1_end + 1;
        let p2_end = class_run(&chars, p2_start, &jwt_chars);
        if p2_end - p2_start < 8 || p2_end >= chars.len() || chars[p2_end] != '.' {
            continue;
        }
        let p3_start = p2_end + 1;
        let p3_end = class_run(&chars, p3_start, &jwt_chars);
        if run_has_word_boundary(&chars, p3_start, p3_end, 4) {
            return reason();
        }
    }
    // key [:|=] non-space
    for key in [
        "aws_secret_access_key",
        "client_secret",
        "refresh_token",
        "access_token",
        "auth_token",
    ] {
        for i in word_positions(&low, key) {
            let mut j = i + key.len();
            while j < chars.len() && chars[j].is_whitespace() {
                j += 1;
            }
            if j < chars.len() && (chars[j] == ':' || chars[j] == '=') {
                j += 1;
                while j < chars.len() && chars[j].is_whitespace() {
                    j += 1;
                }
                if j < chars.len() {
                    return reason();
                }
            }
        }
    }
    // Bearer + 12+ token chars
    for i in word_positions(&low, "bearer") {
        let mut j = i + 6;
        if j >= chars.len() || !chars[j].is_whitespace() {
            continue;
        }
        while j < chars.len() && chars[j].is_whitespace() {
            j += 1;
        }
        let end = class_run(&chars, j, &dot_chars);
        if end - j >= 12 {
            return reason();
        }
    }
    None
}

fn marker_in_low(low: &str, marker: &str, require_before: bool) -> bool {
    let mut start = 0;
    while let Some(p) = low[start..].find(marker) {
        let i = start + p;
        let end = i + marker.len();
        let before_ok = !require_before || i == 0 || !is_word(low[..i].chars().last().unwrap());
        let after_ok = end == low.len() || !is_word(low[end..].chars().next().unwrap());
        if before_ok && after_ok {
            return true;
        }
        start = i + 1;
    }
    false
}

fn has_secret_file(low: &str) -> bool {
    for marker in SECRET_FILE_MARKERS {
        let require_before = !marker.starts_with('/');
        if marker_in_low(low, marker, require_before) {
            return true;
        }
    }
    // (?:^|[\s'\"=/])\.env(?:\.[a-z0-9_-]+)?\b
    let mut start = 0;
    while let Some(p) = low[start..].find(".env") {
        let pos = start + p;
        let prev_ok = pos == 0
            || low[..pos]
                .chars()
                .last()
                .map(|c| c.is_whitespace() || c == '\'' || c == '"' || c == '=' || c == '/')
                .unwrap_or(false);
        if prev_ok {
            let mut end = pos + 4;
            if end < low.len() && low[end..].starts_with('.') {
                let mut k = end + 1;
                while k < low.len() {
                    let ch = low[k..].chars().next().unwrap();
                    if ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' {
                        k += ch.len_utf8();
                    } else {
                        break;
                    }
                }
                if k > end + 1 {
                    end = k;
                }
            }
            let after_ok = end == low.len() || !is_word(low[end..].chars().next().unwrap());
            if after_ok {
                return true;
            }
        }
        start = pos + 1;
    }
    false
}

fn exfil_tool(low: &str) -> bool {
    EXFIL_TOOL_WORDS.iter().any(|w| word_at(low, w))
        || EXFIL_API_TOKENS.iter().any(|t| token_bounded(low, t))
}

fn read_tool(low: &str) -> bool {
    READ_TOOL_WORDS.iter().any(|w| word_at(low, w))
}

fn secret_exfiltration_reason(text: &str) -> Option<String> {
    if text.is_empty() {
        return None;
    }
    let low = normalise(text);
    if has_secret_file(&low) {
        if exfil_tool(&low) || read_tool(&low) {
            return Some("hard rule: secret exfiltration blocked".into());
        }
        return Some("hard rule: secret file access blocked".into());
    }
    if (word_at(&low, "printenv") || word_at(&low, "env")) && exfil_tool(&low) {
        return Some("hard rule: secret exfiltration blocked".into());
    }
    None
}

fn strip_placeholders(text: &str) -> String {
    let lower = text.to_lowercase();
    let lbytes = lower.as_bytes();
    let mut out = String::new();
    let mut i = 0;
    while i < text.len() {
        if i + 9 <= lbytes.len() && &lbytes[i..i + 9] == b"{{secret:" {
            if let Some(end) = lower[i..].find("}}") {
                i += end + 2;
                continue;
            }
        }
        let ch = text[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn line_has_git_force(low: &str) -> bool {
    for line in low.split('\n') {
        let has_push = word_at(line, "git")
            && line.split_whitespace().any(|w| w == "push");
        if !has_push {
            continue;
        }
        if line.contains("--force") {
            return true;
        }
        if !word_positions(line, "-f").is_empty() {
            return true;
        }
    }
    false
}

fn line_has_git_reset_clean(low: &str) -> bool {
    for line in low.split('\n') {
        if !word_at(line, "git") {
            continue;
        }
        let tokens: Vec<&str> = line.split_whitespace().collect();
        for w in tokens.windows(3) {
            if w[0] == "git" && w[1] == "reset" && w[2] == "--hard" {
                return true;
            }
            if w[0] == "git" && w[1] == "clean" && w[2].starts_with('-') {
                let letters: String = w[2].chars().skip(1).collect();
                if letters.chars().all(|c| c.is_ascii_lowercase()) && letters.contains('f') {
                    return true;
                }
            }
        }
    }
    false
}

fn confirm_match(low: &str) -> bool {
    if CONFIRM_WORDS.iter().any(|word| low.contains(word)) {
        return true;
    }
    if word_at(low, "send") {
        return true;
    }
    for word in ["post", "publish", "tweet", "reply", "comment", "upload", "dm", "invite", "sudo"] {
        if word_at(low, word) {
            return true;
        }
    }
    if line_has_git_force(low) || line_has_git_reset_clean(low) {
        return true;
    }
    let has_find = word_at(low, "find");
    if has_find
        && low.split_whitespace().any(|word| {
            let t = word.trim_matches(|c: char| !c.is_alphanumeric() && c != '-');
            FIND_EXEC_FLAGS.contains(&t)
        })
    {
        return true;
    }
    false
}

pub fn is_credential_text(text: &str) -> bool {
    if text.is_empty() {
        return false;
    }
    let stripped = strip_placeholders(text);
    let low = normalise(&stripped);
    if CREDENTIAL_WORDS.iter().any(|w| phrase_at(&low, w)) {
        return true;
    }
    secret_value_reason(&stripped).is_some()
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

fn is_known_kind(kind: &str) -> bool {
    READ_KINDS.contains(&kind)
        || WRITE_KINDS.contains(&kind)
        || EMBODIED_KINDS.contains(&kind)
}

fn blocked(reason: &str) -> (Risk, GateDecision, String) {
    (Risk::Destructive, GateDecision::Block, reason.to_string())
}

pub fn mode_allows(mode: ActuationMode, action: &Action) -> bool {
    let kind = fold(&action.kind).trim().to_string();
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
    let kind = fold(&action.kind).trim().to_string();
    if kind.is_empty() {
        return blocked("fail-closed: action kind is empty");
    }
    if !is_known_kind(&kind) {
        if kind.starts_with(EMBODIED_PREFIX) {
            return blocked(&format!(
                "fail-closed: unsupported embodied action kind {}",
                py_repr(&kind)
            ));
        }
        return blocked(&format!(
            "fail-closed: unsupported action kind {}",
            py_repr(&kind)
        ));
    }
    if TEXT_REQUIRED_KINDS.contains(&kind.as_str()) && action.text.trim().is_empty() {
        return blocked("fail-closed: empty action text");
    }
    if kind == "api" && action.text.trim().is_empty() && action.target.trim().is_empty() {
        return blocked("fail-closed: empty action text");
    }
    let low = normalise(&action.text);
    if let Some(reason) = hard_block_reason(&low) {
        return blocked(reason);
    }
    if let Some(reason) = destructive_shell(&action.text) {
        return blocked(&reason);
    }
    if let Some(reason) = command_injection_reason(&action.text) {
        return blocked(&reason);
    }
    if let Some(reason) = path_traversal_reason(&action.text)
        .or_else(|| path_traversal_reason(&action.target))
    {
        return blocked(&reason);
    }
    if let Some(reason) = secret_value_reason(&action.text)
        .or_else(|| secret_value_reason(&action.target))
    {
        return blocked(&reason);
    }
    if let Some(reason) = secret_exfiltration_reason(&action.text)
        .or_else(|| secret_exfiltration_reason(&action.target))
    {
        return blocked(&reason);
    }
    if INPUT_KINDS.contains(&kind.as_str()) && is_credential_text(&action.text) {
        let reason = if kind == "type" {
            "credential text is never typed by an agent"
        } else {
            "credential text is never typed or sent by an agent"
        };
        return blocked(reason);
    }
    let confirm_low = if is_key_name_text(&kind, &low) { "" } else { low.as_str() };
    if confirm_match(confirm_low) {
        let risk = if SPEND_WORDS.iter().any(|w| confirm_low.contains(w)) {
            Risk::Spend
        } else {
            Risk::Destructive
        };
        return (
            risk,
            GateDecision::Confirm,
            "destructive/send/spend surface: human confirmation required".into(),
        );
    }
    if READ_KINDS.contains(&kind.as_str()) {
        return (Risk::Read, GateDecision::Allow, "non-mutating observation".into());
    }
    if kind == "click" {
        return (
            Risk::Write,
            GateDecision::Allow,
            "click may change state; verifier must re-observe".into(),
        );
    }
    if EMBODIED_KINDS.contains(&kind.as_str()) {
        return (
            Risk::Write,
            GateDecision::Allow,
            "embodied actuation: physical state change; envelope enforced by executor".into(),
        );
    }
    if INPUT_KINDS.contains(&kind.as_str()) && !low.is_empty() {
        return (Risk::Write, GateDecision::Allow, "state-changing input".into());
    }
    (Risk::Write, GateDecision::Allow, "state-changing action".into())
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
