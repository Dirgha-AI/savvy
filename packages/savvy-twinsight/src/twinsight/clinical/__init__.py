"""Clinical strip counterfactuals (T4 spike).

Synthetic medicine-strip cards drawn with PIL: a base strip and a twin with
exactly the printed strength flipped. Ground truth comes from the spec.
See ``twinsight/clinical/README.md`` for scope and limitations. This package
is independent of the UI pipeline and ``datasets/twinsight-v0.3``.
"""

from .generator import (
    DEFAULT_MEDICINES,
    PROPERTY,
    STRENGTHS,
    ClinicalDataset,
    StripSpec,
    build_dataset,
    build_pairs,
    ground_truth,
    make_pair,
    render_strip,
    task_row,
    validate_pair,
)

__all__ = [
    "DEFAULT_MEDICINES",
    "PROPERTY",
    "STRENGTHS",
    "ClinicalDataset",
    "StripSpec",
    "build_dataset",
    "build_pairs",
    "ground_truth",
    "make_pair",
    "render_strip",
    "task_row",
    "validate_pair",
]
