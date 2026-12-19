//! Bounded-judgment decider slot.
//! A planner proposes actions and the decider answers bounded judgments.
//! Core ships offline rules; a trained tiny decider plugs into `OneTokenDecider`
//! with per-model calibration.

use crate::gate::{Action, GateDecision, classify};

#[derive(Debug, Clone, PartialEq)]
pub struct Judgment {
    pub name: String,
    pub value: bool,
    pub reason: String,
    pub confidence: Option<f64>,
}

#[derive(Debug, Clone, Copy)]
pub struct ModelCalibration {
    pub temperature: f64,
    pub accept: f64,
    pub reject: f64,
}

impl Default for ModelCalibration {
    fn default() -> Self {
        Self { temperature: 1.0, accept: 0.6, reject: 0.4 }
    }
}

pub fn calibrate(prob: f64, temperature: f64) -> f64 {
    let p = prob.clamp(1e-9, 1.0 - 1e-9);
    let logit = (p / (1.0 - p)).ln() / temperature.max(1e-6);
    1.0 / (1.0 + (-logit).exp())
}

pub fn judged(prob: f64, calib: &ModelCalibration, name: &str) -> Judgment {
    let p = calibrate(prob, calib.temperature);
    if p >= calib.accept {
        Judgment { name: name.into(), value: true, reason: format!("calibrated p={p:.3} >= accept {}", calib.accept), confidence: Some(p) }
    } else if p <= calib.reject {
        Judgment { name: name.into(), value: false, reason: format!("calibrated p={p:.3} <= reject {}", calib.reject), confidence: Some(p) }
    } else {
        Judgment { name: name.into(), value: false, reason: format!("calibrated p={p:.3} in abstain band; fall back to rules/human"), confidence: Some(p) }
    }
}

/// One-token-per-field decider over a local runtime (Ollama/OpenAI-compatible):
/// change `decide` to a single-token logprob readout when wiring a backend.
pub trait OneTokenDecider {
    fn decide(&self, question: &str, options: &[&str]) -> (String, f64);
}

pub struct RulesDecider {
    pub wake_word: String,
}

impl Default for RulesDecider {
    fn default() -> Self {
        Self { wake_word: "savvy".into() }
    }
}

impl RulesDecider {
    pub fn speech_for_me(&self, partial: &str, addressed: bool) -> Judgment {
        let text = partial.to_lowercase();
        let hit = addressed || text.contains(&self.wake_word.to_lowercase())
            || text.trim_start().starts_with("hey ") || text.trim_start().starts_with("ok ");
        Judgment {
            name: "speech_for_me".into(),
            value: hit,
            reason: if hit { "wake/address marker present".into() } else { "no wake/address marker; keep listening".into() },
            confidence: None,
        }
    }

    pub fn is_risky(&self, action: &Action) -> Judgment {
        let (risk, decision, reason) = classify(action);
        let risky = matches!(risk, crate::gate::Risk::Destructive | crate::gate::Risk::Spend)
            || decision != GateDecision::Allow;
        Judgment { name: "is_risky".into(), value: risky, reason, confidence: None }
    }

    pub fn step_done(&self, before_hash: &str, after_hash: &str, expected_change: bool) -> Judgment {
        let changed = before_hash != after_hash;
        let done = if expected_change { changed } else { !changed };
        Judgment {
            name: "step_done".into(),
            value: done,
            reason: if expected_change {
                if changed { "screen/state hash changed" } else { "no observable change" }
            } else {
                "no change expected"
            }
            .into(),
            confidence: None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wake_word() {
        let d = RulesDecider::default();
        assert!(d.speech_for_me("hey savvy open mail", false).value);
        assert!(!d.speech_for_me("just thinking out loud", false).value);
    }

    #[test]
    fn calibration_shrinks_and_abstains() {
        assert!(calibrate(0.99, 2.0) < 0.99 && calibrate(0.99, 2.0) > 0.5);
        let j = judged(0.5, &ModelCalibration { temperature: 1.0, accept: 0.9, reject: 0.1 }, "x");
        assert!(!j.value);
        assert!(j.reason.contains("abstain"));
    }
}
