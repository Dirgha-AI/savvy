//! Changed-region frame diffing + own-surface exclusion (pure core).
//! Only changed blocks are candidates to leave the device; the agent's own
//! overlay/HUD is excluded from model frames.

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Rect {
    pub x: usize,
    pub y: usize,
    pub w: usize,
    pub h: usize,
}

impl Rect {
    pub fn contains_block(&self, bx: usize, by: usize, block: usize) -> bool {
        bx < self.x + self.w && bx + block > self.x && by < self.y + self.h && by + block > self.y
    }
}

fn block_eq(prev: &[u8], cur: &[u8], width: usize, bx: usize, by: usize, block: usize) -> bool {
    for row in by..by + block {
        let start = row * width + bx;
        if prev[start..start + block] != cur[start..start + block] {
            return false;
        }
    }
    true
}

/// Grid blocks whose bytes changed prev->cur, minus excluded rectangles.
/// Frames are row-major single-channel buffers of length width*height.
pub fn changed_regions(
    prev: &[u8],
    cur: &[u8],
    width: usize,
    height: usize,
    block: usize,
    exclude: &[Rect],
) -> Result<Vec<(usize, usize)>, String> {
    if prev.len() != cur.len() || cur.len() != width * height {
        return Err("frames must be equal-length buffers of width*height".into());
    }
    if block == 0 {
        return Err("block must be >= 1".into());
    }
    let mut out = Vec::new();
    let mut by = 0;
    while by + block <= height {
        let mut bx = 0;
        while bx + block <= width {
            if !exclude.iter().any(|r| r.contains_block(bx, by, block))
                && !block_eq(prev, cur, width, bx, by, block)
            {
                out.push((bx, by));
            }
            bx += block;
        }
        by += block;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn changed_and_excluded() {
        let prev = vec![0u8; 128 * 128];
        let mut cur = prev.clone();
        cur[64 * 128 + 64] = 255;
        assert_eq!(changed_regions(&prev, &cur, 128, 128, 64, &[]).unwrap(), vec![(64, 64)]);
        assert!(changed_regions(&prev, &cur, 128, 128, 64, &[Rect { x: 64, y: 64, w: 64, h: 64 }])
            .unwrap()
            .is_empty());
    }
}
