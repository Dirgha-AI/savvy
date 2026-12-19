//! `vendor:model` provider + decider spec parsing.
//! Core parses specs only; transport adapters are plugs.

pub const PLANNER_VENDORS: &[&str] = &[
    "openai", "openai-realtime", "anthropic", "gemini", "gemini-live", "gemini-computer-use",
    "openrouter", "ollama", "lmstudio", "vllm", "openai-compatible", "deepseek", "chatgpt", "vercel",
];

#[derive(Debug, Clone, PartialEq)]
pub struct ProviderRef {
    pub vendor: String,
    pub model: String,
}

pub fn parse_provider(spec: &str) -> Result<ProviderRef, String> {
    let (vendor, model) = spec.split_once(':').ok_or_else(|| format!("provider spec must be vendor:model, got {spec:?}"))?;
    let vendor = vendor.trim().to_lowercase();
    if !PLANNER_VENDORS.contains(&vendor.as_str()) {
        return Err(format!("unknown planner vendor {vendor:?}"));
    }
    if model.trim().is_empty() {
        return Err(format!("empty model in provider spec {spec:?}"));
    }
    Ok(ProviderRef { vendor, model: model.trim().to_string() })
}

#[derive(Debug, Clone, PartialEq)]
pub struct DeciderRef {
    pub kind: String, // local | structured | decisions-api | jev | nemotron
    pub provider: Option<ProviderRef>,
    pub model: Option<String>,
}

pub fn parse_decider(spec: &str) -> Result<DeciderRef, String> {
    let s = if spec.is_empty() { "local" } else { spec.trim() };
    let bare = |k: &str| DeciderRef { kind: k.into(), provider: None, model: None };
    if s == "local" || s == "heuristic" || s == "none" {
        return Ok(bare("local"));
    }
    if let Some(inner) = s.strip_prefix("structured:") {
        return Ok(DeciderRef { kind: "structured".into(), provider: Some(parse_provider(inner)?), model: None });
    }
    // Registry parity: jev[:model] (TypeSafe, optional),
    // jev:openrouter:<model>, nemotron[:<model>] (self-hosted vLLM/SGLang).
    if s == "jev" || s == "typesafe" {
        return Ok(bare("jev"));
    }
    if let Some(rest) = s.strip_prefix("jev:") {
        let provider = parse_provider(rest).ok();
        let model = provider.as_ref().map(|p| p.model.clone());
        return Ok(DeciderRef { kind: "jev".into(), provider, model });
    }
    if s == "nemotron" {
        return Ok(bare("nemotron"));
    }
    if let Some(model) = s.strip_prefix("nemotron:") {
        return Ok(DeciderRef { kind: "nemotron".into(), provider: None, model: Some(model.to_string()) });
    }
    if s.starts_with("openai:") || s.starts_with("openai-decisions:") || s.starts_with("decisions:") {
        let p = parse_provider(s)?;
        return Ok(DeciderRef { kind: "decisions-api".into(), model: Some(p.model.clone()), provider: Some(p) });
    }
    Ok(DeciderRef { kind: "structured".into(), provider: Some(parse_provider(s)?), model: None })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_specs() {
        let r = parse_provider("openrouter:anthropic/claude-haiku-5.5").unwrap();
        assert_eq!((r.vendor.as_str(), r.model.as_str()), ("openrouter", "anthropic/claude-haiku-5.5"));
        assert!(parse_provider("nosuch:model").is_err());
        assert_eq!(parse_decider("local").unwrap().kind, "local");
        assert_eq!(parse_decider("structured:ollama:qwen3:4b").unwrap().provider.unwrap().model, "qwen3:4b");
        assert_eq!(parse_decider("nemotron:nemotron-3.5-decision").unwrap().kind, "nemotron");
        let jev = parse_decider("jev:openrouter:typesafe/jev-1.14").unwrap();
        assert_eq!(jev.kind, "jev");
        assert_eq!(jev.model.as_deref(), Some("typesafe/jev-1.14"));
    }
}
