//! The compute behind `examples/wit/render_context.wit`: a render context with
//! no GPU dependency. `RenderContext::new` is the WIT constructor, `draw` the one
//! method, and `Drop` the WIT destructor that revl calls as the `undo` of the
//! generated `extern acquire`. revl guarantees only that the destructor is
//! called at the right point in teardown (G7); whether it is correct, and what
//! happens if it panics or is dropped asynchronously, is trusted, not verified.

use std::sync::Mutex;

/// Every destructor call, in the order it ran, so a host can observe teardown.
pub static DROPPED: Mutex<Vec<u32>> = Mutex::new(Vec::new());

pub struct RenderContext {
    id: u32,
    width: u32,
    height: u32,
}

impl RenderContext {
    /// The WIT `constructor(width: u32, height: u32)`.
    pub fn new(id: u32, width: u32, height: u32) -> Self {
        RenderContext { id, width, height }
    }

    /// The WIT `draw: func(frame: u32) -> u64`: a deterministic checksum of a
    /// frame over the target, standing in for real rendering work.
    pub fn draw(&self, frame: u32) -> u64 {
        let mut sum: u64 = 1469598103934665603;
        for y in 0..self.height as u64 {
            for x in 0..self.width as u64 {
                sum ^= x.wrapping_mul(31).wrapping_add(y).wrapping_add(frame as u64);
                sum = sum.wrapping_mul(1099511628211);
            }
        }
        sum
    }
}

impl Drop for RenderContext {
    /// The WIT destructor: records that it ran. Trusted, not verified.
    fn drop(&mut self) {
        if let Ok(mut log) = DROPPED.lock() {
            log.push(self.id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn draw_is_deterministic() {
        let ctx = RenderContext::new(1, 4, 3);
        assert_eq!(ctx.draw(7), ctx.draw(7));
        assert_ne!(ctx.draw(7), ctx.draw(8));
    }

    #[test]
    fn contexts_drop_in_reverse_creation_order() {
        DROPPED.lock().unwrap().clear();
        {
            let _first = RenderContext::new(10, 1, 1);
            let _second = RenderContext::new(20, 1, 1);
        }
        assert_eq!(*DROPPED.lock().unwrap(), vec![20, 10]);
    }
}
