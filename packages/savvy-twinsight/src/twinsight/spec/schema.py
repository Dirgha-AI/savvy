from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field

Theme = Literal["light", "dark"]
Density = Literal["compact", "comfortable"]
Kind = Literal["form", "table", "modal", "dashboard"]

PROPERTIES = (
    "affordance_state",
    "modal_occlusion",
    "duplicate_label",
    "scroll_dependence",
    "density_counting",
    "focus_state",
    "selection_state",
    "label_swap",
)

# Properties whose answer is invariant to the visible text strings. The OCR-only
# control is expected to collapse on these and to *succeed* on the text-variant
# ones. density_counting was moved here after the control scored 100% on it:
# counting readable rows is a text operation, not a visual one.
TEXT_VARIANT = frozenset({"label_swap", "density_counting"})
TEXT_INVARIANT = frozenset(PROPERTIES) - TEXT_VARIANT


class Action(BaseModel):
    label: str
    kind: Literal["primary", "secondary"] = "secondary"
    enabled: bool = True


class Widget(BaseModel):
    kind: Kind
    title: str
    actions: list[Action] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    rows: list[str] = Field(default_factory=list)
    tabs: list[str] = Field(default_factory=list)
    modal_open: bool = False
    modal_title: str = "Confirm"
    modal_covers_action: int | None = None
    focus_field: int | None = None
    selected_tab: int = 0
    scroll_spacer_px: int = 0
    primary_index: int = 0


class Spec(BaseModel):
    id: str
    archetype: str
    theme: Theme = "light"
    density: Density = "comfortable"
    property: str
    widget: Widget
    twin_of: str | None = None

    @property
    def hash(self) -> str:
        body = self.model_dump_json(exclude={"id", "twin_of"}, exclude_none=True)
        return hashlib.sha256(body.encode()).hexdigest()[:16]


class Task(BaseModel):
    id: str
    pair_id: str
    property: str
    variant: Literal["base", "twin"]
    image: str
    image_size: tuple[int, int]
    instruction: str
    answer_type: Literal["binary", "count", "label"]
    ground_truth: str
    target: str


def load(path) -> Spec:
    with open(path, encoding="utf-8") as fh:
        return Spec.model_validate(json.load(fh))
