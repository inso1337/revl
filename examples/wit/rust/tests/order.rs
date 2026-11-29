use render_context::{clear_events, events, RenderContext};

#[test]
fn two_contexts_drop_last_first() {
    clear_events();
    {
        let painter = RenderContext::new(640, 480);
        let viewer = RenderContext::new(320, 240);
        assert_eq!(painter.size(), 640 * 480);
        assert_eq!(viewer.size(), 320 * 240);
    }
    assert_eq!(events(), ["new 640", "new 320", "drop 320", "drop 640"]);
}

#[test]
fn draw_is_recorded_and_the_drop_still_runs_once() {
    clear_events();
    {
        let mut ctx = RenderContext::new(64, 64);
        ctx.draw(1);
        ctx.draw(2);
        assert_eq!(ctx.frames(), 2);
    }
    assert_eq!(events(), ["new 64", "draw 64 1", "draw 64 2", "drop 64"]);
}
