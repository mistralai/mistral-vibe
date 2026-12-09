//! Regression: hovering an expandable entry or the composer left the pointer
//! as an arrow instead of a hand or an I-beam.

use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::Terminal;
use serde_json::json;

use vibe_rs::app::App;
use vibe_rs::mouse::{self, MouseTarget};
use vibe_rs::pointer::{shape, Shape};
use vibe_rs::ui::transcript::Outline;

/// Screen rows the reasoning entry occupies, and a column inside the transcript.
const ENTRY_TOP: u16 = 2;
const ENTRY_BOTTOM: u16 = 5;
const COLUMN: u16 = 5;

/// A settled frame: one expandable reasoning entry over the composer box.
fn hovering(at: (u16, u16)) -> Shape {
    let mut app = App::default();
    app.view.transcript.add(&json!({
        "entry": {"id": "r1", "type": "reasoning", "text": "why", "generationStatus": "completed"}
    }));
    app.view.selection_region.area = Rect::new(0, 0, 40, 10);
    mouse::register_region(&mut app, Rect::new(0, 0, 40, 10), MouseTarget::Transcript);
    app.view.entry_hitmap = vec![(ENTRY_TOP, ENTRY_BOTTOM, Some(ENTRY_TOP), "r1".to_owned())];
    app.view.input_area = Rect::new(0, 10, 40, 3);
    mouse::register_region(&mut app, Rect::new(0, 10, 40, 3), MouseTarget::Composer);
    app.view.mouse_position = Some(at);
    shape(&mut app)
}

#[test]
fn hovering_picks_the_hand_the_arrow_or_the_beam() {
    for (case, at, want) in [
        ("expandable entry", (COLUMN, ENTRY_TOP + 1), Shape::Pointer),
        (
            "plain transcript",
            (COLUMN, ENTRY_BOTTOM + 2),
            Shape::Default,
        ),
        ("composer", (COLUMN, 11), Shape::Text),
    ] {
        assert_eq!(hovering(at), want, "{case}");
    }
}

#[test]
fn hovering_an_open_groups_outline_asks_for_the_hand() {
    let mut app = App::default();
    app.view.transcript.add(&json!({
        "entry": {"id": "r1", "type": "reasoning", "text": "why", "generationStatus": "completed"}
    }));
    app.view.selection_region.area = Rect::new(0, 0, 40, 10);
    mouse::register_region(&mut app, Rect::new(0, 0, 40, 10), MouseTarget::Transcript);
    app.view.outline_hitmap = vec![Outline {
        rows: 2..6,
        columns: 0..1,
        key: "r1".to_owned(),
    }];
    for (case, at, want) in [
        ("on the outline", (0, 4), Shape::Pointer),
        ("right of it", (COLUMN, 4), Shape::Default),
    ] {
        app.view.mouse_position = Some(at);
        assert_eq!(shape(&mut app), want, "{case}");
    }
}

#[test]
fn hovering_a_painted_tool_groups_outline_asks_for_the_hand() {
    let mut app = App::default();
    for id in ["e1", "e2"] {
        app.view.transcript.add(&json!({"entry": {
            "id": id,
            "type": "effect",
            "detail": {"kind": "shell", "display": {"verb": "Running"}},
            "state": {"status": "completed"},
        }}));
    }
    let key = (app.view.transcript.expandable_ids().into_iter())
        .find(|id| id.starts_with("tool-group:"))
        .expect("the two calls group");
    app.view.expanded.insert(key.clone());
    let area = Rect::new(0, 0, 40, 10);
    let mut terminal = Terminal::new(TestBackend::new(40, 10)).expect("terminal");
    terminal
        .draw(|f| {
            vibe_rs::ui::transcript::draw(&mut app, f, area, 0);
        })
        .expect("draw");
    mouse::register_region(&mut app, area, MouseTarget::Transcript);
    let outline = (app.view.outline_hitmap.iter())
        .find(|outline| outline.key == key)
        .cloned()
        .expect("the open group registers its outline");
    let at = (outline.columns.start, outline.rows.end - 1);
    let glyph = terminal.backend().buffer()[at].symbol().to_owned();
    assert!(["│", "└"].contains(&glyph.as_str()), "{glyph:?} at {at:?}");
    app.view.mouse_position = Some(at);
    assert_eq!(shape(&mut app), Shape::Pointer);
}

#[test]
fn hovering_the_jump_to_bottom_chip_asks_for_the_hand() {
    let mut app = App::default();
    mouse::register_region(&mut app, Rect::new(0, 0, 40, 10), MouseTarget::Transcript);
    mouse::register_region(&mut app, Rect::new(10, 9, 18, 1), MouseTarget::JumpToBottom);
    app.view.mouse_position = Some((12, 9));
    assert_eq!(shape(&mut app), Shape::Pointer);
}

#[test]
fn hovering_the_pinned_prompt_asks_for_the_hand() {
    let mut app = App::default();
    mouse::register_region(&mut app, Rect::new(0, 0, 40, 10), MouseTarget::Transcript);
    mouse::register_region(&mut app, Rect::new(0, 0, 39, 2), MouseTarget::StickyPrompt);
    app.view.mouse_position = Some((5, 0));
    assert_eq!(shape(&mut app), Shape::Pointer);
}
