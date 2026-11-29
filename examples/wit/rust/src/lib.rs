//! The host side of `examples/wit/render-context.wit`: a `RenderContext`
//! whose `Drop` is the WIT destructor. revl imports the same WIT and makes
//! that destructor the `undo` of the constructor; this crate shows the
//! destructor itself, with no GPU and no dependencies. Every construction and
//! drop is recorded in a per-thread event log so a test can read the order.

use std::cell::RefCell;

thread_local! {
    static EVENTS: RefCell<Vec<String>> = RefCell::new(Vec::new());
}

fn record(event: String) {
    EVENTS.with(|log| log.borrow_mut().push(event));
}

/// The events recorded on this thread so far, oldest first.
pub fn events() -> Vec<String> {
    EVENTS.with(|log| log.borrow().clone())
}

/// Empty this thread's event log.
pub fn clear_events() {
    EVENTS.with(|log| log.borrow_mut().clear());
}

/// A drawing surface of `width` by `height` pixels (WIT `resource render-context`).
pub struct RenderContext {
    width: u32,
    height: u32,
    frames: u32,
}

impl RenderContext {
    /// WIT `constructor(width: u32, height: u32)`.
    pub fn new(width: u32, height: u32) -> Self {
        record(format!("new {width}"));
        RenderContext { width, height, frames: 0 }
    }

    /// WIT `draw: func(frame: u32)`: changes what the host shows.
    pub fn draw(&mut self, frame: u32) {
        self.frames += 1;
        record(format!("draw {} {frame}", self.width));
    }

    /// WIT `size: func() -> u32`: the pixel count, a pure query.
    pub fn size(&self) -> u32 {
        self.width * self.height
    }

    /// How many frames this context has drawn.
    pub fn frames(&self) -> u32 {
        self.frames
    }
}

impl Drop for RenderContext {
    /// The WIT destructor: runs exactly once, when the owned handle goes away.
    fn drop(&mut self) {
        record(format!("drop {}", self.width));
    }
}
