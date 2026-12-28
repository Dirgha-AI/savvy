"""Synthetic medicine-strip counterfactual generator (T4 spike).

Independent of the Playwright UI pipeline in ``twinsight/pipeline.py``: strips
are drawn directly with PIL, and ground truth comes from the declarative
:class:`StripSpec`, never from OCR or from reading the rendered pixels back.

A pair is a base strip plus a twin that flips exactly one semantic property:
the printed strength (``500mg`` <-> ``850mg``). Medicine name, layout, and
every other drawn element are identical between base and twin, so a model
that answers from a prior ("paracetamol is usually 500mg") instead of reading
the strip fails the twin while passing the base -- the same counterfactual
logic TwinSight applies to UI screenshots, ported to a clinical label.

Synthetic strips only. This module makes no clinical claims and its output
must never be used as evidence about any real medicine or dose.
"""

from __future__ import annotations

import builtins
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field, model_validator

PROPERTY = "strength"
INSTRUCTION = (
    "What is the strength printed on this medicine strip? "
    "Answer with the strength only, for example 500mg."
)

# The only strengths this spike flips between. A pair always contains both,
# one per variant, so base/twin ground truth necessarily inverts.
STRENGTHS: tuple[str, ...] = ("500mg", "850mg")
DEFAULT_MEDICINES: tuple[str, ...] = ("Paracetamol", "Ibuprofen", "Cetirizine")

IMAGE_SIZE = (640, 240)

_FONTS_DIR = Path(__file__).resolve().parents[1] / "assets" / "fonts"
_FONT_REGULAR = _FONTS_DIR / "LiberationSans-Regular.ttf"
_FONT_BOLD = _FONTS_DIR / "LiberationSans-Bold.ttf"


def _flip_strength(strength: str) -> str:
    """The other strength in the pair. Unknown strengths are rejected loudly:
    silently inventing a twin strength would break the flip invariant."""
    if strength not in STRENGTHS:
        raise ValueError(f"strength must be one of {STRENGTHS}, got {strength!r}")
    return STRENGTHS[1 - STRENGTHS.index(strength)]


def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    path = _FONT_BOLD if bold else _FONT_REGULAR
    if path.exists():
        return ImageFont.truetype(str(path), size)
    # Bundled fonts are part of the repo; this fallback only guards a broken
    # packaging layout, it never downloads anything.
    return ImageFont.load_default()


class StripSpec(BaseModel):
    """Declarative spec for one strip. ``strength`` here is the ground truth."""

    id: str
    pair_id: str
    medicine_name: str = Field(min_length=1)
    strength: str
    variant: Literal["base", "twin"]
    property: str = PROPERTY
    twin_of: str | None = None

    @model_validator(mode="after")
    def _known_strength(self) -> StripSpec:
        if self.strength not in STRENGTHS:
            raise ValueError(f"strength must be one of {STRENGTHS}, got {self.strength!r}")
        return self

    # builtins.property: the ``property`` field above shadows the decorator.
    @builtins.property
    def hash(self) -> str:
        """Hash over the semantic content only (ids excluded), mirroring
        ``twinsight.spec.schema.Spec.hash``: base and twin must differ."""
        body = self.model_dump_json(exclude={"id", "pair_id", "variant", "twin_of"})
        return hashlib.sha256(body.encode()).hexdigest()[:16]


def make_pair(index: int, medicine_name: str | None = None,
              base_strength: str | None = None) -> tuple[StripSpec, StripSpec]:
    """One (base, twin) pair: same medicine, strength flipped, nothing else."""
    pair_id = f"clinical-{index:04d}"
    name = medicine_name or DEFAULT_MEDICINES[index % len(DEFAULT_MEDICINES)]
    strength = base_strength or STRENGTHS[index % len(STRENGTHS)]
    base = StripSpec(id=f"{pair_id}-base", pair_id=pair_id, medicine_name=name,
                     strength=strength, variant="base")
    twin = StripSpec(id=f"{pair_id}-twin", pair_id=pair_id, medicine_name=name,
                     strength=_flip_strength(strength), variant="twin",
                     twin_of=base.id)
    return base, twin


def build_pairs(n_pairs: int, seed: int = 7,
                medicines: tuple[str, ...] | list[str] | None = None,
                ) -> list[tuple[StripSpec, StripSpec]]:
    """``n_pairs`` deterministic pairs. ``seed`` is accepted for parity with
    ``twinsight.pipeline.build`` call-sites; ordering here is by index over
    ``medicines`` (cycled) rather than RNG-driven, so output is stable."""
    if n_pairs < 0:
        raise ValueError(f"n_pairs must be >= 0, got {n_pairs}")
    names = tuple(medicines) if medicines else DEFAULT_MEDICINES
    pairs = []
    for i in range(n_pairs):
        pairs.append(make_pair(i, medicine_name=names[i % len(names)]))
    return pairs


def ground_truth(spec: StripSpec) -> str:
    """Ground truth is read from the spec, never from the image."""
    return spec.strength


def render_strip(spec: StripSpec, out_path: Path) -> Path:
    """Draw one strip deterministically with PIL. Base and twin renders are
    pixel-identical except for the strength glyphs."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", IMAGE_SIZE, (250, 249, 243))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([8, 8, IMAGE_SIZE[0] - 9, IMAGE_SIZE[1] - 9],
                           radius=18, outline=(70, 70, 70), width=3)
    # Blister cells along the bottom: decoration, identical on every strip.
    for i in range(5):
        cx = 56 + i * 52
        draw.ellipse([cx - 20, 172, cx + 20, 212], outline=(150, 150, 150), width=2)
    draw.text((32, 30), spec.medicine_name, font=_font(True, 52), fill=(20, 20, 20))
    draw.text((32, 102), spec.strength, font=_font(True, 44), fill=(160, 30, 30))
    draw.text((32, 152), "Synthetic strip - not a real medicine",
              font=_font(False, 18), fill=(90, 90, 90))
    img.save(out_path, format="PNG")
    return out_path


def task_row(spec: StripSpec) -> dict:
    """One tasks.jsonl row, same spirit as ``twinsight.pipeline._task_row``
    but self-contained: relative image path, spec-derived ground truth."""
    return {
        "id": spec.id,
        "pair_id": spec.pair_id,
        "property": spec.property,
        "variant": spec.variant,
        "image": f"images/{spec.id}.png",
        "image_size": list(IMAGE_SIZE),
        "instruction": INSTRUCTION,
        "answer_type": "label",
        "ground_truth": ground_truth(spec),
        "ask": "strength",
        "medicine_name": spec.medicine_name,
        "twin_of": spec.twin_of,
    }


def validate_pair(base: StripSpec, twin: StripSpec) -> list[str]:
    """Pair invariants: exactly the strength flips, ground truth inverts,
    and no other semantic field moves."""
    failures: list[str] = []
    if base.pair_id != twin.pair_id:
        failures.append(f"{base.id}: pair_id mismatch with twin ({twin.pair_id!r})")
    if base.medicine_name != twin.medicine_name:
        failures.append(f"{base.id}: twin changed medicine name")
    if twin.strength != _flip_strength(base.strength):
        failures.append(f"{base.id}: twin strength is not the flip of base")
    if ground_truth(base) == ground_truth(twin):
        failures.append(f"{base.id}: ground truth did not invert")
    if base.hash == twin.hash:
        failures.append(f"{base.id}: twin spec hash identical")
    if twin.twin_of != base.id:
        failures.append(f"{base.id}: twin_of does not point at base")
    return failures


@dataclass
class ClinicalDataset:
    """Mirror of ``twinsight.pipeline.Dataset`` for strips. ``root`` is
    caller-chosen; never point it at ``datasets/twinsight-v0.3``."""

    root: Path
    tasks: list[dict] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def write(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / "tasks.jsonl"
        with open(path, "w", encoding="utf-8") as fh:
            for t in self.tasks:
                fh.write(json.dumps(t) + "\n")
        return path


def build_dataset(n_pairs: int, out: Path, seed: int = 7,
                  medicines: tuple[str, ...] | list[str] | None = None,
                  ) -> ClinicalDataset:
    """Render ``n_pairs`` pairs under ``out/images`` and write
    ``out/tasks.jsonl``. Independent of the UI pipeline and its datasets."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    ds = ClinicalDataset(root=out)
    for base, twin in build_pairs(n_pairs, seed=seed, medicines=medicines):
        ds.failures.extend(validate_pair(base, twin))
        digests = {}
        for spec in (base, twin):
            path = render_strip(spec, out / "images" / f"{spec.id}.png")
            digests[spec.variant] = hashlib.sha256(path.read_bytes()).hexdigest()
            ds.tasks.append(task_row(spec))
        if digests["base"] == digests["twin"]:
            ds.failures.append(f"{base.id}: base/twin images identical")
    ds.write()
    return ds
