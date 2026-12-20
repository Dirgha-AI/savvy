//! Pre-action verification: is this point really the intended control?
//!
//! Rust port of `src/savvy/click_verify.py`. Grounding a click is not the
//! same as trusting it: before a write or spend click lands, the proposed
//! point is checked against the element the planner meant to hit. A
//! verifier answers one question -- accept or reject, with a confidence and
//! a reason -- so the caller can fail closed instead of clicking blind:
//!
//! ```ignore
//! let verdict = GeometryVerifier::default().verify(x, y, Some(&element));
//! require_ok(&verdict, "spend")?; // Err unless verified
//! ```
//!
//! Three verifiers ship here: a deterministic geometric one (inside the
//! bounds, or within a small tolerance ring of them), a thin wrapper for a
//! learned scorer (`ModelVerifier` takes the score function, no model
//! import), and a composite that keeps the most confident acceptance and
//! fails closed when nothing accepts. Verdicts are pure functions of their
//! inputs.

pub const DEFAULT_TOLERANCE: f64 = 12.0;
pub const NEAR_EDGE_MIN: f64 = 0.5;
pub const NEAR_EDGE_MAX: f64 = 0.9;
pub const DEFAULT_THRESHOLD: f64 = 0.5;

/// Kinds that never mutate anything, so a target does not need verifying.
const NO_VERIFY_KINDS: &[&str] =
    &["read", "guide", "point", "say", "done", "wait", "observe"];

/// A grounded on-screen element (the coordinate-free row from locate).
#[derive(Debug, Clone, PartialEq)]
pub struct Element {
    pub reference: Option<u32>,
    pub role: String,
    pub name: String,
    /// `(x, y, width, height)` in pixels.
    pub bounds: Option<(f64, f64, f64, f64)>,
    pub enabled: bool,
}

/// One verifier's answer: accept or reject, why, for which element, how sure.
#[derive(Debug, Clone, PartialEq)]
pub struct Verdict {
    pub ok: bool,
    pub reason: String,
    pub element_ref: Option<u32>,
    pub confidence: f64,
}

impl Verdict {
    fn reject(reason: impl Into<String>, element: Option<&Element>) -> Self {
        Self {
            ok: false,
            reason: reason.into(),
            element_ref: element.and_then(|e| e.reference),
            confidence: 0.0,
        }
    }
}

/// Euclidean distance from a point to a rectangle: 0 inside, otherwise the
/// distance to the nearest edge (or corner).
pub fn distance_to_rect(px: f64, py: f64, bounds: (f64, f64, f64, f64)) -> f64 {
    let (bx, by, bw, bh) = bounds;
    let dx = (bx - px).max(0.0).max(px - (bx + bw));
    let dy = (by - py).max(0.0).max(py - (by + bh));
    (dx * dx + dy * dy).sqrt()
}

/// Deterministic check of a point against an element's bounds.
///
/// Inside the box is a confident accept. Just outside it -- within
/// `tolerance` pixels of the edge -- is still accepted, because a click on
/// the border hits the control, but with linearly decaying confidence
/// (0.9 at the edge down to 0.5 at the tolerance limit). Anything further
/// out, a disabled element, or no bounds at all is rejected.
#[derive(Debug, Clone, PartialEq)]
pub struct GeometryVerifier {
    pub tolerance: f64,
}

impl Default for GeometryVerifier {
    fn default() -> Self {
        Self { tolerance: DEFAULT_TOLERANCE }
    }
}

impl GeometryVerifier {
    pub fn new(tolerance: f64) -> Self {
        Self { tolerance: tolerance.max(0.0) }
    }

    pub fn verify(&self, px: f64, py: f64, element: Option<&Element>) -> Verdict {
        let Some(element) = element else {
            return Verdict::reject("no element to verify against", None);
        };
        let Some(bounds) = element.bounds else {
            return Verdict::reject("element has no bounds", Some(element));
        };
        if !element.enabled {
            return Verdict::reject("element is disabled", Some(element));
        }
        let (bx, by, bw, bh) = bounds;
        if bx <= px && px < bx + bw && by <= py && py < by + bh {
            return Verdict {
                ok: true,
                reason: "point inside bounds".into(),
                element_ref: element.reference,
                confidence: 1.0,
            };
        }
        let distance = distance_to_rect(px, py, bounds);
        let tolerance = self.tolerance.max(0.0);
        if tolerance > 0.0 && distance <= tolerance {
            let decay = distance / tolerance;
            let confidence =
                NEAR_EDGE_MAX - (NEAR_EDGE_MAX - NEAR_EDGE_MIN) * decay;
            return Verdict {
                ok: true,
                reason: "near edge".into(),
                element_ref: element.reference,
                confidence: round4(confidence),
            };
        }
        Verdict::reject(
            format!(
                "point {:.1}px outside bounds (tolerance {})",
                distance,
                fmt_g(tolerance)
            ),
            Some(element),
        )
    }
}

/// Adapter for a learned scorer: `score_fn(point, element) -> f64`.
///
/// The model is injected, never imported here, so a GUI-Actor-style scorer
/// can be plugged in later without this module depending on it. A score at
/// or above `threshold` accepts; anything else (including a missing element
/// or a non-finite score) fails closed.
pub struct ModelVerifier<F: Fn(f64, f64, &Element) -> f64> {
    pub score_fn: F,
    pub threshold: f64,
}

impl<F: Fn(f64, f64, &Element) -> f64> ModelVerifier<F> {
    pub fn new(score_fn: F, threshold: f64) -> Self {
        Self { score_fn, threshold }
    }

    pub fn verify(&self, px: f64, py: f64, element: Option<&Element>) -> Verdict {
        let Some(element) = element else {
            return Verdict::reject("no element to score", None);
        };
        let raw = (self.score_fn)(px, py, element);
        let finite = raw.is_finite();
        // Non-finite scores clamp to 0 and never accept (fail closed).
        let score = if finite { raw.clamp(0.0, 1.0) } else { 0.0 };
        let ok = finite && score >= self.threshold;
        let reason = format!(
            "model score {:.2} {} threshold {:.2}",
            score,
            if ok { ">=" } else { "<" },
            self.threshold
        );
        Verdict { ok, reason, element_ref: element.reference, confidence: score }
    }
}

/// Boxed verifier callback: `(x, y, element) -> verdict`.
pub type VerifierFn = Box<dyn Fn(f64, f64, Option<&Element>) -> Verdict>;

/// Run several verifiers; keep the most confident acceptance.
///
/// Order breaks ties and every verifier runs, so the best acceptance is
/// known. If none accepts, the result fails closed and joins the reasons.
pub struct CompositeVerifier {
    pub verifiers: Vec<VerifierFn>,
}

impl Default for CompositeVerifier {
    fn default() -> Self {
        Self::new()
    }
}

impl CompositeVerifier {
    pub fn new() -> Self {
        Self { verifiers: Vec::new() }
    }

    pub fn push(
        &mut self,
        verifier: impl Fn(f64, f64, Option<&Element>) -> Verdict + 'static,
    ) {
        self.verifiers.push(Box::new(verifier));
    }

    pub fn verify(&self, px: f64, py: f64, element: Option<&Element>) -> Verdict {
        let mut best: Option<Verdict> = None;
        let mut reasons: Vec<String> = Vec::new();
        let mut confidence = 0.0_f64;
        for verifier in &self.verifiers {
            let verdict = verifier(px, py, element);
            confidence = confidence.max(verdict.confidence);
            if verdict.ok {
                if best.as_ref().is_none_or(|b| verdict.confidence > b.confidence) {
                    best = Some(verdict);
                }
            } else if !verdict.reason.is_empty() {
                reasons.push(verdict.reason);
            }
        }
        if let Some(best) = best {
            return best;
        }
        Verdict {
            ok: false,
            reason: if reasons.is_empty() { "no verifiers ran".into() } else { reasons.join("; ") },
            element_ref: element.and_then(|e| e.reference),
            confidence,
        }
    }
}

/// Fail closed unless a mutating action's target was verified.
///
/// Read/guide kinds (and the other observation-only kinds) pass untouched.
/// Everything else -- write, spend, destructive, click, or an unknown kind
/// -- must be verified first: unknown kinds fail closed.
pub fn require_ok(verdict: &Verdict, action_kind: &str) -> Result<(), String> {
    let kind = action_kind.trim().to_lowercase();
    if NO_VERIFY_KINDS.contains(&kind.as_str()) {
        return Ok(());
    }
    if !verdict.ok {
        let label = if kind.is_empty() { "action" } else { kind.as_str() };
        return Err(format!("{label} blocked: target not verified ({})", verdict.reason));
    }
    Ok(())
}

/// Four-decimal rounding, matching the Python reference's `round(x, 4)`.
fn round4(x: f64) -> f64 {
    (x * 10_000.0).round() / 10_000.0
}

/// `:g`-ish rendering of a tolerance for reason strings ("12", "12.5").
fn fmt_g(x: f64) -> String {
    if !x.is_finite() {
        return format!("{x}");
    }
    if x == x.trunc() && x.abs() < 1e15 {
        return format!("{}", x as i64);
    }
    format!("{x}")
}
