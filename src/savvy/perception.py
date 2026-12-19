"""Changed-region frame diffing + own-surface exclusion.

Savvy hashes fixed grid blocks of raw frame bytes: only changed blocks are
candidates to send to a model (bandwidth + privacy win), and blocks inside
excluded rectangles (Savvy's own overlay, password managers, DLP list) are
never reported changed-to-model.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    def contains_block(self, bx: int, by: int, block: int) -> bool:
        return (bx < self.x + self.w and bx + block > self.x
                and by < self.y + self.h and by + block > self.y)


def _block_hash(data: bytes, x: int, y: int, w: int, h: int, bx: int, by: int, block: int) -> bytes | None:
    """Hash one block of a row-major single-channel frame; None if out of bounds."""
    if by + block > h or bx + block > w:
        return None
    digest = hashlib.sha256()
    for row in range(by, by + block):
        start = row * w + bx
        digest.update(data[start:start + block])
    return digest.digest()


def changed_regions(prev: bytes, cur: bytes, width: int, height: int,
                    block: int = 64, exclude: tuple[Rect, ...] = ()) -> list[tuple[int, int]]:
    """Grid blocks whose hash changed prev->cur, minus excluded rectangles."""
    if len(prev) != len(cur) or len(cur) != width * height:
        raise ValueError("frames must be equal-length single-channel buffers of width*height")
    out: list[tuple[int, int]] = []
    for by in range(0, height - block + 1, block):
        for bx in range(0, width - block + 1, block):
            if any(r.contains_block(bx, by, block) for r in exclude):
                continue
            if _block_hash(prev, 0, 0, width, height, bx, by, block) != _block_hash(cur, 0, 0, width, height, bx, by, block):
                out.append((bx, by))
    return out
