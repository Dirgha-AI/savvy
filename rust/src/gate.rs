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

const HARD_BLOCK: &[&str] = &["sudo", "mkfs", "dd if=", "shutdown", "reboot", "poweroff", "chmod 777", "> /dev/sd", "> /dev/nvme", "> /dev/hd", "> /dev/vd", "remove-item", "diskpart"];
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

/// Destructive shell text, tolerant of flag order, separators and command substitutions.
fn destructive_shell(text: &str) -> Option<String> {
    let normalised = normalise(text).replace("$(", "; ");
    for segment in normalised.split([';', '&', '|', '\n', '`']) {
        let mut words = segment.split_whitespace();
        let first = match words.next() {
            Some(word) => word,
            None => continue,
        };
        let token = first.trim_matches(|c: char| matches!(c, '\'' | '"' | '(' | ')' | '{' | '}'));
        let base = token.rsplit(['/', '\\']).next().unwrap_or(token);
        let base = base.strip_suffix(".exe").unwrap_or(base);
        let args: Vec<&str> = words.collect();
        let destructive = matches!(
            base,
            "rm" | "del" | "erase" | "rmdir" | "rd" | "remove-item" | "diskpart" | "shred"
                | "wipe" | "shutdown" | "reboot" | "poweroff"
        ) || base == "mkfs"
            || base.starts_with("mkfs.");
        if destructive {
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
    }
    None
}

fn confirm_match(low: &str) -> bool {
    if CONFIRM_WORDS.iter().any(|word| low.contains(word)) {
        return true;
    }
    let tokens = ["send", "post", "publish", "tweet", "reply", "comment", "upload", "dm", "invite"];
    if low.split_whitespace().any(|word| {
        let t = word.trim_matches(|c: char| !c.is_alphanumeric());
        tokens.contains(&t)
    }) {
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
    if confirm_match(&low) {
        let risk = if SPEND_WORDS.iter().any(|w| low.contains(w)) { Risk::Spend } else { Risk::Destructive };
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
        assert_eq!(classify(&Action::new("script", "sudo apt x")).1, GateDecision::Block);
        assert_eq!(classify(&Action::new("type", "password: hunter2")).1, GateDecision::Block);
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
