"""Score calibration for Savvy's decisions model.

Calibration is fitted on weak labels (gate-rule derived), so it calibrates
scores, not truth: a calibrated score matches the label rate, and the label
set itself can still be wrong. Every calibration records the dataset name and
SHA-256 it was fitted on, so a file fitted against an older split is
detectable as stale instead of silently mis-scaling decisions.

Methods: ``identity`` (passthrough) and ``temperature``
(``sigmoid(logit(score) / T)``, scores clipped to ``[1e-6, 1 - 1e-6]``).
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone

_EPS = 1e-6
_GRID_MIN, _GRID_MAX, _GRID_POINTS = 0.05, 20.0, 60


def _clip(score: float) -> float:
    return min(max(float(score), _EPS), 1.0 - _EPS)


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def _scaled(score: float, temperature: float) -> float:
    p = _clip(score)
    return _sigmoid(math.log(p / (1.0 - p)) / temperature)


def _nll(scores: list[float], labels: list[int], temperature: float) -> float:
    total = 0.0
    for score, label in zip(scores, labels):
        p = min(max(_scaled(score, temperature), 1e-12), 1.0 - 1e-12)
        total -= label * math.log(p) + (1 - label) * math.log(1.0 - p)
    return total


def _temperature_grid() -> tuple[float, ...]:
    lo, hi = math.log(_GRID_MIN), math.log(_GRID_MAX)
    return tuple(math.exp(lo + (hi - lo) * i / (_GRID_POINTS - 1)) for i in range(_GRID_POINTS))


@dataclass
class Calibration:
    model_id: str
    method: str  # "identity" | "temperature"
    temperature: float
    threshold: float
    n: int
    ece_before: float
    ece_after: float
    dataset: str
    dataset_sha256: str
    fitted_at: str  # ISO-8601 UTC
    notes: str

    def __post_init__(self) -> None:
        if self.method not in ("identity", "temperature"):
            raise ValueError("method must be 'identity' or 'temperature'")
        if not self.temperature > 0:
            raise ValueError("temperature must be > 0")
        if not 0.0 <= self.threshold <= 1.0:
            raise ValueError("threshold must be in [0, 1]")

    def apply(self, score: float) -> float:
        if self.method == "identity":
            return float(score)
        return _scaled(score, self.temperature)

    def decide(self, score: float) -> bool:
        return self.apply(score) >= self.threshold

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, data: str | dict) -> "Calibration":
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            raise ValueError("calibration JSON must be an object")
        names = [f.name for f in fields(cls)]
        for name in names:
            if name not in data:
                raise ValueError(f"missing calibration field: {name}")
        for name in data:
            if name not in names:
                raise ValueError(f"unknown calibration field: {name}")
        return cls(**{name: data[name] for name in names})


def reliability(scores: list[float], labels: list[int], bins: int = 10) -> list[dict]:
    """Non-empty equal-width reliability bins: bin, n, conf, acc."""
    if len(scores) != len(labels):
        raise ValueError("scores and labels must have the same length")
    if bins < 1:
        raise ValueError("bins must be >= 1")
    buckets: list[list[tuple[float, int]]] = [[] for _ in range(bins)]
    for score, label in zip(scores, labels):
        index = min(max(int(float(score) * bins), 0), bins - 1)
        buckets[index].append((float(score), int(label)))
    rows = []
    for index, bucket in enumerate(buckets):
        if not bucket:
            continue
        rows.append({
            "bin": index,
            "n": len(bucket),
            "conf": sum(s for s, _ in bucket) / len(bucket),
            "acc": sum(y for _, y in bucket) / len(bucket),
        })
    return rows


def ece(scores: list[float], labels: list[int], bins: int = 10) -> float:
    """Expected calibration error: weighted |accuracy - confidence| per bin."""
    total = len(scores)
    if total == 0:
        return 0.0
    return sum(row["n"] / total * abs(row["acc"] - row["conf"]) for row in reliability(scores, labels, bins))


def fit_temperature(
    scores: list[float],
    labels: list[int],
    model_id: str,
    dataset: str,
    dataset_sha256: str,
    threshold: float = 0.5,
) -> Calibration:
    """Fit one temperature on a fixed log grid by NLL; ties keep the smaller T."""
    scores = [float(s) for s in scores]
    labels = [int(y) for y in labels]
    if len(scores) != len(labels):
        raise ValueError("scores and labels must have the same length")
    n = len(scores)
    if n < 2:
        raise ValueError("need at least 2 samples to fit a temperature")
    if any(y not in (0, 1) for y in labels):
        raise ValueError("labels must be 0 or 1")
    if len(set(labels)) < 2:
        raise ValueError("labels are all one class; temperature is unidentifiable")

    best_t, best_nll = _temperature_grid()[0], None
    for temperature in _temperature_grid():
        value = _nll(scores, labels, temperature)
        if best_nll is None or value < best_nll:
            best_t, best_nll = temperature, value

    calibrated = [_scaled(s, best_t) for s in scores]
    return Calibration(
        model_id=model_id,
        method="temperature" if best_t != 1.0 else "identity",
        temperature=best_t,
        threshold=threshold,
        n=n,
        ece_before=ece(scores, labels),
        ece_after=ece(calibrated, labels),
        dataset=dataset,
        dataset_sha256=dataset_sha256,
        fitted_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        notes=(
            f"Fitted by temperature scaling on {n} weak-labeled samples: "
            "calibrates scores, not truth. dataset_sha256 identifies the split, "
            "so a stale calibration file is detectable."
        ),
    )


def save(cal: Calibration, path: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(cal.to_json() + "\n")


def load(path: str) -> Calibration:
    with open(path, encoding="utf-8") as handle:
        return Calibration.from_json(handle.read())
