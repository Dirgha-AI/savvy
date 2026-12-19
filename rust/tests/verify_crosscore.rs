//! Cross-core parity for pre-action verification.
//!
//! Expected verdicts are pinned from the Python reference
//! (`src/savvy/click_verify.py`) by running it with `PYTHONPATH=src`:
//!
//! ```text
//! GeometryVerifier().verify((px, py), element)   -> (ok, round(confidence, 4))
//! ModelVerifier(score_fn, 0.5).verify(...)        -> (ok, round(confidence, 4))
//! ```
//!
//! The table below is the Python output copied verbatim; the Rust port must
//! agree on every row. The remaining tests cover what the table does not:
//! distance geometry, ring decay, composite selection and `require_ok`.

use savvy::verify::{
    distance_to_rect, require_ok, CompositeVerifier, Element, GeometryVerifier,
    ModelVerifier, Verdict,
};

const BOUNDS: (f64, f64, f64, f64) = (10.0, 20.0, 100.0, 50.0); // x, y, w, h

fn element(bounds: Option<(f64, f64, f64, f64)>, enabled: bool) -> Element {
    Element {
        reference: Some(7),
        role: "button".into(),
        name: "Save".into(),
        bounds,
        enabled,
    }
}

fn assert_verdict(label: &str, verdict: &Verdict, ok: bool, confidence: f64) {
    assert_eq!(verdict.ok, ok, "{label}: ok (reason {:?})", verdict.reason);
    assert!(
        (verdict.confidence - confidence).abs() < 1e-9,
        "{label}: confidence {} != {confidence}",
        verdict.confidence
    );
}

#[test]
fn geometry_matches_python_reference() {
    struct Case {
        label: &'static str,
        px: f64,
        py: f64,
        bounds: Option<(f64, f64, f64, f64)>,
        enabled: bool,
        ok: bool,
        confidence: f64,
    }
    let cases = [
        Case { label: "inside", px: 60.0, py: 45.0, bounds: Some(BOUNDS), enabled: true, ok: true, confidence: 1.0 },
        // px == bx + bw is NOT inside (half-open box) but sits in the ring.
        Case { label: "edge_zero", px: 110.0, py: 45.0, bounds: Some(BOUNDS), enabled: true, ok: true, confidence: 0.9 },
        Case { label: "near_3", px: 113.0, py: 45.0, bounds: Some(BOUNDS), enabled: true, ok: true, confidence: 0.8 },
        Case { label: "near_6", px: 116.0, py: 45.0, bounds: Some(BOUNDS), enabled: true, ok: true, confidence: 0.7 },
        Case { label: "near_12", px: 122.0, py: 45.0, bounds: Some(BOUNDS), enabled: true, ok: true, confidence: 0.5 },
        Case { label: "near_13", px: 123.0, py: 45.0, bounds: Some(BOUNDS), enabled: true, ok: false, confidence: 0.0 },
        // Corner distance is Euclidean: hypot(3, 3) = 4.2426 -> 0.7586.
        Case { label: "corner_3_3", px: 113.0, py: 73.0, bounds: Some(BOUNDS), enabled: true, ok: true, confidence: 0.7586 },
        Case { label: "disabled", px: 60.0, py: 45.0, bounds: Some(BOUNDS), enabled: false, ok: false, confidence: 0.0 },
        Case { label: "no_bounds", px: 60.0, py: 45.0, bounds: None, enabled: true, ok: false, confidence: 0.0 },
    ];
    let verifier = GeometryVerifier::default();
    for case in cases {
        let el = element(case.bounds, case.enabled);
        let verdict = verifier.verify(case.px, case.py, Some(&el));
        assert_verdict(case.label, &verdict, case.ok, case.confidence);
        assert_eq!(verdict.element_ref, Some(7), "{}: element_ref", case.label);
    }
}

#[test]
fn geometry_none_element_matches_python_reference() {
    let verdict = GeometryVerifier::default().verify(60.0, 45.0, None);
    assert_verdict("none_element", &verdict, false, 0.0);
    assert_eq!(verdict.element_ref, None);
    assert_eq!(verdict.reason, "no element to verify against");
}

#[test]
fn zero_tolerance_matches_python_reference() {
    let el = element(Some(BOUNDS), true);
    let verifier = GeometryVerifier::new(0.0);
    assert_verdict("tol0_inside", &verifier.verify(60.0, 45.0, Some(&el)), true, 1.0);
    assert_verdict("tol0_outside", &verifier.verify(113.0, 45.0, Some(&el)), false, 0.0);
}

#[test]
fn model_matches_python_reference() {
    let el = element(Some(BOUNDS), true);
    let nan = ModelVerifier::new(|_: f64, _: f64, _: &Element| f64::NAN, 0.5);
    assert_verdict("model_nan", &nan.verify(60.0, 45.0, Some(&el)), false, 0.0);
    let good = ModelVerifier::new(|_: f64, _: f64, _: &Element| 0.75, 0.5);
    assert_verdict("model_0.75", &good.verify(60.0, 45.0, Some(&el)), true, 0.75);
    let high = ModelVerifier::new(|_: f64, _: f64, _: &Element| 1.7, 0.5);
    assert_verdict("model_clamp_1.7", &high.verify(60.0, 45.0, Some(&el)), true, 1.0);
    assert_verdict("model_none", &good.verify(60.0, 45.0, None), false, 0.0);
}

#[test]
fn distance_to_rect_is_zero_inside_and_euclidean_outside() {
    assert_eq!(distance_to_rect(60.0, 45.0, BOUNDS), 0.0);
    assert_eq!(distance_to_rect(10.0, 20.0, BOUNDS), 0.0); // top-left corner
    assert_eq!(distance_to_rect(109.9, 69.9, BOUNDS), 0.0); // just inside
    assert_eq!(distance_to_rect(110.0, 70.0, BOUNDS), 0.0); // far edges
    assert!((distance_to_rect(113.0, 45.0, BOUNDS) - 3.0).abs() < 1e-12);
    assert!((distance_to_rect(60.0, 15.0, BOUNDS) - 5.0).abs() < 1e-12);
    assert!((distance_to_rect(113.0, 73.0, BOUNDS) - 18.0_f64.sqrt()).abs() < 1e-12);
    let far = distance_to_rect(200.0, 100.0, BOUNDS);
    assert!((far - (90.0_f64.powi(2) + 30.0_f64.powi(2)).sqrt()).abs() < 1e-12);
}

#[test]
fn ring_confidence_decays_monotonically() {
    let el = element(Some(BOUNDS), true);
    let verifier = GeometryVerifier::default();
    let mut previous = f64::INFINITY;
    for step in 0..=120 {
        let distance = f64::from(step) / 10.0; // 0.0 ..= 12.0
        let verdict = verifier.verify(110.0 + distance, 45.0, Some(&el));
        assert!(verdict.ok, "d={distance}");
        assert!(verdict.confidence <= previous + 1e-12, "d={distance}: not monotone");
        assert!(
            (0.5 - 1e-9..=0.9 + 1e-9).contains(&verdict.confidence),
            "d={distance}: confidence {} outside [0.5, 0.9]",
            verdict.confidence
        );
        previous = verdict.confidence;
    }
    assert!((previous - 0.5).abs() < 1e-12, "ring limit: {previous}");
    assert!(!verifier.verify(122.1, 45.0, Some(&el)).ok, "past tolerance must reject");
    assert_eq!(verifier.verify(109.9, 45.0, Some(&el)).confidence, 1.0, "inside beats ring");
}

#[test]
fn composite_keeps_most_confident_acceptance() {
    let el = element(Some(BOUNDS), true);
    let mut composite = CompositeVerifier::new();
    let geometry = GeometryVerifier::default();
    composite.push(move |x, y, e| geometry.verify(x, y, e));
    let model = ModelVerifier::new(|_: f64, _: f64, _: &Element| 0.75, 0.5);
    composite.push(move |x, y, e| model.verify(x, y, e));
    let verdict = composite.verify(60.0, 45.0, Some(&el));
    assert_verdict("composite_inside", &verdict, true, 1.0);
    assert_eq!(verdict.reason, "point inside bounds");
}

#[test]
fn composite_breaks_ties_by_order() {
    let el = element(Some(BOUNDS), true);
    let mut composite = CompositeVerifier::new();
    let first = ModelVerifier::new(|_: f64, _: f64, _: &Element| 0.6, 0.5);
    composite.push(move |x, y, e| first.verify(x, y, e));
    let second = ModelVerifier::new(|_: f64, _: f64, _: &Element| 0.6, 0.6);
    composite.push(move |x, y, e| second.verify(x, y, e));
    let verdict = composite.verify(0.0, 0.0, Some(&el));
    assert_verdict("composite_tie", &verdict, true, 0.6);
    assert!(verdict.reason.ends_with("threshold 0.50"), "first wins ties: {}", verdict.reason);
}

#[test]
fn composite_fails_closed_and_joins_reasons() {
    let el = element(Some(BOUNDS), true);
    let mut composite = CompositeVerifier::new();
    let geometry = GeometryVerifier::default();
    composite.push(move |x, y, e| geometry.verify(x, y, e));
    let model = ModelVerifier::new(|_: f64, _: f64, _: &Element| 0.0, 0.5);
    composite.push(move |x, y, e| model.verify(x, y, e));
    let verdict = composite.verify(123.0, 45.0, Some(&el));
    assert_verdict("composite_reject", &verdict, false, 0.0);
    assert_eq!(
        verdict.reason,
        "point 13.0px outside bounds (tolerance 12); model score 0.00 < threshold 0.50"
    );
    assert_eq!(verdict.element_ref, Some(7));

    let empty = CompositeVerifier::new().verify(0.0, 0.0, None);
    assert_verdict("composite_empty", &empty, false, 0.0);
    assert_eq!(empty.reason, "no verifiers ran");
}

#[test]
fn require_ok_gates_mutating_kinds() {
    let rejected = Verdict {
        ok: false,
        reason: "outside".into(),
        element_ref: Some(7),
        confidence: 0.0,
    };
    let accepted = Verdict { ok: true, ..rejected.clone() };

    for kind in ["write", "spend", "click", "unknown", ""] {
        assert!(require_ok(&rejected, kind).is_err(), "{kind:?} must fail closed");
    }
    for kind in [
        "read", "guide", "point", "say", "done", "wait", "observe", "READ", " Guide ",
    ] {
        assert!(require_ok(&rejected, kind).is_ok(), "{kind:?} must pass untouched");
    }
    assert!(require_ok(&accepted, "write").is_ok());

    assert_eq!(
        require_ok(&rejected, "spend").unwrap_err(),
        "spend blocked: target not verified (outside)"
    );
    assert_eq!(
        require_ok(&rejected, "").unwrap_err(),
        "action blocked: target not verified (outside)"
    );
}
