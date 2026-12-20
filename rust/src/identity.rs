//! Before-click identity gate: pure checks comparing a planned target
//! context against fresh evidence.
//!
//! Rust mirror of `src/savvy/identity_gate.py`; the shared fixture
//! `tests/fixtures/identity_vectors.json` pins the reason codes across cores.
//! The provider (window/element observation) is an embedding concern; this
//! module is pure data in, verdict out.

pub const REASON_CODES: &[&str] = &[
    "ok",
    "identity_unavailable",
    "stale_evidence",
    "wrong_window",
    "target_missing",
    "target_disabled",
    "target_changed",
    "target_moved",
    "ambiguous_target",
];

#[derive(Debug, Clone, PartialEq)]
pub struct WindowIdentity {
    pub app_id: String,
    pub pid: i64,
    pub window_id: String,
    pub title_sha256: String,
    pub origin: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ElementKey {
    pub role: String,
    pub name: String,
    pub stable_id: String,
    pub bounds: Option<(i64, i64, i64, i64)>,
    pub source: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct TargetContext {
    pub window: WindowIdentity,
    pub element: ElementKey,
    pub frame_sha256: String,
    pub observation_seq: i64,
    pub captured_at_ms: i64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct FreshElement {
    pub reference: Option<u32>,
    pub role: String,
    pub name: String,
    pub stable_id: String,
    pub bounds: Option<(i64, i64, i64, i64)>,
    pub enabled: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct FreshEvidence {
    pub window: Option<WindowIdentity>,
    pub elements: Vec<FreshElement>,
    pub frame_sha256: String,
    pub observation_seq: i64,
    pub captured_at_ms: i64,
    pub error: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct IdentityVerdict {
    pub ok: bool,
    pub reason_code: String,
    pub detail: String,
    pub element_ref: Option<u32>,
    pub confidence: f64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct IdentityGateConfig {
    pub max_age_ms: i64,
    pub min_iou: f64,
    pub max_move_px: f64,
}

impl Default for IdentityGateConfig {
    fn default() -> Self {
        Self { max_age_ms: 750, min_iou: 0.85, max_move_px: 8.0 }
    }
}

fn norm(value: &str) -> String {
    value.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase()
}

fn reject(reason_code: &str, detail: impl Into<String>,
          element_ref: Option<u32>) -> IdentityVerdict {
    IdentityVerdict {
        ok: false,
        reason_code: reason_code.to_string(),
        detail: detail.into(),
        element_ref,
        confidence: 0.0,
    }
}

pub fn iou(a: (i64, i64, i64, i64), b: (i64, i64, i64, i64)) -> f64 {
    let (ax, ay, aw, ah) = a;
    let (bx, by, bw, bh) = b;
    if aw <= 0 || ah <= 0 || bw <= 0 || bh <= 0 {
        return 0.0;
    }
    let iw = ((ax + aw).min(bx + bw) - ax.max(bx)).max(0);
    let ih = ((ay + ah).min(by + bh) - ay.max(by)).max(0);
    let inter = (iw * ih) as f64;
    let union = (aw * ah + bw * bh) as f64 - inter;
    if union > 0.0 { inter / union } else { 0.0 }
}

fn centre(bounds: (i64, i64, i64, i64)) -> (f64, f64) {
    let (x, y, w, h) = bounds;
    (x as f64 + w as f64 / 2.0, y as f64 + h as f64 / 2.0)
}

fn move_px(a: (i64, i64, i64, i64), b: (i64, i64, i64, i64)) -> f64 {
    let (ax, ay) = centre(a);
    let (bx, by) = centre(b);
    ((ax - bx).powi(2) + (ay - by).powi(2)).sqrt()
}

fn window_problem(planned: &WindowIdentity,
                  fresh: Option<&WindowIdentity>) -> Option<&'static str> {
    let Some(fresh) = fresh else {
        return Some("fresh window identity missing");
    };
    if planned.app_id.is_empty() || planned.window_id.is_empty() || planned.pid <= 0 {
        return Some("planned window identity incomplete");
    }
    if fresh.app_id.is_empty() || fresh.window_id.is_empty() || fresh.pid <= 0 {
        return Some("fresh window identity incomplete");
    }
    if planned.pid != fresh.pid {
        return Some("pid mismatch");
    }
    if planned.app_id != fresh.app_id {
        return Some("app_id mismatch");
    }
    if planned.window_id != fresh.window_id {
        return Some("window_id mismatch");
    }
    if planned.origin != fresh.origin {
        return Some("origin mismatch");
    }
    None
}

fn swap_at_bounds(elements: &[FreshElement], planned_bounds: (i64, i64, i64, i64),
                  config: &IdentityGateConfig) -> bool {
    elements.iter().any(|element| match element.bounds {
        Some(bounds) => iou(planned_bounds, bounds) >= config.min_iou
            || move_px(planned_bounds, bounds) <= config.max_move_px,
        None => false,
    })
}

fn match_element(key: &ElementKey, elements: &[FreshElement],
                 config: &IdentityGateConfig) -> IdentityVerdict {
    let p_role = norm(&key.role);
    let p_name = norm(&key.name);
    let p_sid = key.stable_id.trim().to_string();
    if (p_role.is_empty() || p_name.is_empty()) && p_sid.is_empty() {
        return reject("target_missing", "planned element key is empty", None);
    }
    let Some(planned_bounds) = key.bounds else {
        return reject("target_moved", "planned element has no bounds", None);
    };

    let match_kind;
    let candidates: Vec<&FreshElement> = if !p_sid.is_empty() {
        let stable: Vec<&FreshElement> = elements.iter()
            .filter(|e| e.stable_id.trim() == p_sid)
            .collect();
        if !stable.is_empty() {
            match_kind = "stable_id";
            stable
        } else {
            let fallback: Vec<&FreshElement> = elements.iter()
                .filter(|e| e.stable_id.trim().is_empty()
                    && norm(&e.role) == p_role && norm(&e.name) == p_name)
                .collect();
            if fallback.is_empty() {
                let changed = elements.iter().any(|e| {
                    norm(&e.role) == p_role && norm(&e.name) == p_name
                        && e.stable_id.trim() != p_sid
                });
                if changed {
                    return reject("target_changed",
                                  "stable_id mismatch for planned element", None);
                }
                if swap_at_bounds(elements, planned_bounds, config) {
                    return reject("target_changed",
                                  "different element occupies planned bounds", None);
                }
                return reject("target_missing",
                              "planned element not present in fresh evidence", None);
            }
            match_kind = "role_name";
            fallback
        }
    } else {
        let matches: Vec<&FreshElement> = elements.iter()
            .filter(|e| norm(&e.role) == p_role && norm(&e.name) == p_name)
            .collect();
        if matches.is_empty() {
            if swap_at_bounds(elements, planned_bounds, config) {
                return reject("target_changed",
                              "different element occupies planned bounds", None);
            }
            return reject("target_missing",
                          "planned element not present in fresh evidence", None);
        }
        match_kind = "role_name";
        matches
    };

    let enabled: Vec<&FreshElement> = candidates.iter()
        .copied()
        .filter(|e| e.enabled)
        .collect();
    if enabled.is_empty() {
        return reject("target_disabled", "matching element is disabled",
                      candidates.first().and_then(|e| e.reference));
    }

    let mut passing: Vec<(&FreshElement, f64, f64)> = Vec::new();
    let mut best_problem: Option<(f64, f64)> = None;
    for element in &enabled {
        let Some(bounds) = element.bounds else { continue; };
        let overlap = iou(planned_bounds, bounds);
        let distance = move_px(planned_bounds, bounds);
        if overlap >= config.min_iou && distance <= config.max_move_px {
            passing.push((*element, overlap, distance));
        } else {
            let better = match best_problem {
                None => true,
                Some((o, d)) => overlap > o || (overlap == o && distance < d),
            };
            if better {
                best_problem = Some((overlap, distance));
            }
        }
    }

    if passing.len() > 1 {
        return reject("ambiguous_target",
                      format!("{} elements match the planned target", passing.len()),
                      None);
    }
    if passing.is_empty() {
        let Some((overlap, distance)) = best_problem else {
            return reject("target_moved", "matching element has no bounds", None);
        };
        return reject(
            "target_moved",
            format!(
                "target moved (iou {overlap:.3} < {} or move {distance:.1}px > {}px)",
                config.min_iou, config.max_move_px
            ),
            None,
        );
    }

    let (element, overlap, _) = passing[0];
    let confidence = if match_kind == "stable_id" {
        1.0
    } else {
        (overlap.clamp(0.0, 1.0) * 10_000.0).round() / 10_000.0
    };
    let detail = if match_kind == "stable_id" {
        "stable_id match".to_string()
    } else {
        format!("role/name match (iou {overlap:.3})")
    };
    IdentityVerdict {
        ok: true,
        reason_code: "ok".to_string(),
        detail,
        element_ref: element.reference,
        confidence,
    }
}

/// Verify a planned target context against fresh evidence (fail closed).
pub fn verify_identity(planned: &TargetContext, fresh: &FreshEvidence,
                       config: &IdentityGateConfig) -> IdentityVerdict {
    if let Some(error) = &fresh.error {
        return reject("identity_unavailable",
                      format!("fresh evidence error: {error}"), None);
    }
    if planned.captured_at_ms < 0 || fresh.captured_at_ms < 0 {
        return reject("stale_evidence", "negative capture timestamp", None);
    }
    if fresh.observation_seq < planned.observation_seq {
        return reject(
            "stale_evidence",
            format!(
                "observation sequence regressed ({} < {})",
                fresh.observation_seq, planned.observation_seq
            ),
            None,
        );
    }
    let age = fresh.captured_at_ms - planned.captured_at_ms;
    if age < 0 {
        return reject("stale_evidence",
                      format!("clock moved backwards ({age}ms)"), None);
    }
    if age > config.max_age_ms {
        return reject(
            "stale_evidence",
            format!("evidence age {age}ms exceeds {}ms", config.max_age_ms),
            None,
        );
    }
    if let Some(problem) = window_problem(&planned.window, fresh.window.as_ref()) {
        return reject("wrong_window", problem, None);
    }
    match_element(&planned.element, &fresh.elements, config)
}
