//! `/log-level` box layout: its text stays inside the box on a narrow terminal.

use ratatui::backend::TestBackend;
use ratatui::Terminal;
use vibe_rs::app::App;
use vibe_rs::log_level_picker;

const WIDTH: u16 = 40;
const HEIGHT: u16 = 24;

fn drawn_rows() -> Vec<String> {
    let mut app = App::default();
    log_level_picker::open(&mut app);
    let mut terminal = Terminal::new(TestBackend::new(WIDTH, HEIGHT)).expect("terminal");
    terminal
        .draw(|frame| vibe_rs::ui::log_level_picker::draw(&mut app, frame, frame.area()))
        .expect("draw");
    let buffer = terminal.backend().buffer();
    (0..HEIGHT)
        .map(|y| (0..WIDTH).map(|x| buffer[(x, y)].symbol()).collect())
        .collect()
}

#[test]
fn on_a_narrow_terminal_the_scope_line_stops_before_the_right_border() {
    let rows = drawn_rows();
    let screen = rows.join("\n");
    let scope = rows
        .iter()
        .find(|row| row.contains("session: this terminal"))
        .unwrap_or_else(|| panic!("no scope line in:\n{screen}"));
    let border = rows
        .iter()
        .find(|row| row.contains("Effective:"))
        .and_then(|row| row.trim_end().chars().last())
        .unwrap_or_else(|| panic!("no subtitle line in:\n{screen}"));

    assert_eq!(scope.trim_end().chars().last(), Some(border), "{screen}");
    assert!(!scope.contains("new terminals"), "{screen}");
}
