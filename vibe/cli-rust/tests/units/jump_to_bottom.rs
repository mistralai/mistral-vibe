//! The jump-to-bottom chip: its own style over any cell, hidden when no click can reach it, and naming its key only when that key works.

use ratatui::backend::TestBackend;
use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Terminal;

use vibe_rs::app::App;
use vibe_rs::ui::jump_to_bottom;

/// Paint the chip over dim/bold cells of a scrolled-up 40x4 transcript; return its first column.
fn paint(app: &mut App) -> (Option<u16>, Terminal<TestBackend>) {
    paint_at(app, 40)
}

/// Paint the chip over a scrolled-up `width`x4 transcript; return its first column.
fn paint_at(app: &mut App, width: u16) -> (Option<u16>, Terminal<TestBackend>) {
    app.view.scroll_target = 5;
    let area = Rect::new(0, 0, width, 4);
    let mut terminal = Terminal::new(TestBackend::new(width, 4)).expect("terminal");
    terminal
        .draw(|f| {
            let dimmed = Style::default().add_modifier(Modifier::DIM | Modifier::BOLD);
            f.buffer_mut().set_style(area, dimmed);
            jump_to_bottom::draw(app, f, area);
        })
        .expect("draw");
    let start = (0..width).find(|&x| terminal.backend().buffer()[(x, 3)].symbol() == "J");
    (start, terminal)
}

#[test]
fn the_chip_ignores_the_modifiers_of_the_cells_under_it() {
    let (start, terminal) = paint(&mut App::default());
    let start = start.expect("chip painted");
    for x in start..start + 4 {
        assert!(terminal.backend().buffer()[(x, 3)].modifier.is_empty());
    }
}

#[test]
fn the_chip_hides_without_mouse_capture() {
    let mut app = App::default();
    app.session.startup_config.enable_mouse_capture = false;
    assert_eq!(paint(&mut app).0, None);
    assert!(app.view.mouse_regions.is_empty());
}

/// The chip's row as text.
fn chip_row(terminal: &Terminal<TestBackend>) -> String {
    let buffer = terminal.backend().buffer();
    (0..buffer.area.width)
        .map(|x| buffer[(x, 3)].symbol())
        .collect()
}

#[test]
fn the_chip_names_end_on_an_empty_prompt_and_its_whole_width_clicks() {
    let mut app = App::default();
    let (start, terminal) = paint(&mut app);

    assert!(chip_row(&terminal).contains("↓ Jump to bottom End "));
    let key = start.expect("chip painted") + "Jump to bottom ".len() as u16;
    let cell = &terminal.backend().buffer()[(key, 3)];
    assert_eq!(cell.symbol(), "E");
    assert!(cell.modifier.contains(Modifier::BOLD));
    let last = key + "End ".len() as u16 - 1;
    let target = vibe_rs::mouse::target_at(&app, (last, 3));
    assert_eq!(target, Some(vibe_rs::mouse::MouseTarget::JumpToBottom));
    assert_eq!(vibe_rs::mouse::target_at(&app, (last + 1, 3)), None);
}

#[test]
fn the_chip_names_ctrl_end_over_a_draft() {
    let mut app = App::default();
    app.chat_input.input = "draft".into();

    let (_, terminal) = paint(&mut app);

    assert!(chip_row(&terminal).contains("↓ Jump to bottom Ctrl+End "));
}

#[test]
fn the_chip_names_no_key_while_another_surface_takes_the_keys() {
    let mut app = crate::support::with_question(false);

    let (start, terminal) = paint(&mut app);

    assert!(start.is_some(), "the chip still shows");
    let row = chip_row(&terminal);
    assert!(row.contains("↓ Jump to bottom "), "{row:?}");
    assert!(!row.contains("End"), "{row:?}");
}

#[test]
fn a_chip_too_narrow_for_its_key_keeps_the_label() {
    let mut app = App::default();

    let (start, terminal) = paint_at(&mut app, 24);

    assert!(start.is_some(), "the chip still shows");
    assert!(!chip_row(&terminal).contains("End"));
}

/// Puts `App` in a state where another surface takes the jump key.
type KeyTaker = fn(&mut App);

#[test]
fn the_chip_names_no_key_while_another_part_of_the_composer_takes_it() {
    let states: [(&str, KeyTaker); 4] = [
        ("subagent list", |app| app.subagents.list.focused = true),
        ("recording", |app| {
            app.voice.transcribe_state = vibe_rs::voice::TranscribeState::Recording
        }),
        ("reverse search", |app| vibe_rs::reverse_search::open(app)),
        ("queue selection", |app| {
            app.queue.selected = Some("q1".into())
        }),
    ];
    for (name, set) in states {
        let mut app = App::default();
        set(&mut app);

        let (_, terminal) = paint(&mut app);

        assert!(!chip_row(&terminal).contains("End"), "{name}");
    }
}

#[test]
fn the_chip_names_ctrl_end_while_a_queued_prompt_is_edited() {
    let mut app = App::default();
    app.queue.selected = Some("q1".into());
    app.queue.editing = true;
    app.chat_input.input = "queued".into();

    let (_, terminal) = paint(&mut app);

    assert!(chip_row(&terminal).contains("Ctrl+End"));
}

#[test]
fn in_navigation_mode_the_chip_names_end_and_end_jumps_to_the_bottom() {
    use crossterm::event::KeyCode;
    use vibe_rs::focus::Focus;

    let mut app = crate::navigation_mode::ready(App::default());
    crate::support::send_key(&mut app, crate::support::ctrl('x'));
    assert_eq!(app.focus(), Focus::Rail);

    let (_, terminal) = paint(&mut app);
    assert!(chip_row(&terminal).contains("Jump to bottom End"));

    crate::support::press(&mut app, KeyCode::End);
    assert_eq!(app.view.scroll_target, 0, "End reached the conversation");
}

#[test]
fn in_navigation_mode_over_a_question_the_chip_names_no_key() {
    use vibe_rs::focus::Focus;

    let mut app = crate::navigation_mode::ready(crate::support::with_question(false));
    crate::support::send_key(&mut app, crate::support::ctrl('x'));
    assert_eq!(app.focus(), Focus::Rail);
    assert!(vibe_rs::rail::over_answer(&app));

    let (start, terminal) = paint(&mut app);

    assert!(start.is_some(), "the chip still shows");
    assert!(!chip_row(&terminal).contains("End"));
}
